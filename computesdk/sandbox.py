"""A running sandbox and its filesystem, commands and processes."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from datetime import datetime
from inspect import isawaitable
from typing import Any
from urllib.parse import quote

from ._client import PlatformClient
from .exceptions import ApiError, ClientError, CommandTimeoutError, SandboxNotFoundError
from .types import CommandResult, FileEntry, ProcessInfo, SandboxInfo

SANDBOXES = "/api/v1/sandboxes"
COMMAND_TIMEOUT_LIMIT_S = 790.0
_MAX_PROCESS_TIMEOUT_MS = 2_147_483_647
_PROCESS_EXIT_GRACE_S = 10.0
COMMAND_LENGTH_LIMIT_BYTES = 64 * 1024
FILE_CONTENT_LIMIT_CHARS = 32 * 1024 * 1024
_BOOTING_RETRY_WINDOW_S = 60.0

OutputCallback = Callable[[str], Awaitable[None] | None]
_logger = logging.getLogger(__name__)


async def _with_booting_retry(call: Callable[[], Awaitable[Any]]) -> Any:
    """Retries ``sandbox_booting`` with exponential backoff for up to 60s."""
    deadline = time.monotonic() + _BOOTING_RETRY_WINDOW_S
    delay = 0.5
    while True:
        try:
            return await call()
        except ApiError as error:
            if error.code != "sandbox_booting" or time.monotonic() >= deadline:
                raise
            await asyncio.sleep(delay)
            delay = min(delay * 2, 8.0)


def _check_command(command: str) -> None:
    if not command:
        raise ClientError("bad_request", "command must be non-empty")
    if len(command.encode()) > COMMAND_LENGTH_LIMIT_BYTES:
        raise ClientError(
            "command_too_long",
            f"Commands are limited to {COMMAND_LENGTH_LIMIT_BYTES} bytes; write a script file and run that instead",
        )


def _new_output(output: str, total_bytes: object, seen: int) -> tuple[str, int, int]:
    encoded = output.encode()
    total = total_bytes if isinstance(total_bytes, int) else len(encoded)
    added = total - seen
    if added <= 0:
        return "", seen, 0
    return encoded[-added:].decode(errors="replace"), total, max(0, added - len(encoded))


def _process_duration_ms(process: ProcessInfo) -> int:
    try:
        start = datetime.fromisoformat(process.raw["startedAt"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(process.raw["exitedAt"].replace("Z", "+00:00"))
    except (AttributeError, KeyError, TypeError, ValueError):
        return 0
    return max(0, int((end - start).total_seconds() * 1000))


class FileSystem:
    """Text file operations under ``/api/v1/sandboxes/{id}/files``. Paths must be absolute."""

    def __init__(self, sandbox: Sandbox) -> None:
        self._sandbox = sandbox

    @property
    def _path(self) -> str:
        return f"{SANDBOXES}/{self._sandbox.id}/files"

    async def _view(self, path: str) -> dict[str, Any]:
        try:
            view: dict[str, Any] = await _with_booting_retry(
                lambda: self._sandbox._client.get(self._path, params={"path": path})
            )
            return view
        except SandboxNotFoundError as error:
            raise FileNotFoundError(path) from error

    async def read_file(self, path: str) -> str:
        view = await self._view(path)
        if view.get("type") != "file":
            raise IsADirectoryError(path)
        return view.get("content") or ""

    async def write_file(self, path: str, content: str) -> None:
        if len(content) > FILE_CONTENT_LIMIT_CHARS:
            raise ClientError("payload_too_large", f"File content is limited to {FILE_CONTENT_LIMIT_CHARS} characters")
        await _with_booting_retry(
            lambda: self._sandbox._client.post(self._path, {"path": path, "content": content}, idempotent=True)
        )

    async def mkdir(self, path: str) -> None:
        await _with_booting_retry(
            lambda: self._sandbox._client.post(self._path, {"path": path, "mkdir": True}, idempotent=True)
        )

    async def readdir(self, path: str) -> list[FileEntry]:
        view = await self._view(path)
        if view.get("type") != "directory":
            raise NotADirectoryError(path)
        return [FileEntry.from_api(entry) for entry in view.get("entries") or []]

    async def exists(self, path: str) -> bool:
        try:
            await self._view(path)
        except FileNotFoundError:
            return False
        return True

    async def remove(self, path: str) -> None:
        try:
            await _with_booting_retry(lambda: self._sandbox._client.delete(self._path, params={"path": path}))
        except SandboxNotFoundError as error:
            raise FileNotFoundError(path) from error


class Sandbox:
    """A platform sandbox. Create one with ``Compute.sandbox.create()``."""

    def __init__(
        self,
        client: PlatformClient,
        info: SandboxInfo,
        *,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._client = client
        self.info = info
        self._env = dict(env or {})
        self.filesystem = FileSystem(self)

    @property
    def id(self) -> str:
        return self.info.id

    @property
    def sandbox_id(self) -> str:
        return self.info.id

    @property
    def provider(self) -> str | None:
        return self.info.provider

    def __repr__(self) -> str:
        return f"Sandbox(id={self.id!r}, provider={self.provider!r}, status={self.info.status!r})"

    async def __aenter__(self) -> Sandbox:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.destroy()

    def _command_body(
        self,
        command: str,
        cwd: str | None,
        env: Mapping[str, str] | None,
        timeout: float | None,
    ) -> dict[str, Any]:
        _check_command(command)
        body: dict[str, Any] = {"command": command}
        if timeout is not None:
            if not math.isfinite(timeout) or not 0.001 <= timeout <= _MAX_PROCESS_TIMEOUT_MS / 1000:
                raise ClientError(
                    "bad_request",
                    f"timeout must be between 0.001 and {_MAX_PROCESS_TIMEOUT_MS / 1000} seconds",
                )
            body["timeoutMs"] = int(timeout * 1000)
        if cwd is not None:
            body["cwd"] = cwd
        merged = {**self._env, **(env or {})}
        if merged:
            body["env"] = merged
        return body

    async def run_command(
        self,
        command: str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        on_stdout: OutputCallback | None = None,
        on_stderr: OutputCallback | None = None,
    ) -> CommandResult:
        """Run a shell command and wait for it to exit.

        ``timeout`` is in seconds. Above 790 seconds the SDK starts one tracked
        process and waits for it in bounded requests. Output callbacks receive
        new output as it becomes available. A non-zero exit code is returned.
        """
        body = self._command_body(command, cwd, env, timeout)
        path = f"{SANDBOXES}/{self.id}/commands"
        http_timeout = (timeout or COMMAND_TIMEOUT_LIMIT_S) + 30.0
        try:
            if timeout is not None and body["timeoutMs"] > COMMAND_TIMEOUT_LIMIT_S * 1000:
                try:
                    job = await self._start_process(body)
                except ApiError as error:
                    if error.code != "process_runtime_unavailable":
                        raise
                    # The image can't run the daemon and nothing started: run
                    # the command buffered at the route limit instead.
                    _logger.warning("%s; running the command with a %ds timeout", error, COMMAND_TIMEOUT_LIMIT_S)
                    body = {**body, "timeoutMs": int(COMMAND_TIMEOUT_LIMIT_S * 1000)}
                    http_timeout = COMMAND_TIMEOUT_LIMIT_S + 30.0
                else:
                    return await self._follow_tracked_command(job, body, on_stdout, on_stderr)
            if on_stdout is None and on_stderr is None:
                data = await _with_booting_retry(lambda: self._client.post(path, body, timeout=http_timeout))
                return CommandResult.from_api(data)
            streamed: CommandResult = await _with_booting_retry(
                lambda: self._stream(path, body, http_timeout, on_stdout, on_stderr)
            )
            return streamed
        except ApiError as error:
            if error.code in ("command_timeout", "timeout"):
                raise CommandTimeoutError(str(error)) from error
            raise

    async def _follow_tracked_command(
        self,
        job: ProcessInfo,
        body: dict[str, Any],
        on_stdout: OutputCallback | None,
        on_stderr: OutputCallback | None,
    ) -> CommandResult:
        deadline = body["timeoutMs"] / 1000 + _PROCESS_EXIT_GRACE_S
        try:
            return await asyncio.wait_for(self._follow_command(job.id, on_stdout, on_stderr), timeout=deadline)
        except (Exception, asyncio.CancelledError) as error:
            await self._stop_tracked_command(job.id)
            if isinstance(error, asyncio.TimeoutError):
                raise CommandTimeoutError(f"Command timed out (job {job.id})") from error
            raise

    async def _stop_tracked_command(self, job_id: str) -> None:
        with suppress(ClientError, ApiError, asyncio.TimeoutError):
            await asyncio.wait_for(self.kill_process(job_id, "SIGKILL"), timeout=10)

    async def _follow_command(
        self, job_id: str, on_stdout: OutputCallback | None, on_stderr: OutputCallback | None
    ) -> CommandResult:
        wait_s = 1.0 if on_stdout is not None or on_stderr is not None else 20.0
        seen = {"stdout": 0, "stderr": 0}
        while True:
            status = await self.wait_process(job_id, timeout=wait_s)
            for name, output, callback in (
                ("stdout", status.stdout, on_stdout),
                ("stderr", status.stderr, on_stderr),
            ):
                if callback is not None:
                    chunk, seen[name], skipped = _new_output(output or "", status.raw.get(f"{name}Bytes"), seen[name])
                    if skipped:
                        _logger.warning("Lost %d bytes of %s before polling tracked job %s", skipped, name, job_id)
                    if chunk:
                        acknowledgement = callback(chunk)
                        if isawaitable(acknowledgement):
                            await acknowledgement
            if status.status == "exited":
                return CommandResult(
                    stdout=status.stdout or "",
                    stderr=status.stderr or "",
                    exit_code=status.exit_code if status.exit_code is not None else 128,
                    duration_ms=_process_duration_ms(status),
                )

    async def _stream(
        self,
        path: str,
        body: dict[str, Any],
        http_timeout: float,
        on_stdout: OutputCallback | None,
        on_stderr: OutputCallback | None,
    ) -> CommandResult:
        stdout: list[str] = []
        stderr: list[str] = []
        async for event, data in self._client.stream_events(path, body, timeout=http_timeout):
            data = data if isinstance(data, dict) else {}
            if event in ("stdout", "stderr"):
                chunk = str(data.get("chunk", ""))
                (stdout if event == "stdout" else stderr).append(chunk)
                callback = on_stdout if event == "stdout" else on_stderr
                if callback is not None:
                    result = callback(chunk)
                    if asyncio.iscoroutine(result):
                        await result
            elif event == "exit":
                return CommandResult(
                    stdout="".join(stdout),
                    stderr="".join(stderr),
                    exit_code=int(data.get("exitCode", -1)),
                    duration_ms=int(data.get("durationMs") or 0),
                    command_id=data.get("commandId"),
                    timed_out=bool(data.get("timedOut")),
                    truncated=bool(data.get("truncated")),
                )
            elif event == "error":
                raise ApiError(500, str(data.get("error") or data.get("message") or "command failed"), data)
        raise ClientError("stream_ended", "Command stream ended without an exit event")

    async def start_process(
        self,
        command: str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        stdin: bool = False,
    ) -> ProcessInfo:
        """Start a background process, optionally with an execution deadline in seconds."""
        body = self._command_body(command, cwd, env, timeout)
        if stdin:
            body["stdin"] = True
        return await self._start_process(body)

    async def _start_process(self, body: dict[str, Any]) -> ProcessInfo:
        data = await _with_booting_retry(
            lambda: self._client.post(f"{SANDBOXES}/{self.id}/processes", body, timeout=70.0)
        )
        return ProcessInfo.from_api(data["process"])

    async def get_process(self, process_id: str) -> ProcessInfo:
        data = await self._client.get(f"{SANDBOXES}/{self.id}/processes/{quote(process_id, safe='')}")
        return ProcessInfo.from_api(data["process"])

    async def list_processes(self) -> list[ProcessInfo]:
        data = await self._client.get(f"{SANDBOXES}/{self.id}/processes")
        return [ProcessInfo.from_api(p) for p in data.get("processes") or []]

    async def wait_process(self, process_id: str, *, timeout: float | None = None) -> ProcessInfo:
        body = {"timeoutMs": int(timeout * 1000)} if timeout else {}
        data = await self._client.post(
            f"{SANDBOXES}/{self.id}/processes/{quote(process_id, safe='')}/wait",
            body,
            timeout=(timeout or COMMAND_TIMEOUT_LIMIT_S) + 30.0,
            idempotent=True,
        )
        return ProcessInfo.from_api(data["process"])

    async def kill_process(self, process_id: str, signal: str | None = None) -> None:
        await self._client.post(
            f"{SANDBOXES}/{self.id}/processes/{quote(process_id, safe='')}/kill",
            {"signal": signal} if signal else {},
            idempotent=True,
        )

    async def get_url(self, port: int, *, protocol: str | None = None, public: bool = False) -> str:
        """Preview URL for ``port``. ``public=True`` asks for a permanent unauthenticated URL."""
        path = f"{SANDBOXES}/{self.id}/urls"
        try:
            if public:
                body: dict[str, Any] = {"port": port}
                if protocol:
                    body["protocol"] = protocol
                data = await self._client.post(path, body, idempotent=True)
            else:
                data = await self._client.get(path, params={"port": str(port), "protocol": protocol})
        except ApiError as error:
            if error.status == 501:
                raise ClientError(
                    "urls_unsupported", f"{self.provider or 'This provider'} has no preview URLs"
                ) from error
            raise
        return str(data["url"])

    async def refresh(self) -> SandboxInfo:
        data = await self._client.get(f"{SANDBOXES}/{self.id}")
        self.info = SandboxInfo.from_api(data["sandbox"])
        return self.info

    async def extend(self, timeout: float) -> SandboxInfo:
        """Set the sandbox's lifetime to ``timeout`` seconds counted from its creation.

        A shorter lifetime than the current one changes nothing. Raises ``ApiError`` with code
        ``extend_unsupported`` where the provider can't extend a running sandbox.
        """
        data = await self._client.post(
            f"{SANDBOXES}/{self.id}/extend", {"timeoutMs": int(timeout * 1000)}, idempotent=True
        )
        self.info = SandboxInfo.from_api(data["sandbox"])
        return self.info

    async def destroy(self) -> None:
        """Destroy the sandbox. Destroying an already-destroyed sandbox is a no-op."""
        try:
            await self._client.delete(f"{SANDBOXES}/{self.id}")
        except SandboxNotFoundError:
            pass
