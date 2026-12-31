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

from harbor.environments.base import (  # noqa: E402
    ExecResult,
    SandboxBuildFailedError,
    ServiceOperationsUnsupportedError,
)
from harbor.models.task.config import EnvironmentConfig, NetworkMode, NetworkPolicy  # noqa: E402
from harbor.models.trial.paths import TrialPaths  # noqa: E402

import computesdk.harbor as harbor_module  # noqa: E402
from computesdk import Compute  # noqa: E402
from computesdk.harbor import (  # noqa: E402
    ComputeSDKEnvironment,
    RuntimeRequestError,
    SandboxLikelyOutOfMemoryError,
    _as_user,
    _parse_dockerfile_user,
)
from computesdk.harbor_watch import EventLog, read_trial  # noqa: E402


class FakePlatform:
    """Answers the platform API in memory and records what it was asked."""

    def __init__(self) -> None:
        self.creates: list[dict[str, Any]] = []
        self.commands: list[dict[str, Any]] = []
        self.destroyed: list[str] = []
        self.create_errors: dict[str, httpx.Response | list[httpx.Response]] = {}
        self.never_exits = False
        self.create_gate: asyncio.Event | None = None
        self.exit_codes: dict[str, int] = {}
        self.replies: list[tuple[str, httpx.Response]] = []
        self.files: dict[str, str] = {}
        self.statuses: list[str] = []
        self.extends: list[int] = []
        self.extend_errors: list[httpx.Response] = []
        self.file_errors: list[httpx.Response] = []
        self.listed: list[dict[str, Any]] = []
        self.cost: dict[str, Any] = {"costUsd": 0.25}

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        path = request.url.path.removeprefix("/api/v1/sandboxes")
        body = json.loads(request.content) if request.content else {}
        if request.method == "POST" and path == "":
            self.creates.append(body)
            if self.create_gate is not None:
                await self.create_gate.wait()
            error = self.create_errors.get(body["provider"])
            if isinstance(error, list):
                return error.pop(0) if len(error) > 1 else error[0]
            if error:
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
        if request.method == "GET" and path == "":
            return httpx.Response(200, json={"sandboxes": self.listed})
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
    directory.mkdir(parents=True, exist_ok=True)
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


async def test_image_with_its_own_user_runs_where_root_is_available(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path)
    dockerfile = "FROM a AS build\nUSER builder\nFROM scratch\nENV HOME=/tmp\nUSER root\nUSER nobody\n"
    (tmp_path / "environment/Dockerfile").write_text(dockerfile)
    env = type(env)(
        environment_dir=env.environment_dir,
        environment_name="task",
        session_id="trial-1",
        trial_paths=env.trial_paths,
        task_env_config=env.task_env_config,
    )
    await env.start(force_build=False)
    assert [create["provider"] for create in platform.creates] == ["modal"]
    await env.exec("true", timeout_sec=5, user="root")
    assert "setpriv" not in platform.commands[-1]["command"]
    await env.exec("true", timeout_sec=5)
    assert "u=nobody" in platform.commands[-1]["command"]
    assert platform.commands[-1]["env"]["HOME"] == "/tmp"


@pytest.mark.parametrize(
    ("dockerfile", "user"),
    [
        ("FROM a\nARG NAME=agent\nUSER $NAME\n", "agent"),
        ("ARG NAME=agent\nFROM a\nARG NAME\nUSER ${NAME}\n", "agent"),
        ("FROM a\nARG NAME=arg\nENV NAME=agent\nUSER ${NAME}:${GROUP:-staff}\nENV NAME=later\n", "agent:staff"),
        ('FROM a\nENV ID=1000\nUSER "$ID"\n', "1000"),
        ("FROM a\nENV NAME=root\nUSER $NAME\n", None),
        ("FROM a AS build\nUSER $MISSING\nFROM b\n", None),
    ],
)
def test_image_user_variables_are_expanded(tmp_path: Path, dockerfile: str, user: str | None) -> None:
    (tmp_path / "Dockerfile").write_text(dockerfile)
    assert _parse_dockerfile_user(tmp_path / "Dockerfile")[0] == user


def test_image_user_from_an_unknown_variable_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text("FROM a\nUSER $MISSING\n")
    with pytest.raises(ValueError, match="which user"):
        _parse_dockerfile_user(tmp_path / "Dockerfile")


async def test_task_without_network_runs_in_an_offline_namespace(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path, network_policy=NetworkPolicy(network_mode=NetworkMode.NO_NETWORK))
    await env.start(force_build=False)
    assert any("unshare --net=" in call["command"] for call in platform.commands)
    await env.exec("true", timeout_sec=5, user="nobody")
    assert platform.commands[-1]["command"].startswith("nsenter --net=")


async def test_unresolved_create_is_replayed_then_tried_elsewhere(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    compute_module = import_module("computesdk.compute")
    monkeypatch.setattr(compute_module, "_CREATE_POLL_S", 0)
    monkeypatch.setattr(compute_module, "_CREATE_DEADLINE_S", 0.05)
    platform.create_errors["daytona"] = httpx.Response(
        409, json={"error": "Sandbox create is unresolved", "code": "sandbox_create_unresolved"}
    )
    env = environment(tmp_path)
    await env.start(force_build=False)
    *replays, last = platform.creates
    assert {create["provider"] for create in replays} == {"daytona"}
    assert len({create["idempotencyKey"] for create in replays}) == 1
    assert last["provider"] == "modal"
    # The first create finished late, so the trial's end looks for it again.
    platform.listed = [{"id": "sb", "status": "running", "provider": "daytona", "label": "harbor:trial-1"}]
    await env.stop(delete=True)
    assert platform.destroyed == ["sb", "sb"]


async def test_unresolved_create_without_a_lease_is_not_tried_elsewhere(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(import_module("computesdk.compute"), "_CREATE_DEADLINE_S", 0.05)
    platform.create_errors["daytona"] = refused_create()[1]
    env = environment(tmp_path, lease_sec=0)
    with pytest.raises(RuntimeRequestError, match="did not settle"):
        await env.start(force_build=False)
    assert {create["provider"] for create in platform.creates} == {"daytona"}


@pytest.mark.parametrize(
    ("status", "details"),
    [(503, {"attempts": []}), (502, {"sandboxId": "sb"})],
)
async def test_final_create_failure_falls_back_at_once(
    tmp_path: Path, platform: FakePlatform, status: int, details: dict[str, Any]
) -> None:
    platform.create_errors["daytona"] = httpx.Response(status, json={"error": "refused", "details": details})
    env = environment(tmp_path)
    await env.start(force_build=False)
    assert [create["provider"] for create in platform.creates] == ["daytona", "modal"]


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


def refused_create() -> list[httpx.Response]:
    """What the platform answers when the provider fails a create on the caller's own account."""
    unresolved = {"error": "unresolved", "details": {"code": "sandbox_create_unresolved"}}
    refused = {"error": "refused", "details": {"attempts": [{"provider": "daytona", "error": "failed"}]}}
    return [httpx.Response(502, json=refused), httpx.Response(409, json=unresolved)]


async def test_failed_create_on_own_keys_falls_back_without_waiting(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(import_module("computesdk.compute"), "_CREATE_POLL_S", 0.001)
    platform.create_errors["daytona"] = refused_create()
    platform.listed = [
        {"id": "left", "status": "creating", "provider": "daytona", "label": "harbor:trial-1", "placementAttempts": [1]}
    ]
    env = environment(tmp_path)
    await asyncio.wait_for(env.start(force_build=False), timeout=5)
    await env.stop(delete=True)
    assert [create["provider"] for create in platform.creates] == ["daytona", "daytona", "modal"]
    assert read_trial(tmp_path / "trial", {}).sandboxes == {"left": False, "sb": True}


async def test_unnamed_sandbox_of_an_unknown_create_is_found_by_its_label(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(import_module("computesdk.compute"), "_CREATE_DEADLINE_S", 0.05)
    platform.create_errors["daytona"] = refused_create()[1]
    platform.listed = [
        {"id": "other", "status": "running", "provider": "daytona", "label": "harbor:trial-2"},
        {"id": "sb", "status": "running", "provider": "daytona", "label": "harbor:trial-1"},
    ]
    env = environment(tmp_path, provider_order="daytona")
    with pytest.raises(RuntimeError, match="did not settle"):
        await env.start(force_build=False)
    assert platform.destroyed == ["sb"]


async def test_sandbox_of_an_unresolved_create_is_destroyed(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(import_module("computesdk.compute"), "_CREATE_DEADLINE_S", 0.05)
    details = {"code": "sandbox_create_unresolved", "sandboxId": "sb"}
    platform.create_errors["daytona"] = httpx.Response(503, json={"error": "in progress", "details": details})
    env = environment(tmp_path, provider_order="daytona")
    with pytest.raises(RuntimeError, match="did not settle"):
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
    with pytest.raises(SandboxBuildFailedError, match="no capacity"):
        await env.start(force_build=False)
    assert [(create["provider"], create["image"]) for create in platform.creates] == [("daytona", "docker:28.3.3-dind")]


async def test_failed_setup_destroys_the_sandbox(tmp_path: Path, platform: FakePlatform) -> None:
    platform.exit_codes["compose"] = 1
    env = environment(tmp_path, compose=True)
    with pytest.raises(SandboxBuildFailedError):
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
    timed_out = {"exitCode": 124, "stderr": "Command timed out after 1000ms", "timedOut": True}
    for answer in (
        httpx.Response(504, json={"error": "timed out", "code": "command_timeout"}),
        httpx.Response(200, json=timed_out),
    ):
        platform.replies = [("sleep 99", answer)]
        result = await env.exec("sleep 99", timeout_sec=1)
        assert result.return_code == 124
        assert "kill -9" in platform.commands[-1]["command"]


async def test_provider_timeout_kills_a_command_that_wrote_to_stderr(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    reply = {"stdout": "", "stderr": "progress", "exitCode": 124, "timedOut": True}
    platform.replies = [("make", httpx.Response(200, json=reply))]
    assert (await env.exec("make", timeout_sec=5)).return_code == 124
    assert "kill -9" in platform.commands[-1]["command"]


async def test_server_error_after_the_timeout_is_a_timeout(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    run_command = env._sandbox.run_command

    async def slow(command: str, **options: Any) -> Any:
        if "make" in command:
            await asyncio.sleep(0.02)
        return await run_command(command, **options)

    env._sandbox.run_command = slow
    platform.replies = [("make", httpx.Response(500, json={"error": "Deadline exceeded"}))]
    assert (await env._sandbox_exec("make", shell="sh", timeout_sec=0.01)).return_code == 124
    platform.replies = [("make", httpx.Response(500, json={"error": "boom"}))]
    with pytest.raises(RuntimeRequestError):
        await env.exec("make", timeout_sec=5)


async def test_cut_output_is_recorded(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    reply = {"stdout": "end", "stderr": "", "exitCode": 0, "truncated": True}
    platform.replies = [("make", httpx.Response(200, json=reply))]
    await env.exec("make", timeout_sec=5)
    assert '"output_truncated"' in (tmp_path / "trial/computesdk/events.jsonl").read_text()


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


async def test_transfer_command_is_retried_after_a_server_error(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = environment(tmp_path, watch_interval_sec=0, lease_sec=0)
    await env.start(force_build=False)

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(harbor_module.asyncio, "sleep", no_sleep)
    platform.replies = [("base64 -d", httpx.Response(500, json={"error": "boom"}))]
    (tmp_path / "file").write_text("x")
    await env.upload_file(tmp_path / "file", "/file")
    assert sum("base64 -d" in call["command"] for call in platform.commands) == 2


async def test_relative_upload_goes_to_the_workdir(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    platform.replies = [("pwd", httpx.Response(200, json={"stdout": "/app\n", "stderr": "", "exitCode": 0}))]
    (tmp_path / "file").write_text("x")
    await env.upload_file(tmp_path / "file", "data/file")
    assert any("> /app/data/file" in call["command"] for call in platform.commands)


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


def test_watch_handles_a_missing_cost_and_a_task_named_verifier(tmp_path: Path) -> None:
    log = EventLog(tmp_path, "verifier-task__1__env")
    log.event("sandbox_created", sandbox_id="sb", provider="modal", usd_per_second=1)
    log.event("sandbox_destroyed", sandbox_id="sb", confirmed=True, cost_usd=None)
    view = read_trial(tmp_path, {})
    assert view.sandbox_usd < 1
    assert view.stage == "agent: sandbox destroyed"


async def test_compose_upload_creates_the_target_first(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path, compose=True)
    await env.start(force_build=False)
    (tmp_path / "file").write_text("x")
    await env.upload_file(tmp_path / "file", "/new/dir/file")
    commands = [call["command"] for call in platform.commands]
    made = next(i for i, command in enumerate(commands) if "mkdir -p /new/dir" in command)
    copied = next(i for i, command in enumerate(commands) if "main:/new/dir/file" in command)
    assert made < copied


async def test_compose_cli_env_is_not_set_by_the_task(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path, compose=True, persistent_env={"DOCKER_HOST": "tcp://elsewhere"})
    await env.start(force_build=False)
    up = next(call for call in platform.commands if "up -d" in call["command"])
    assert up["env"]["DOCKER_HOST"] == "unix:///var/run/docker.sock"
    assert (up["env"]["CPUS"], up["env"]["MEMORY"]) == ("2", "4096M")
    assert up["env"]["MAIN_IMAGE_NAME"] == "org/task:1"


async def test_extra_compose_file_still_uploads_the_environment_files(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = tmp_path / "extra.yaml"
    extra.write_text("services: {}\n")
    env = environment(tmp_path, extra_docker_compose=[extra])
    (tmp_path / "environment/Dockerfile").unlink()
    (tmp_path / "environment/data.txt").write_text("x")
    env.task_env_config.workdir = "/work"
    await env.start(force_build=False)
    assert any(" cp " in call["command"] and "main:/work" in call["command"] for call in platform.commands)


def test_fractional_cpus_are_accepted() -> None:
    assert ComputeSDKEnvironment.resource_capabilities().fractional_cpus


async def test_compose_file_may_name_the_main_image(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path, compose=True, image=None)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    image: org/main\n  api:\n    image: org/api\n"
    )
    env.task_env_config.workdir = "/work"
    await env.start(force_build=False)
    up = next(call["command"] for call in platform.commands if "up -d" in call["command"])
    assert "docker-compose-prebuilt" not in up
    assert "docker-compose-resources.json" in up
    assert up.index("docker-compose-keepalive.json") < up.index("environment/docker-compose.yaml")
    assert up.index("environment/docker-compose.yaml") < up.index("docker-compose-mounts.json")
    assert any("mkdir -p /work" in call["command"] for call in platform.commands)


async def test_dockerfile_only_task_builds_in_dind(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path, image=None)
    await env.start(force_build=False)
    assert platform.creates[0]["image"] == "docker:28.3.3-dind"
    build = next(call["command"] for call in platform.commands if " build" in call["command"])
    assert "docker-compose-build.yaml" in build
    assert "docker-compose-resources.json" in build
    await env.stop(delete=True)


async def test_compose_build_service_runs_build_and_ignore_buildable_pull(
    tmp_path: Path, platform: FakePlatform
) -> None:
    env = environment(tmp_path, compose=True, image=None)
    (tmp_path / "environment/docker-compose.yaml").write_text("services:\n  main:\n    build: .\n")
    await env.start(force_build=False)
    commands = [call["command"] for call in platform.commands]
    build_idx = next(i for i, cmd in enumerate(commands) if " build" in cmd)
    pull_idx = next(i for i, cmd in enumerate(commands) if "--ignore-buildable" in cmd)
    up_idx = next(i for i, cmd in enumerate(commands) if " up -d --no-build" in cmd)
    assert build_idx < pull_idx < up_idx
    await env.stop(delete=True)


async def test_dynamic_network_policy_switches_public_and_offline(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path)
    assert env.capabilities.dynamic_network_policy
    await env.start(force_build=False)
    await env.exec("true", timeout_sec=5)
    assert not platform.commands[-1]["command"].startswith("nsenter --net=")

    await env.set_network_policy(NetworkPolicy(network_mode=NetworkMode.NO_NETWORK))
    assert any("unshare --net=" in call["command"] for call in platform.commands)
    await env.exec("true", timeout_sec=5)
    assert platform.commands[-1]["command"].startswith("nsenter --net=")

    await env.set_network_policy(NetworkPolicy(network_mode=NetworkMode.PUBLIC))
    await env.exec("true", timeout_sec=5)
    assert not platform.commands[-1]["command"].startswith("nsenter --net=")
    await env.stop(delete=True)


async def test_compose_dynamic_network_policy_blocks_and_restores_egress(
    tmp_path: Path, platform: FakePlatform
) -> None:
    env = environment(tmp_path, compose=True, network_policy=NetworkPolicy(network_mode=NetworkMode.NO_NETWORK))
    await env.start(force_build=False)
    commands = [call["command"] for call in platform.commands]
    egress_cmd = next(cmd for cmd in commands if "HARBOR-EGRESS" in cmd and "-j DROP" in cmd)
    egress_idx = commands.index(egress_cmd)
    up_idx = next(i for i, cmd in enumerate(commands) if "up -d --no-build" in cmd)
    assert egress_idx < up_idx
    assert "set -e;" in egress_cmd and " && " in egress_cmd
    assert "ip6tables" in egress_cmd
    assert '! -i "$uplink" -o "$uplink" -j DROP' in egress_cmd
    assert "uplink6=$(ip -6 route show default" in egress_cmd
    assert '! -i "$uplink6" -o "$uplink6" -j DROP' in egress_cmd

    await env.set_network_policy(NetworkPolicy(network_mode=NetworkMode.PUBLIC))
    assert any("iptables -D DOCKER-USER -j HARBOR-EGRESS" in call["command"] for call in platform.commands)
    await env.stop(delete=True)

    # Compose services with network_mode: host bypass DOCKER-USER and must be refused under NO_NETWORK.
    host_dir = tmp_path / "host-net"
    host_dir.mkdir()
    host_env = environment(host_dir, compose=True, network_policy=NetworkPolicy(network_mode=NetworkMode.NO_NETWORK))
    (host_dir / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    image: org/app\n    network_mode: host\n"
    )
    with pytest.raises(ValueError, match="network_mode: host"):
        await host_env.start(force_build=False)
    await host_env.stop(delete=True)


def test_resource_capabilities_match_platform_contract() -> None:
    caps = ComputeSDKEnvironment.resource_capabilities()
    assert (caps.cpu_limit, caps.cpu_request, caps.memory_limit, caps.memory_request, caps.fractional_cpus) == (
        True,
        False,
        True,
        False,
        True,
    )


async def test_sdk_options_snapshot_secrets_region_and_context_id(tmp_path: Path, platform: FakePlatform) -> None:
    import uuid

    ctx = uuid.uuid4()
    env = environment(
        tmp_path,
        image=None,
        snapshot_id="snap-123",
        secrets="API_KEY, OTHER_KEY",
        region_class="us-east",
    )
    env.context_id = ctx
    await env.start(force_build=False)
    create = platform.creates[0]
    assert create["snapshotId"] == "snap-123"
    assert "image" not in create
    assert create["secrets"] == ["API_KEY", "OTHER_KEY"]
    assert create["regionClass"] == "us-east"
    assert create["label"] == f"harbor:trial-1:{ctx}"
    await env.stop(delete=True)


async def test_compose_interpolates_referenced_os_environ_safely(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOST_TOKEN", "from-host-secret")
    monkeypatch.setenv("MY_WORKDIR", "/workspace")
    monkeypatch.setenv("ALT_VAR", "alt-value")
    monkeypatch.setenv("COMMENT_SECRET", "do-not-leak-comment")
    monkeypatch.setenv("ESCAPED_SECRET", "do-not-leak-escaped")
    monkeypatch.setenv("COMPUTESDK_API_KEY", "csdk-platform-key")
    env = environment(tmp_path, compose=True)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "# $COMMENT_SECRET\n"
        "services:\n"
        "  api:\n"
        "    image: org/api\n"
        "    command: sh -c 'echo $$ESCAPED_SECRET'\n"
        "    environment:\n"
        "      - TOKEN=${HOST_TOKEN}\n"
        "      - WORKDIR=${MY_WORKDIR}\n"
        "      - ALT=${ALT_VAR-default}\n"
        "      - KEY=$COMPUTESDK_API_KEY\n"
    )
    await env.start(force_build=False)
    up = next(call for call in platform.commands if "up -d" in call["command"])
    assert up["env"]["HOST_TOKEN"] == "from-host-secret"
    assert up["env"]["MY_WORKDIR"] == "/workspace"
    assert up["env"]["ALT_VAR"] == "alt-value"
    assert "COMMENT_SECRET" not in up["env"]
    assert "ESCAPED_SECRET" not in up["env"]
    assert "COMPUTESDK_API_KEY" not in up["env"]
    assert "from-host-secret" in env._log._secrets
    # Non-secret env vars like MY_WORKDIR=/workspace must NOT be registered as secrets (N3).
    assert "/workspace" not in env._log._secrets
    await env.stop(delete=True)


async def test_image_user_probe_fails_over_from_daytona_without_dockerfile(
    tmp_path: Path, platform: FakePlatform
) -> None:
    env = environment(tmp_path)
    (tmp_path / "environment/Dockerfile").unlink()
    env = type(env)(
        environment_dir=env.environment_dir,
        environment_name="task",
        session_id="trial-1",
        trial_paths=env.trial_paths,
        task_env_config=env.task_env_config,
    )
    platform.replies = [
        (
            "id -u;",
            httpx.Response(
                200, json={"stdout": "1000\nagent\n/home/agent\n/home/agent\n", "stderr": "", "exitCode": 0}
            ),
        ),
        (
            "id -u;",
            httpx.Response(200, json={"stdout": "0\nroot\n/root\n/workspace\n", "stderr": "", "exitCode": 0}),
        ),
    ]
    await env.start(force_build=False)
    assert [create["provider"] for create in platform.creates] == ["daytona", "modal"]
    assert platform.destroyed == ["sb"]
    # Both the failover sandbox and the final sandbox are logged for spend accounting.
    events = [json.loads(line) for line in (tmp_path / "trial/computesdk/events.jsonl").read_text().splitlines()]
    assert len([e for e in events if e.get("event") == "sandbox_created"]) == 2
    await env.exec("true", timeout_sec=5)
    assert "u=agent" in platform.commands[-1]["command"]
    assert platform.commands[-1]["cwd"] == "/workspace"
    await env.stop(delete=True)


async def test_oom_error_is_mapped_to_sandbox_likely_oom(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path)
    await env.start(force_build=False)
    platform.replies = [("train", httpx.Response(500, json={"error": "container OOM killed", "code": "oom_killed"}))]
    with pytest.raises(SandboxLikelyOutOfMemoryError):
        await env.exec("train", timeout_sec=5)
    await env.stop(delete=True)


async def test_user_bind_mount_uploads_and_rejects_missing_source(tmp_path: Path, platform: FakePlatform) -> None:
    missing = environment(
        tmp_path,
        mounts=[{"type": "bind", "source": str(tmp_path / "does-not-exist"), "target": "/mnt/x"}],
    )
    with pytest.raises(ValueError, match="does not exist"):
        await missing.start(force_build=False)

    src = tmp_path / "data.txt"
    src.write_text("hello")
    env = environment(
        tmp_path,
        mounts=[{"type": "bind", "source": str(src), "target": "/mnt/data.txt"}],
    )
    await env.start(force_build=False)
    assert any("> /mnt/data.txt" in call["command"] for call in platform.commands)
    assert not any(
        "mkdir -p" in call["command"]
        and "> /mnt/data.txt" not in call["command"]
        and "/mnt/data.txt" in call["command"]
        for call in platform.commands
    )
    await env.stop(delete=True)


async def test_registry_auth_redacts_secrets_and_supports_env_ref(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GHCR_CREDS", "octocat:ghp_env_secret_999")
    docker_cfg = tmp_path / "docker-config.json"
    raw_auth = base64.b64encode(b"user:cfg_secret_777").decode()
    docker_cfg.write_text(
        json.dumps(
            {
                "auths": {
                    "quay.io": {
                        "auth": raw_auth,
                        "identitytoken": "id_tok_1234",
                        "password": "short",
                        "registrytoken": "reg_tok_5678",
                    }
                }
            }
        )
    )
    env = environment(
        tmp_path,
        compose=True,
        registry_auth={"ghcr.io": "env:GHCR_CREDS", "docker.io": "bob:pw123"},
        docker_config_path=str(docker_cfg),
    )
    assert "ghp_env_secret_999" in env._log._secrets
    assert "pw123" in env._log._secrets
    assert raw_auth in env._log._secrets
    assert "cfg_secret_777" in env._log._secrets
    assert "id_tok_1234" in env._log._secrets
    assert "short" in env._log._secrets
    assert "reg_tok_5678" in env._log._secrets
    await env.start(force_build=False)
    logins = [call for call in platform.commands if "docker login" in call["command"]]
    assert len(logins) == 2
    assert {call["env"]["HARBOR_REG_PASS"] for call in logins} == {"ghp_env_secret_999", "pw123"}
    trace = (tmp_path / "trial/computesdk/events.jsonl").read_text()
    for secret in ("ghp_env_secret_999", "pw123", "cfg_secret_777", "id_tok_1234", "reg_tok_5678"):
        assert secret not in trace
    await env.stop(delete=True)


async def test_compose_main_override_without_image_or_build_uses_dockerfile(
    tmp_path: Path, platform: FakePlatform
) -> None:
    env = environment(tmp_path, compose=True, image=None)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    depends_on:\n      - api\n  api:\n    image: alpine:3.21\n"
    )
    await env.start(force_build=False)
    build = next(call["command"] for call in platform.commands if " build" in call["command"])
    assert "docker-compose-build.yaml" in build
    assert "docker-compose-keepalive.json" not in build
    await env.stop(delete=True)


async def test_detached_streaming_drains_large_output_and_preserves_split_utf8(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(harbor_module, "_WATCH_CHUNK_BYTES", 4)
    env = environment(tmp_path, uncapped_output=True)
    await env.start(force_build=False)
    received: list[str] = []

    async def on_chunk(text: str, stream: str) -> None:
        if stream == "stdout":
            received.append(text)

    monkeypatch.setattr(env, "_output_callback", lambda: on_chunk)
    payload = b"ab\xf0\x9f\x98\x80cd"  # 4-byte emoji split across 4-byte chunk boundary!
    c1 = base64.b64encode(payload[:4]).decode()
    c2 = base64.b64encode(payload[4:]).decode()
    platform.replies = [
        ("setsid", httpx.Response(200, json={"exitCode": 0})),
        (".exit", httpx.Response(200, json={"exitCode": 0, "stdout": "0\n"})),
        ("tail -c +1", httpx.Response(200, json={"exitCode": 0, "stdout": c1})),
        ("tail -c +5", httpx.Response(200, json={"exitCode": 0, "stdout": c2})),
        ("tail -c +9", httpx.Response(200, json={"exitCode": 0, "stdout": ""})),
        ("tail -c +1", httpx.Response(200, json={"exitCode": 0, "stdout": ""})),
        (".out", httpx.Response(200, json={"exitCode": 0, "stdout": f"{len(payload)}\n/tmp/part"})),
        (".err", httpx.Response(200, json={"exitCode": 0, "stdout": "0\n"})),
    ]
    platform.files["/tmp/part"] = base64.b64encode(payload).decode()
    result = await env.exec("echo emoji", timeout_sec=5)
    assert result.stdout == "ab\U0001f600cd"
    assert "".join(received) == "ab\U0001f600cd"
    await env.stop(delete=True)


async def test_transient_create_503_and_404_exec_map_to_runtime_request_error(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(import_module("computesdk.compute"), "_CREATE_DEADLINE_S", 0.05)
    monkeypatch.setattr(import_module("computesdk.compute"), "_CREATE_POLL_S", 0.001)

    orig_sleep = asyncio.sleep

    async def _fast_sleep(_seconds: float) -> None:
        await orig_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
    pool_before = len(harbor_module._CLIENT_POOL)
    platform.create_errors["daytona"] = httpx.Response(503, json={"error": "overloaded"})
    platform.create_errors["modal"] = httpx.Response(503, json={"error": "overloaded"})
    env = environment(tmp_path, watch_interval_sec=0, lease_sec=0)
    with pytest.raises(RuntimeRequestError):
        await env.start(force_build=False)
    assert len(harbor_module._CLIENT_POOL) == pool_before

    platform.create_errors.clear()
    env2 = environment(tmp_path / "t2", watch_interval_sec=0, lease_sec=0)
    await env2.start(force_build=False)
    platform.replies = [("cmd", httpx.Response(404, json={"error": "sandbox not found"}))]
    with pytest.raises(RuntimeRequestError):
        await env2.exec("cmd", timeout_sec=5)
    platform.file_errors = [httpx.Response(500, json={"error": "io error"})] * 4
    with pytest.raises(RuntimeRequestError):
        await env2._write_bytes(b"abc", "/tmp/x")
    # _check() and corrupt base64 in _read_bytes() must both raise RuntimeRequestError (R1-4).
    platform.replies = [("base64 <", httpx.Response(200, json={"stdout": "3\n/tmp/bad", "stderr": "", "exitCode": 0}))]
    platform.files["/tmp/bad"] = "!!!not-base64!!!"
    with pytest.raises(RuntimeRequestError):
        await env2._read_bytes("/tmp/x")
    with pytest.raises(RuntimeRequestError):
        env2._check(ExecResult(stdout="", stderr="disk full", return_code=1), "write /tmp/x")
    await env2.stop(delete=True)


async def test_mounts_allow_compose_volumes_and_enforce_single_container_read_only(
    tmp_path: Path, platform: FakePlatform
) -> None:
    compose_env = environment(
        tmp_path / "c",
        compose=True,
        mounts=[{"type": "volume", "source": "cache_vol", "target": "/cache"}],
    )
    await compose_env.start(force_build=False)
    await compose_env.stop(delete=True)

    src = tmp_path / "ro.txt"
    src.write_text("readonly")
    ro_env = environment(
        tmp_path / "ro",
        mounts=[{"type": "bind", "source": str(src), "target": "/mnt/ro.txt", "read_only": True}],
    )
    await ro_env.start(force_build=False)
    assert any(
        "mount -o remount,ro,bind /mnt/ro.txt" in call["command"] and "chmod -R a-w /mnt/ro.txt" in call["command"]
        for call in platform.commands
    )
    await ro_env.stop(delete=True)


async def test_force_build_respects_snapshot_id(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path, image=None, snapshot_id="snap-999")
    await env.start(force_build=True)
    assert platform.creates[0]["snapshotId"] == "snap-999"
    assert env._compose is None
    await env.stop(delete=True)


def test_as_user_includes_chroot_userspec_fallback_preserving_cwd() -> None:
    wrapped = _as_user("id", "1000:1000", keep_home=False)
    assert 'chroot --userspec="$uid:$gid"' in wrapped
    assert 'cd "$1"' in wrapped


def test_shared_client_has_bounded_high_concurrency_pool() -> None:
    client = Compute(api_key="test-key")
    pool = client._client._http._transport._pool  # type: ignore[union-attr]
    assert pool._max_connections == 500
    assert pool._max_keepalive_connections == 250


async def test_cancel_during_image_probe_destroys_sandbox(tmp_path: Path, platform: FakePlatform) -> None:
    env = environment(tmp_path)
    (tmp_path / "environment/Dockerfile").unlink()
    env = type(env)(
        environment_dir=env.environment_dir,
        environment_name="task",
        session_id="trial-1",
        trial_paths=env.trial_paths,
        task_env_config=env.task_env_config,
    )
    gate = asyncio.Event()

    async def cancelled_probe(sandbox: Any, provider: str) -> bool:
        gate.set()
        await asyncio.Future()  # never completes until cancelled
        return False

    env._probe_image_identity = cancelled_probe  # type: ignore[method-assign]
    task = asyncio.create_task(env.start(force_build=False))
    await gate.wait()
    # Cancel the inner _creating task directly so it raises CancelledError before returning sandbox (N7).
    assert env._creating is not None
    env._creating.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await env.stop(delete=True)
    assert platform.destroyed == ["sb"]


async def test_failed_start_preserves_compute_to_settle_unsettled_creates(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(import_module("computesdk.compute"), "_CREATE_DEADLINE_S", 0.05)
    monkeypatch.setattr(import_module("computesdk.compute"), "_CREATE_POLL_S", 0.001)
    platform.create_errors["daytona"] = refused_create()[1]
    platform.create_errors["modal"] = httpx.Response(400, json={"error": "bad image"})
    env = environment(tmp_path, provider_order="daytona,modal", lease_sec=900)
    with pytest.raises(SandboxBuildFailedError):
        await env.start(force_build=False)
    assert env._unsettled == [("daytona", "harbor:trial-1")]
    assert env._compute is not None
    platform.listed = [{"id": "sb", "status": "running", "provider": "daytona", "label": "harbor:trial-1"}]
    await env.stop(delete=True)
    assert "sb" in platform.destroyed


async def test_image_probe_skips_second_image_user_provider_and_keeps_home_workdir(
    tmp_path: Path, platform: FakePlatform
) -> None:
    env = environment(tmp_path, provider_order="daytona,daytona,modal")
    (tmp_path / "environment/Dockerfile").unlink()
    env = type(env)(
        environment_dir=env.environment_dir,
        environment_name="task",
        session_id="trial-1",
        trial_paths=env.trial_paths,
        task_env_config=env.task_env_config,
        provider_order="daytona,daytona,modal",
    )
    platform.replies = [
        ("id -u;", httpx.Response(200, json={"stdout": "1000\nagent\n/home/agent\n/home/agent\n", "exitCode": 0})),
        ("id -u;", httpx.Response(200, json={"stdout": "0\nroot\n/root\n/root\n", "exitCode": 0})),
    ]
    await env.start(force_build=False)
    # Second daytona entry must be skipped after first detects non-root user (N5).
    assert [c["provider"] for c in platform.creates] == ["daytona", "modal"]
    # Root shell defaulting to /root must not be mistaken for an explicit image WORKDIR.
    assert env._image_workdir is None
    await env.stop(delete=True)


async def test_failed_probe_after_sandbox_created_keeps_compute_for_stop_cleanup(
    tmp_path: Path, platform: FakePlatform
) -> None:
    env = environment(tmp_path)
    (tmp_path / "environment/Dockerfile").unlink()
    env = type(env)(
        environment_dir=env.environment_dir,
        environment_name="task",
        session_id="trial-1",
        trial_paths=env.trial_paths,
        task_env_config=env.task_env_config,
    )

    async def boom_probe(sandbox: Any, provider: str) -> bool:
        raise RuntimeError("probe exploded")

    env._probe_image_identity = boom_probe  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="probe exploded"):
        await env.start(force_build=False)
    assert env._sandbox is not None
    assert env._compute is not None
    await env.stop(delete=True)
    assert platform.destroyed == ["sb"]


async def test_shared_compute_client_pool_reuses_and_closes(tmp_path: Path, platform: FakePlatform) -> None:
    env1 = environment(tmp_path / "t1")
    env2 = environment(tmp_path / "t2")
    await env1.start(force_build=False)
    await env2.start(force_build=False)
    assert env1._compute is env2._compute
    await env1.stop(delete=True)
    assert not env2._compute._client._http.is_closed
    await env2.stop(delete=True)
    assert env2._compute is None


async def test_live_output_streaming_and_uncapped_output(
    tmp_path: Path, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = environment(tmp_path, uncapped_output=True)
    await env.start(force_build=False)
    received: list[tuple[str, str]] = []

    async def on_chunk(text: str, stream: str) -> None:
        received.append((stream, text))

    monkeypatch.setattr(env, "_output_callback", lambda: on_chunk)
    platform.replies = [
        ("setsid", httpx.Response(200, json={"exitCode": 0})),
        (".exit", httpx.Response(200, json={"exitCode": 0, "stdout": "0\n"})),
        ("tail -c +1", httpx.Response(200, json={"exitCode": 0, "stdout": "aGk="})),
        ("tail -c +1", httpx.Response(200, json={"exitCode": 0, "stdout": ""})),
        (".out", httpx.Response(200, json={"exitCode": 0, "stdout": "2\n/tmp/part"})),
        (".err", httpx.Response(200, json={"exitCode": 0, "stdout": "0\n"})),
    ]
    platform.files["/tmp/part"] = "aGk="
    result = await env.exec("echo hi", timeout_sec=5)
    assert result.stdout == "hi"
    assert ("stdout", "hi") in received
    await env.stop(delete=True)


def test_preflight_requires_an_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COMPUTESDK_API_KEY", raising=False)
    monkeypatch.delenv("COMPUTE_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="COMPUTESDK_API_KEY"):
        ComputeSDKEnvironment.preflight()
