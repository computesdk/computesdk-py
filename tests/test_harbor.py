import asyncio
import json
import shlex
from importlib import import_module
from pathlib import Path
from typing import Any

import httpx
import pytest

pytest.importorskip("harbor")

from harbor.environments.base import ServiceOperationsUnsupportedError  # noqa: E402
from harbor.models.task.config import EnvironmentConfig  # noqa: E402
from harbor.models.trial.paths import TrialPaths  # noqa: E402

import computesdk.harbor as harbor_module  # noqa: E402
from computesdk import ClientError, Compute  # noqa: E402
from computesdk.harbor import ComputeSDKEnvironment  # noqa: E402
from computesdk.harbor_watch import read_trial  # noqa: E402


class FakePlatform:
    """Answers the platform API in memory and records what it was asked."""

    def __init__(self) -> None:
        self.creates: list[dict[str, Any]] = []
        self.commands: list[dict[str, Any]] = []
        self.destroyed: list[str] = []
        self.create_errors: dict[str, httpx.Response] = {}
        self.never_exits = False
        self.create_gate: asyncio.Event | None = None
        self.exit_codes: dict[str, int] = {}
        self.replies: list[tuple[str, httpx.Response]] = []
        self.files: dict[str, str] = {}

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        path = request.url.path.removeprefix("/api/v1/sandboxes")
        body = json.loads(request.content) if request.content else {}
        if request.method == "POST" and path == "":
            self.creates.append(body)
            if self.create_gate is not None:
                await self.create_gate.wait()
            if error := self.create_errors.get(body["provider"]):
                return error
            return httpx.Response(
                201,
                json={
                    "sandbox": {
                        "id": "sb",
                        "status": "running",
                        "provider": body["provider"],
                        "placement": {"rateUsd": {"perSecond": 0.01}},
                    }
                },
            )
        if request.method == "GET" and path == "/sb":
            return httpx.Response(200, json={"sandbox": {"id": "sb", "status": "destroyed", "cost": {"costUsd": 0.25}}})
        if request.method == "DELETE" and path == "/sb":
            self.destroyed.append("sb")
            return httpx.Response(200, json={})
        if path == "/sb/files" and request.method == "GET":
            return httpx.Response(200, json={"type": "file", "content": self.files[request.url.params["path"]]})
        if path == "/sb/files":
            return httpx.Response(201, json={})
        if path == "/sb/commands":
            self.commands.append(body)
            if self.replies and self.replies[0][0] in body["command"]:
                return self.replies.pop(0)[1]
            if "while [ ! -f" in body["command"] and not self.never_exits:
                return httpx.Response(200, json={"stdout": "0\n", "stderr": "", "exitCode": 0})
            if "wc -c <" in body["command"]:
                return httpx.Response(200, json={"stdout": "0\n", "stderr": "", "exitCode": 0})
            code = next((code for text, code in self.exit_codes.items() if text in body["command"]), 0)
            return httpx.Response(200, json={"stdout": "", "stderr": "", "exitCode": code})
        raise AssertionError(f"unexpected {request.method} {path}")


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> FakePlatform:
    fake = FakePlatform()
    monkeypatch.setattr(
        harbor_module,
        "Compute",
        lambda: Compute(api_key="test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(fake))),
    )
    return fake


def environment(tmp_path: Path, *, compose: bool = False, image: str | None = "org/task:1", **options: Any) -> Any:
    directory = tmp_path / "environment"
    directory.mkdir(exist_ok=True)
    (directory / "Dockerfile").write_text("FROM scratch\nWORKDIR /app\n")
    if compose:
        (directory / "docker-compose.yaml").write_text("services: {api: {image: org/api}}\n")
    return ComputeSDKEnvironment(
        environment_dir=directory,
        environment_name="task",
        session_id="trial-1",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(docker_image=image, cpus=2, memory_mb=4096, storage_mb=10240),
        **options,
    )


async def test_start_boots_the_task_image_with_its_resources_on_own_keys(
    tmp_path: Path, platform: FakePlatform
) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    await env.stop(delete=True)

    create = platform.creates[0]
    assert create.pop("idempotencyKey")
    assert create == {
        "provider": "daytona",
        "credentialSource": "byok",
        "image": "org/task:1",
        "resources": {"cpus": 2, "memoryMb": 4096, "ephemeralDiskMb": 10240},
        "timeoutMs": 36_000_000,
        "label": "harbor:trial-1",
    }
    assert platform.destroyed == ["sb"]


async def test_start_falls_back_to_the_next_provider(tmp_path: Path, platform: FakePlatform) -> None:
    platform.create_errors["daytona"] = httpx.Response(400, json={"error": "no capacity"})
    env = environment(tmp_path, provider_order="daytona, modal")
    await env.start(force_build=False)
    assert [create["provider"] for create in platform.creates] == ["daytona", "modal"]


async def test_unresolved_create_is_replayed_instead_of_booting_a_second_sandbox(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    compute_module = import_module("computesdk.compute")
    monkeypatch.setattr(compute_module, "_CREATE_POLL_S", 0)
    monkeypatch.setattr(compute_module, "_CREATE_DEADLINE_S", 0.05)
    platform.create_errors["daytona"] = httpx.Response(
        409, json={"error": "Sandbox create is unresolved", "code": "sandbox_create_unresolved"}
    )
    env = environment(tmp_path)
    with pytest.raises(ClientError, match="did not settle"):
        await env.start(force_build=False)
    assert {create["provider"] for create in platform.creates} == {"daytona"}
    assert len({create["idempotencyKey"] for create in platform.creates}) == 1


async def test_compose_tasks_only_use_compose_providers(tmp_path: Path, platform: FakePlatform) -> None:
    platform.create_errors["daytona"] = httpx.Response(400, json={"error": "no capacity"})
    env = environment(tmp_path, compose=True)
    with pytest.raises(RuntimeError, match="no capacity"):
        await env.start(force_build=False)
    assert [(create["provider"], create["image"]) for create in platform.creates] == [("daytona", "docker:28.3.3-dind")]


async def test_failed_setup_destroys_the_sandbox(tmp_path: Path, platform: FakePlatform) -> None:
    platform.exit_codes["compose"] = 1
    env = environment(tmp_path, compose=True)
    with pytest.raises(RuntimeError):
        await env.start(force_build=False)
    assert platform.destroyed == ["sb"]


async def test_stop_destroys_a_sandbox_whose_start_was_cancelled(tmp_path: Path, platform: FakePlatform) -> None:
    platform.create_gate = asyncio.Event()
    env = environment(tmp_path)
    starting = asyncio.create_task(env.start(force_build=False))
    while not platform.creates:
        await asyncio.sleep(0)
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting

    platform.create_gate.set()
    await env.stop(delete=True)
    assert platform.destroyed == ["sb"]


async def test_exec_runs_bash_in_the_image_workdir(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path, persistent_env={"A": "1"})
    await env.start(force_build=False)
    await env.exec("set -o pipefail; echo 'hi'", env={"B": "2"}, timeout_sec=5)

    call = platform.commands[-1]
    assert shlex.split(call["command"]) == ["bash", "-c", "set -o pipefail; echo 'hi'"]
    assert (call["cwd"], call["env"], call["timeoutMs"]) == ("/app", {"A": "1", "B": "2"}, 5000)

    await env.exec("whoami", user="agent", timeout_sec=5)
    assert shlex.split(platform.commands[-1]["command"]) == ["su", "agent", "-s", "/bin/bash", "-c", "bash -c whoami"]


async def test_exec_without_a_timeout_runs_detached_and_survives_a_dropped_poll(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda _: real_sleep(0))
    platform.replies = [
        ("setsid", httpx.Response(200, json={"exitCode": 0})),
        (".exit", httpx.Response(503, json={"error": "try again"})),
        (".exit", httpx.Response(200, json={"exitCode": 0, "stdout": ""})),
        (".exit", httpx.Response(200, json={"exitCode": 0, "stdout": "3\n"})),
        (".out", httpx.Response(200, json={"exitCode": 0, "stdout": "2\n/tmp/part"})),
        (".err", httpx.Response(200, json={"exitCode": 0, "stdout": "0\n"})),
    ]
    platform.files["/tmp/part"] = "aGk="
    result = await env.exec("codex exec")
    assert (result.return_code, result.stdout, result.stderr) == (3, "hi", "")
    assert not platform.replies


async def test_cancelling_a_detached_command_kills_it(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    platform.never_exits = True
    running = asyncio.create_task(env.exec("codex exec"))
    while not any("codex exec" in call["command"] for call in platform.commands):
        await asyncio.sleep(0)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert any("kill -9" in call["command"] for call in platform.commands)


async def test_compose_exec_keeps_env_values_out_of_the_command(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path, compose=True)
    await env.start(force_build=False)
    await env.exec("codex", env={"OPENAI_API_KEY": "sk-secret"}, timeout_sec=5)
    await env.service_exec("curl localhost", service="api", timeout_sec=5)

    main, sidecar = platform.commands[-2:]
    assert "sk-secret" not in main["command"]
    assert "OPENAI_API_KEY=" in main["command"]
    assert main["env"]["HARBOR_EXEC_ENV_0"] == "sk-secret"
    assert "api timeout -k 5 5 sh -c" in sidecar["command"]


async def test_cancelled_compose_exec_kills_the_process_in_the_container(
    tmp_path: Path, platform: FakePlatform
) -> None:
    env = environment(tmp_path, compose=True)
    await env.start(force_build=False)
    platform.never_exits = True
    running = asyncio.create_task(env.exec("codex exec"))
    while not any("codex exec" in call["command"] for call in platform.commands):
        await asyncio.sleep(0)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    launch = next(call["command"] for call in platform.commands if "codex exec" in call["command"])
    marker = launch.split("HARBOR_EXEC_ID=")[1][:32]
    assert f"HARBOR_EXEC_ID={marker} /proc" in platform.commands[-1]["command"]


async def test_single_container_tasks_have_no_services(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    with pytest.raises(ServiceOperationsUnsupportedError):
        await env.service_exec("true", service="api")


async def test_trace_records_the_trial_without_secret_values(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path, persistent_env={"OPENAI_API_KEY": "sk-very-secret"})
    await env.start(force_build=False)
    platform.replies = [("echo sk-very", httpx.Response(200, json={"exitCode": 2, "stdout": "sk-very-secret!"}))]
    await env.exec("echo sk-very-secret", timeout_sec=5)
    trial = tmp_path / "trial"
    (trial / "computesdk/live/s").mkdir(parents=True)
    usage = {"input_tokens": 3_000_000, "cached_input_tokens": 1_000_000, "output_tokens": 1_000_000}
    (trial / "computesdk/live/s/rollout-1.jsonl").write_text(
        json.dumps({"payload": {"type": "token_count", "info": {"total_token_usage": usage}}}) + '\n{"half'
    )
    running = read_trial(trial, {"input": 1, "cached": 0.5, "output": 2})
    await env.stop(delete=True)
    finished = read_trial(trial, {})

    text = (trial / "computesdk/events.jsonl").read_text()
    events = [json.loads(line) for line in text.splitlines()]
    assert "sk-very-secret" not in text
    end = next(event for event in events if event["event"] == "exec_end" and event.get("exit_code") == 2)
    assert end["stdout"] == "[secret]!"
    assert (running.provider, running.sandboxes, running.model_usd) == ("daytona", {"sb": False}, 4.5)
    assert "echo [secret]" in running.stage
    assert (finished.sandboxes, finished.sandbox_usd) == ({"sb": True}, 0.25)


async def test_watched_files_are_copied_while_they_grow(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)

    def reply(marker: str, stdout: str) -> tuple[str, httpx.Response]:
        return marker, httpx.Response(200, json={"exitCode": 0, "stdout": stdout})

    platform.replies = [reply("for f in", "2 /logs/agent/codex.txt\n"), reply("tail -c +1 ", "aGk=")]
    await env._watch_once()
    platform.replies = [reply("for f in", "3 /logs/agent/codex.txt\n"), reply("tail -c +3 ", "IQ==")]
    await env._watch_once()
    assert not platform.replies
    assert (tmp_path / "trial/computesdk/live/trial-1/logs/agent/codex.txt").read_text() == "hi!"


def test_requires_a_prebuilt_image(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="prebuilt images only"):
        environment(tmp_path, image=None)


def test_preflight_requires_an_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COMPUTESDK_API_KEY", raising=False)
    monkeypatch.delenv("COMPUTE_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="COMPUTESDK_API_KEY"):
        ComputeSDKEnvironment.preflight()
