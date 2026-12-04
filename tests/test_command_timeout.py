import asyncio
import json

import httpx
import pytest

from computesdk._client import ClientConfig, PlatformClient
from computesdk.exceptions import ApiError, ClientError, CommandTimeoutError
from computesdk.sandbox import Sandbox
from computesdk.types import SandboxInfo


def sandbox(http: httpx.AsyncClient) -> Sandbox:
    return Sandbox(
        PlatformClient(ClientConfig(api_key="test"), http_client=http),
        SandboxInfo.from_api({"id": "sandbox"}),
    )


async def test_long_command_starts_once_and_waits_for_the_same_job() -> None:
    calls: list[tuple[str, dict]] = []
    stdout: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path.rsplit("/sandboxes/sandbox", 1)[1]
        calls.append((path, json.loads(request.content)))
        if path == "/processes":
            return httpx.Response(201, json={"process": {"jobId": "job", "status": "running"}})
        assert path == "/processes/job/wait"
        if len(calls) == 2:
            state = {"status": "running", "stdout": "é!"}
        else:
            state = {"status": "exited", "exitCode": 3, "stdout": "!xyz", "stdoutBytes": 6}
        return httpx.Response(200, json={"process": {"jobId": "job", **state}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        result = await sandbox(http).run_command("test", timeout=900, cwd="/work", on_stdout=stdout.append)

    assert calls == [
        ("/processes", {"command": "test", "timeoutMs": 900000, "cwd": "/work"}),
        ("/processes/job/wait", {"timeoutMs": 1000}),
        ("/processes/job/wait", {"timeoutMs": 1000}),
    ]
    assert stdout == ["é!", "xyz"]
    assert result.stdout == "!xyz"
    assert result.exit_code == 3


async def test_transport_failure_does_not_replay_process_start() -> None:
    starts = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal starts
        starts += 1
        raise httpx.ReadError("response lost", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ClientError, match="response lost"):
            await sandbox(http).run_command("test", timeout=900)
    assert starts == 1


async def test_tracking_warns_when_output_has_a_gap(caplog: pytest.LogCaptureFixture) -> None:
    stdout: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/processes"):
            return httpx.Response(201, json={"process": {"jobId": "job", "status": "running"}})
        return httpx.Response(
            200,
            json={"process": {"jobId": "job", "status": "exited", "exitCode": 0, "stdout": "tail", "stdoutBytes": 10}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await sandbox(http).run_command("test", timeout=900, on_stdout=stdout.append)

    assert stdout == ["tail"]
    assert "Lost 6 bytes of stdout" in caplog.text


async def test_client_deadline_attempts_to_kill_tracked_job(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    async def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path.rsplit("/", 1)[1])
        if calls[-1] == "processes":
            return httpx.Response(201, json={"process": {"jobId": "job", "status": "running"}})
        assert calls[-1] == "kill"
        assert json.loads(request.content) == {"signal": "SIGKILL"}
        return httpx.Response(204)

    monkeypatch.setattr("computesdk.sandbox._PROCESS_EXIT_GRACE_S", -900.0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(CommandTimeoutError, match="job"):
            await sandbox(http).run_command("test", timeout=900)
    assert calls == ["processes", "kill"]


async def test_cancelling_long_command_stops_the_tracked_job() -> None:
    waiting = asyncio.Event()
    calls = []

    async def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path.rsplit("/", 1)[1])
        if calls[-1] == "processes":
            return httpx.Response(201, json={"process": {"jobId": "job", "status": "running"}})
        if calls[-1] == "wait":
            waiting.set()
            await asyncio.Future()
        assert calls[-1] == "kill"
        assert json.loads(request.content) == {"signal": "SIGKILL"}
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        task = asyncio.create_task(sandbox(http).run_command("test", timeout=900))
        await asyncio.wait_for(waiting.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert calls == ["processes", "wait", "kill"]


@pytest.mark.parametrize("fail_callback", [True, False])
async def test_follow_failure_stops_the_tracked_job(fail_callback: bool) -> None:
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path.rsplit("/", 1)[1])
        if calls[-1] == "processes":
            return httpx.Response(201, json={"process": {"jobId": "job", "status": "running"}})
        if calls[-1] == "wait":
            if not fail_callback:
                return httpx.Response(403, json={"error": "wait rejected"})
            return httpx.Response(200, json={"process": {"jobId": "job", "status": "running", "stdout": "hi"}})
        assert calls[-1] == "kill"
        assert json.loads(request.content) == {"signal": "SIGKILL"}
        return httpx.Response(204)

    def callback(_: str) -> None:
        raise ValueError("callback failed")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ValueError if fail_callback else ApiError, match="callback failed|wait rejected"):
            await sandbox(http).run_command("test", timeout=900, on_stdout=callback)
    assert calls == ["processes", "wait", "kill"]


async def test_runtime_unavailable_runs_the_command_buffered_once(caplog: pytest.LogCaptureFixture) -> None:
    calls: list[tuple[str, dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path.rsplit("/sandboxes/sandbox", 1)[1]
        calls.append((path, json.loads(request.content)))
        if path == "/processes":
            return httpx.Response(
                501,
                json={
                    "error": "This sandbox image can't run tracked processes: musl libc",
                    "code": "process_runtime_unavailable",
                },
            )
        assert path == "/commands"
        return httpx.Response(200, json={"stdout": "ok\n", "stderr": "", "exitCode": 0, "durationMs": 5})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        result = await sandbox(http).run_command("test", timeout=1800, cwd="/work")

    assert calls == [
        ("/processes", {"command": "test", "timeoutMs": 1800000, "cwd": "/work"}),
        ("/commands", {"command": "test", "timeoutMs": 790000, "cwd": "/work"}),
    ]
    assert result.stdout == "ok\n"
    assert "running the command with a 790s timeout" in caplog.text


async def test_other_start_failures_are_not_retried_buffered() -> None:
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path.rsplit("/", 1)[1])
        return httpx.Response(502, json={"error": "Process failed to start in the sandbox"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ApiError, match="failed to start"):
            await sandbox(http).run_command("test", timeout=1800)
    assert paths == ["processes"]
