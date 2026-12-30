import asyncio
import base64
import io
import json
import shlex
import tarfile
import time
from importlib import import_module
from pathlib import Path
from typing import Any

import httpx
import pytest

pytest.importorskip("harbor")

from harbor.environments.base import ExecResult, ServiceOperationsUnsupportedError  # noqa: E402
from harbor.models.task.config import EnvironmentConfig  # noqa: E402
from harbor.models.trial.paths import TrialPaths  # noqa: E402

import computesdk.harbor as harbor_module  # noqa: E402
from computesdk import ClientError, Compute  # noqa: E402
from computesdk.harbor import ComputeSDKEnvironment  # noqa: E402
from computesdk.harbor_watch import EventLog, read_trial  # noqa: E402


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
        self.statuses: list[str] = []
        self.extends: list[int] = []
        self.extend_errors: list[httpx.Response] = []
        self.file_errors: list[httpx.Response] = []
        self.cost: dict[str, float] = {"costUsd": 0.25}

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
                        "capabilities": {"extend": body["provider"] == "daytona"},
                    }
                },
            )
        if request.method == "GET" and path == "/sb":
            status = self.statuses.pop(0) if self.statuses else "destroyed"
            return httpx.Response(200, json={"sandbox": {"id": "sb", "status": status, "cost": self.cost}})
        if request.method == "DELETE" and path == "/sb":
            self.destroyed.append("sb")
            return httpx.Response(200, json={})
        if path == "/sb/extend":
            if self.extend_errors:
                return self.extend_errors.pop()
            self.extends.append(body["timeoutMs"])
            return httpx.Response(200, json={"sandbox": {"id": "sb", "status": "running", "provider": "daytona"}})
        if path == "/sb/files" and request.method == "GET":
            return httpx.Response(200, json={"type": "file", "content": self.files[request.url.params["path"]]})
        if path == "/sb/files" and self.file_errors:
            return self.file_errors.pop()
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
        "timeoutMs": 1_300_000,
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


async def test_server_error_on_create_is_replayed_under_the_same_key(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(import_module("computesdk.compute"), "_CREATE_POLL_S", 0)
    platform.create_errors["daytona"] = httpx.Response(500, json={"error": "boom"})
    env = environment(tmp_path)
    starting = asyncio.create_task(env.start(force_build=False))
    while len(platform.creates) < 3:
        await asyncio.sleep(0)
    platform.create_errors.clear()
    await starting
    assert {create["provider"] for create in platform.creates} == {"daytona"}
    assert len({create["idempotencyKey"] for create in platform.creates}) == 1


async def test_refused_placement_falls_back_after_the_create_deadline(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(import_module("computesdk.compute"), "_CREATE_DEADLINE_S", 0.05)
    platform.create_errors["daytona"] = httpx.Response(502, json={"error": "refused", "details": {"attempts": []}})
    env = environment(tmp_path)
    await env.start(force_build=False)
    assert [create["provider"] for create in platform.creates] == ["daytona", "modal"]


async def test_sandbox_of_an_unresolved_create_is_destroyed(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(import_module("computesdk.compute"), "_CREATE_DEADLINE_S", 0.05)
    details = {"code": "sandbox_create_unresolved", "sandboxId": "sb"}
    platform.create_errors["daytona"] = httpx.Response(503, json={"error": "in progress", "details": details})
    env = environment(tmp_path)
    with pytest.raises(ClientError, match="did not settle"):
        await env.start(force_build=False)
    assert platform.destroyed == ["sb"]
    assert read_trial(tmp_path / "trial", {}).sandboxes == {"sb": True}


async def test_cancelled_start_does_not_boot_the_next_provider(tmp_path: Path, platform: FakePlatform) -> None:
    platform.create_gate = asyncio.Event()
    platform.create_errors["daytona"] = httpx.Response(400, json={"error": "no capacity"})
    env = environment(tmp_path)
    starting = asyncio.create_task(env.start(force_build=False))
    while not platform.creates:
        await asyncio.sleep(0)
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting
    platform.create_gate.set()
    await env.stop(delete=True)
    assert [create["provider"] for create in platform.creates] == ["daytona"]


async def test_cancelled_stop_still_destroys_the_sandbox(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    observing, release = asyncio.Event(), asyncio.Event()

    async def watch_once() -> None:
        observing.set()
        await release.wait()

    monkeypatch.setattr(env, "_watch_once", watch_once)
    stopping = asyncio.create_task(env.stop(delete=True))
    await observing.wait()
    stopping.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await stopping
    assert platform.destroyed == ["sb"]


async def test_lease_is_renewed_after_an_error_until_the_sandbox_stops(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(harbor_module, "_LEASE_RETRY_S", 0.01)
    platform.extend_errors = [httpx.Response(502, json={"error": "upstream"})]
    env = environment(tmp_path, lease_sec=1)
    env.options.lease_sec = 0.03
    await env.start(force_build=False)
    while len(platform.extends) < 3:
        await asyncio.sleep(0.005)
    await env.stop(delete=True)
    renewed = len(platform.extends)
    await asyncio.sleep(0.05)
    assert len(platform.extends) == renewed
    assert platform.extends == sorted(platform.extends)
    assert "lease_error" in (tmp_path / "trial/computesdk/events.jsonl").read_text()


async def test_lease_never_outlives_the_sandbox_timeout(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path, sandbox_timeout_sec=1000)
    await env.start(force_build=False)
    env._create_started -= 5000
    await env._renew_lease(env._sandbox, 1)
    assert platform.extends == [1_000_000]
    await env.stop(delete=True)


async def test_sandbox_left_running_gets_its_full_lifetime(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    await env.stop(delete=False)
    assert platform.extends == [36_000_000]
    assert not platform.destroyed


async def test_lease_runs_inside_the_sandbox_where_the_provider_cannot_extend(
    tmp_path: Path, platform: FakePlatform
) -> None:
    env = environment(tmp_path, provider_order="modal")
    await env.start(force_build=False)
    await env.stop(delete=True)
    assert platform.creates[0]["timeoutMs"] == 36_000_000
    assert "kill -9 -1" in platform.commands[0]["command"]
    assert not platform.extends


async def test_start_fails_when_the_lease_process_does_not_run(tmp_path: Path, platform: FakePlatform) -> None:
    platform.exit_codes["computesdk-lease"] = 1
    env = environment(tmp_path, provider_order="modal")
    with pytest.raises(RuntimeError, match="lease process is not running"):
        await env.start(force_build=False)
    assert platform.destroyed == ["sb"]


async def test_leaving_a_sandbox_running_waits_for_a_renewal_in_flight(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = environment(tmp_path, provider_order="modal", lease_sec=1)
    await env.start(force_build=False)
    order: list[str] = []
    renewing = asyncio.Event()

    async def renew(sandbox: Any, renewal: int) -> None:
        renewing.set()
        await asyncio.sleep(0.05)
        order.append("renewed")

    async def end(sandbox: Any) -> None:
        order.append("ended")

    monkeypatch.setattr(env, "_renew_lease", renew)
    monkeypatch.setattr(env, "_end_lease", end)
    await renewing.wait()
    await env.stop(delete=False)
    assert order == ["renewed", "ended"]


async def test_failing_to_end_a_lease_is_reported(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path, provider_order="modal")
    await env.start(force_build=False)
    platform.exit_codes["echo off"] = 1
    with pytest.raises(RuntimeError, match="Could not end the lease"):
        await env.stop(delete=False)


async def test_lease_stops_renewing_a_sandbox_that_is_gone(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path, lease_sec=1)
    env.options.lease_sec = 0.03
    platform.extend_errors = [httpx.Response(404, json={"error": "Sandbox not found"})]
    await env.start(force_build=False)
    await asyncio.wait_for(env._leasing, timeout=2)
    assert not platform.extends
    await env.stop(delete=True)


async def test_stop_waits_for_a_slow_destroy(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda _: real_sleep(0))
    platform.statuses = ["destroying"] * 6
    await env.stop(delete=True)
    assert read_trial(tmp_path / "trial", {}).sandboxes == {"sb": True}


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
    assert call["env"].pop("HARBOR_EXEC_ID")
    assert (call["cwd"], call["env"], call["timeoutMs"]) == ("/app", {"A": "1", "B": "2"}, 5000)


async def test_exec_reports_a_timeout_as_exit_124_and_kills_the_command(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    timed_out = {"exitCode": 124, "stderr": "Command timed out after 1000ms"}
    for answer in (
        httpx.Response(504, json={"error": "timed out", "code": "command_timeout"}),
        httpx.Response(200, json=timed_out),
    ):
        platform.replies = [("sleep 99", answer)]
        result = await env.exec("sleep 99", timeout_sec=1)
        assert result.return_code == 124
        assert "kill -9" in platform.commands[-1]["command"]


async def test_long_quoted_command_for_another_user_stays_under_the_length_limit(
    tmp_path: Path, platform: FakePlatform
) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    for count in (500, 2_000, 4_000, 20_000):
        assert (await env.exec("echo " + "'x' " * count, user="agent")).return_code == 0
    assert max(len(call["command"]) for call in platform.commands) <= 64 * 1024


async def test_upload_dir_keeps_the_target_directory_mode_and_file_modes(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = environment(tmp_path)
    source = tmp_path / "source"
    source.mkdir(mode=0o700)
    (source / "run.sh").write_text("true")
    (source / "run.sh").chmod(0o755)
    archives: list[bytes] = []

    async def write_bytes(data: bytes, path: str) -> None:
        archives.append(data)

    monkeypatch.setattr(env, "_write_bytes", write_bytes)
    await env.start(force_build=False)
    archives.clear()
    await env.upload_dir(source, "/tests")
    with tarfile.open(fileobj=io.BytesIO(archives[0])) as archive:
        assert [member.name.removeprefix("./") for member in archive] == ["run.sh"]

    await env.upload_file(source / "run.sh", "/run.sh")
    assert "chmod a+x /run.sh" in platform.commands[-1]["command"]


async def test_file_write_is_retried_after_a_server_error(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda _: real_sleep(0))
    platform.file_errors = [httpx.Response(500)]
    await env.upload_file(tmp_path / "environment/Dockerfile", "/Dockerfile")
    assert not platform.file_errors


async def test_failed_read_reports_the_reason(tmp_path: Path) -> None:
    env = environment(tmp_path)

    async def transfer(command: str) -> ExecResult:
        run = await asyncio.create_subprocess_exec("sh", "-c", f"split() {{ return 1; }}; {command}", stdout=-1)
        stdout, _ = await run.communicate()
        return ExecResult(stdout=stdout.decode(), stderr="disk full", return_code=run.returncode or 0)

    env._sandbox = object()
    env._transfer_exec = transfer
    (tmp_path / "file").write_text("hi")
    with pytest.raises(RuntimeError, match="disk full"):
        await env._read_bytes(str(tmp_path / "file"))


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
        (".exit", httpx.Response(504, json={"error": "timed out", "code": "command_timeout"})),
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
    assert "api sh -c" in sidecar["command"]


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
    marker = next(call["env"]["HARBOR_EXEC_ID"] for call in platform.commands if call["command"] == launch)
    assert '-e HARBOR_EXEC_ID="$HARBOR_EXEC_ID"' in launch.replace("'\"'\"'", "'")
    assert any(f"HARBOR_EXEC_ID={marker} /proc" in call["command"] for call in platform.commands)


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


async def test_watched_files_are_copied_without_secrets_split_across_chunks(
    tmp_path: Path, platform: FakePlatform
) -> None:
    env = environment(tmp_path, persistent_env={"OPENAI_API_KEY": "sk-very-secret"})
    await env.start(force_build=False)
    full = b"key=sk-very-secret\n"
    for end, start in ((10, 0), (len(full), 10)):
        chunk = base64.b64encode(full[start:end]).decode()
        platform.replies = [
            ("for f in", httpx.Response(200, json={"exitCode": 0, "stdout": f"{end} /logs/agent/codex.txt\n"})),
            (f"tail -c +{start + 1} ", httpx.Response(200, json={"exitCode": 0, "stdout": chunk})),
        ]
        await env._watch_once()
    assert (tmp_path / "trial/computesdk/live/trial-1/logs/agent/codex.txt").read_bytes() == b"key=[secret]\n"


def test_event_log_hides_nested_and_overlapping_secrets(tmp_path: Path) -> None:
    log = EventLog(tmp_path, "s")
    log.hide_secrets({"A_KEY": "abcdefgh", "B_KEY": "abcdefgh-longer"})
    log.event("x", nested={"list": ["abcdefgh-longer", {"value": "abcdefgh"}]})
    record = json.loads((tmp_path / "computesdk/events.jsonl").read_text())
    assert record["nested"] == {"list": ["[secret]", {"value": "[secret]"}]}


async def test_cost_stops_when_the_sandbox_is_destroyed(tmp_path: Path, platform: FakePlatform) -> None:
    platform.cost = {}
    env = environment(tmp_path)
    await env.start(force_build=False)
    await env.stop(delete=True)
    assert read_trial(tmp_path / "trial", {}, now=time.time() + 3600).sandbox_usd < 1


async def test_compose_file_may_name_the_main_image(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path, compose=True, image=None)
    env.task_env_config.workdir = "/work"
    await env.start(force_build=False)
    up = next(call["command"] for call in platform.commands if "up -d" in call["command"])
    assert "docker-compose-prebuilt" not in up
    assert up.index("environment/docker-compose.yaml") < up.index("docker-compose-mounts.json")
    assert any("mkdir -p /work" in call["command"] for call in platform.commands)


def test_requires_a_prebuilt_image(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="prebuilt images only"):
        environment(tmp_path, image=None)


def test_preflight_requires_an_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COMPUTESDK_API_KEY", raising=False)
    monkeypatch.delenv("COMPUTE_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="COMPUTESDK_API_KEY"):
        ComputeSDKEnvironment.preflight()
