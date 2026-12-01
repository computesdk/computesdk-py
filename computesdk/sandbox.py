"""A running sandbox and its filesystem, commands and processes."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import quote

from ._client import PlatformClient
from .exceptions import ApiError, ClientError, CommandTimeoutError, SandboxNotFoundError
from .types import CommandResult, FileEntry, ProcessInfo, SandboxInfo

SANDBOXES = "/api/v1/sandboxes"
COMMAND_TIMEOUT_LIMIT_S = 290.0
COMMAND_LENGTH_LIMIT_BYTES = 64 * 1024
FILE_CONTENT_LIMIT_CHARS = 32 * 1024 * 1024
_BOOTING_RETRY_WINDOW_S = 60.0

OutputCallback = Callable[[str], Awaitable[None] | None]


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
            if timeout <= 0 or timeout > COMMAND_TIMEOUT_LIMIT_S:
                raise ClientError(
                    "bad_request",
                    f"timeout must be in (0, {COMMAND_TIMEOUT_LIMIT_S:.0f}] seconds; use start_process for longer work",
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

        ``timeout`` is in seconds (max 290). Passing ``on_stdout``/``on_stderr`` streams
        output as it arrives. A non-zero exit code is returned, not raised.
        """
        body = self._command_body(command, cwd, env, timeout)
        path = f"{SANDBOXES}/{self.id}/commands"
        http_timeout = (timeout or COMMAND_TIMEOUT_LIMIT_S) + 30.0
        try:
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
        stdin: bool = False,
    ) -> ProcessInfo:
        """Start a background process (servers, jobs longer than 290s)."""
        body = self._command_body(command, cwd, env, None)
        if stdin:
            body["stdin"] = True
        data = await _with_booting_retry(lambda: self._client.post(f"{SANDBOXES}/{self.id}/processes", body))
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

    async def destroy(self) -> None:
        """Destroy the sandbox. Destroying an already-destroyed sandbox is a no-op."""
        try:
            await self._client.delete(f"{SANDBOXES}/{self.id}")
        except SandboxNotFoundError:
            pass
