"""Deep Agents (LangChain) sandbox backend on ComputeSDK.

``ComputeSDKSandbox`` runs Deep Agents' shell and filesystem tools in a ComputeSDK
sandbox on any provider. Install with ``pip install "computesdk[deepagents]"``::

    from deepagents import create_deep_agent
    from computesdk.deepagents import ComputeSDKSandbox

    with ComputeSDKSandbox.create(provider="e2b") as backend:
        agent = create_deep_agent(model=..., backend=backend)

Deep Agents calls backends synchronously, while the ComputeSDK client is async, so each
backend owns a private event loop on a daemon thread and drives the client there.
"""

from __future__ import annotations

import asyncio
import base64
import shlex
import threading
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from concurrent.futures import Future
from typing import Any, TypeVar

try:
    from deepagents.backends.protocol import ExecuteResponse, FileDownloadResponse, FileUploadResponse, WriteResult
    from deepagents.backends.sandbox import BaseSandbox
except ImportError as exc:  # pragma: no cover
    raise ImportError('computesdk.deepagents requires Deep Agents: pip install "computesdk[deepagents]"') from exc

from .compute import Compute
from .exceptions import CommandTimeoutError
from .sandbox import COMMAND_LENGTH_LIMIT_BYTES, COMMAND_TIMEOUT_LIMIT_S, Sandbox

T = TypeVar("T")

_B64_CHUNK_CHARS = 4 * 1024 * 1024
_MISSING_EXIT, _IS_DIR_EXIT, _DENIED_EXIT, _NOT_DIR_EXIT = 3, 4, 5, 6
_TIMEOUT_EXIT = 124


class _LoopThread:
    """An event loop on a daemon thread; the async client lives and runs only there."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="computesdk-deepagents", daemon=True)
        self._thread.start()

    def submit(self, coro: Coroutine[Any, Any, T]) -> Future[T]:
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def run(self, coro: Coroutine[Any, Any, T]) -> T:
        return self.submit(coro).result()

    async def arun(self, coro: Coroutine[Any, Any, T]) -> T:
        return await asyncio.wrap_future(self.submit(coro))

    def close(self) -> None:
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5)
        if not self._loop.is_running():
            self._loop.close()


class ComputeSDKSandbox(BaseSandbox):
    """A Deep Agents ``SandboxBackendProtocol`` backed by a ComputeSDK platform sandbox.

    Build one with ``create()`` (new sandbox, destroyed on ``destroy()`` or context exit)
    or ``attach()`` (existing sandbox, left running on context exit). Commands default
    to a 790-second timeout; pass a longer ``timeout`` for longer commands.
    Command timeout errors are reported as exit code 124.
    """

    def __init__(self, *, _compute: Compute, _sandbox: Sandbox, _runner: _LoopThread, _owned: bool) -> None:
        self._compute = _compute
        self._sandbox = _sandbox
        self._runner = _runner
        self._owned = _owned
        self._closed = False
        # Agents issue dependent tool calls in parallel (write_file + execute). Each operation waits
        # for the uploads that reached the loop before it, so a command sees the file written ahead
        # of it; commands still run concurrently with each other.
        self._uploads: set[asyncio.Future[Any]] = set()

    @classmethod
    def create(
        cls,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        org: str | None = None,
        **create_kwargs: Any,
    ) -> ComputeSDKSandbox:
        """Create a sandbox. ``create_kwargs`` are those of ``compute.sandbox.create()``."""
        return cls._open(api_key, base_url, org, owned=True, open_=lambda c: c.sandbox.create(**create_kwargs))

    @classmethod
    def attach(
        cls,
        sandbox_id: str,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        org: str | None = None,
    ) -> ComputeSDKSandbox:
        """Wrap an existing running sandbox without taking ownership of it."""
        return cls._open(api_key, base_url, org, owned=False, open_=lambda c: c.sandbox.get(sandbox_id))

    @classmethod
    def _open(
        cls,
        api_key: str | None,
        base_url: str | None,
        org: str | None,
        *,
        owned: bool,
        open_: Callable[[Compute], Awaitable[Sandbox]],
    ) -> ComputeSDKSandbox:
        runner = _LoopThread()

        async def build() -> tuple[Compute, Sandbox]:
            compute = Compute(api_key=api_key, base_url=base_url, org=org)
            try:
                return compute, await open_(compute)
            except BaseException:
                await compute.aclose()
                raise

        future = runner.submit(build())
        try:
            compute, sandbox = future.result()
        except BaseException:
            _settle_interrupted_open(runner, future, owned=owned)
            runner.close()
            raise
        return cls(_compute=compute, _sandbox=sandbox, _runner=runner, _owned=owned)

    @property
    def id(self) -> str:
        """The ComputeSDK sandbox id."""
        return self._sandbox.id

    @property
    def sandbox(self) -> Sandbox:
        """The underlying async ComputeSDK sandbox. Only use it from the backend's own loop."""
        return self._sandbox

    def __enter__(self) -> ComputeSDKSandbox:
        return self

    def __exit__(self, *exc: object) -> None:
        if self._owned:
            self.destroy()
        else:
            self.close()

    def destroy(self) -> None:
        """Destroy the sandbox and release the client."""
        if self._closed:
            return
        try:
            self._runner.run(self._sandbox.destroy())
        finally:
            self.close()

    def close(self) -> None:
        """Release the client and its thread, leaving the sandbox running."""
        if self._closed:
            return
        self._closed = True
        try:
            self._runner.run(self._compute.aclose())
        finally:
            self._runner.close()

    async def _after_uploads(self, coro: Coroutine[Any, Any, T]) -> T:
        return await _after(list(self._uploads), coro)

    async def _as_upload(self, coro: Coroutine[Any, Any, T]) -> T:
        task = asyncio.ensure_future(_after(list(self._uploads), coro))
        self._uploads.add(task)
        task.add_done_callback(self._uploads.discard)
        return await task

    # -- commands --

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        """Run ``command`` with ``bash -c`` semantics; stdout and stderr are combined."""
        return self._runner.run(self._after_uploads(self._execute(command, timeout)))

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:  # noqa: ASYNC109
        """Async ``execute`` that does not block the caller's event loop."""
        return await self._runner.arun(self._after_uploads(self._execute(command, timeout)))

    async def _execute(self, command: str, timeout: int | None) -> ExecuteResponse:
        limit = COMMAND_TIMEOUT_LIMIT_S if not timeout or timeout <= 0 else float(timeout)
        script = None
        if len(command.encode()) > COMMAND_LENGTH_LIMIT_BYTES:
            # Deep Agents inlines payloads up to its own budget; run oversize commands from a file.
            script = _scratch_path()
            await self._sandbox.filesystem.write_file(script, command)
            command = f". {shlex.quote(script)}"
        try:
            result = await self._sandbox.run_command(command, timeout=limit)
        except CommandTimeoutError:
            message = f"Command timed out after {limit:.0f}s"
            return ExecuteResponse(output=message, exit_code=_TIMEOUT_EXIT, truncated=False)
        finally:
            if script is not None:
                await self._remove_scratch(script)
        output = result.stdout
        if result.stderr:
            output = f"{output}\n{result.stderr}" if output else result.stderr
        return ExecuteResponse(output=output, exit_code=result.exit_code, truncated=False)

    # -- file writes --

    # BaseSandbox.write() is a mkdir preflight command plus an upload. The upload already creates
    # parent directories, so writing in one backend operation keeps a parallel `execute` from
    # running between the two halves and missing the file.
    def write(self, file_path: str, content: str) -> WriteResult:
        return _write_result(file_path, self.upload_files([(file_path, content.encode("utf-8"))]))

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        return _write_result(file_path, await self.aupload_files([(file_path, content.encode("utf-8"))]))

    # -- file transfer --

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Write each file (binary-safe), creating parent directories. Errors are per file."""
        return self._runner.run(self._as_upload(self._upload_files(files)))

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return await self._runner.arun(self._as_upload(self._upload_files(files)))

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Read each file (binary-safe). Errors are per file."""
        return self._runner.run(self._after_uploads(self._download_files(paths)))

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return await self._runner.arun(self._after_uploads(self._download_files(paths)))

    async def _upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return [FileUploadResponse(path=path, error=await self._upload_one(path, content)) for path, content in files]

    async def _download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        responses = []
        for path in paths:
            content, error = await self._download_one(path)
            responses.append(FileDownloadResponse(path=path, content=content, error=error))
        return responses

    async def _upload_one(self, path: str, content: bytes) -> Any:
        if not path.startswith("/"):
            return "invalid_path"
        scratch = _scratch_path()
        encoded = base64.b64encode(content).decode("ascii")
        dest = shlex.quote(path)
        suffix = f".computesdk-{uuid.uuid4().hex[:12]}.tmp"
        try:
            for index, start in enumerate(range(0, max(len(encoded), 1), _B64_CHUNK_CHARS)):
                await self._sandbox.filesystem.write_file(
                    f"{scratch}.part.{index:06d}", encoded[start : start + _B64_CHUNK_CHARS]
                )
            result = await self._sandbox.run_command(
                f'parent="$(dirname -- {dest})"; '
                f'mkdir -p -- "$parent" 2>/dev/null; [ -d "$parent" ] || exit {_NOT_DIR_EXIT}; '
                f"[ -d {dest} ] && exit {_IS_DIR_EXIT}; "
                # Decode beside the (symlink-resolved) destination and rename, so a failed write keeps
                # the original file and a symlink keeps pointing at the file it names.
                f't={dest}; if [ -L "$t" ]; then t="$(readlink -f -- "$t")" || exit {_NOT_DIR_EXIT}; fi; '
                f'tmp="$t"{suffix}; cat -- {shlex.quote(scratch)}.part.* | base64 -d > "$tmp" '
                f'|| {{ rm -f -- "$tmp"; exit {_DENIED_EXIT}; }}; '
                f'[ -e "$t" ] && chmod --reference="$t" "$tmp" 2>/dev/null; '
                f'mv -f -- "$tmp" "$t" || {{ rm -f -- "$tmp"; exit {_DENIED_EXIT}; }}',
                timeout=COMMAND_TIMEOUT_LIMIT_S,
            )
        finally:
            await self._remove_scratch(scratch)
        return {0: None, _IS_DIR_EXIT: "is_directory", _NOT_DIR_EXIT: "file_not_found"}.get(
            result.exit_code, "permission_denied"
        )

    async def _download_one(self, path: str) -> tuple[bytes | None, Any]:
        if not path.startswith("/"):
            return None, "invalid_path"
        scratch = _scratch_path()
        src, dst = shlex.quote(path), shlex.quote(scratch)
        try:
            result = await self._sandbox.run_command(
                f"[ -e {src} ] || exit {_MISSING_EXIT}; [ -d {src} ] && exit {_IS_DIR_EXIT}; "
                f"[ -r {src} ] || exit {_DENIED_EXIT}; "
                f"{{ base64 < {src} || echo $? > {dst}.err; }} | split -b {_B64_CHUNK_CHARS} -a 6 - {dst}.part. && "
                f"{{ [ ! -e {dst}.err ] || exit {_DENIED_EXIT}; }} && {{ ls -1 -- {dst}.part.* 2>/dev/null || true; }}",
                timeout=COMMAND_TIMEOUT_LIMIT_S,
            )
            errors = {_MISSING_EXIT: "file_not_found", _IS_DIR_EXIT: "is_directory", _DENIED_EXIT: "permission_denied"}
            if result.exit_code != 0:
                return None, errors.get(result.exit_code, "permission_denied")
            parts = [line for line in result.stdout.splitlines() if line]
            encoded = [await self._sandbox.filesystem.read_file(part) for part in parts]
            return base64.b64decode("".join(encoded)), None
        finally:
            await self._remove_scratch(scratch)

    async def _remove_scratch(self, scratch: str) -> None:
        quoted = shlex.quote(scratch)
        try:
            await self._sandbox.run_command(f"rm -f -- {quoted} {quoted}.err {quoted}.part.*", timeout=30)
        except Exception:
            pass


def _settle_interrupted_open(runner: _LoopThread, future: Future[tuple[Compute, Sandbox]], *, owned: bool) -> None:
    """After an interrupt, wait for the create to settle and destroy what it made.

    Also covers an interrupt that lands after the create finished but before `_open` returned.

    Stopping the loop instead would strand a sandbox the platform already allocated, with no
    backend left to destroy it. A second interrupt abandons the wait.
    """
    try:
        compute, sandbox = future.result()
    except BaseException:
        return

    async def discard() -> None:
        try:
            if owned:
                await sandbox.destroy()
        finally:
            await compute.aclose()

    try:
        runner.run(discard())
    except BaseException:
        pass


def _scratch_path() -> str:
    return f"/tmp/.computesdk-{uuid.uuid4().hex}.b64"


__all__ = ["ComputeSDKSandbox"]


def _write_result(file_path: str, responses: list[FileUploadResponse]) -> WriteResult:
    error = responses[0].error
    if error:
        return WriteResult(error=f"Failed to write file '{file_path}': {error}")
    return WriteResult(path=file_path)


async def _after(pending: list[asyncio.Future[Any]], coro: Coroutine[Any, Any, T]) -> T:
    if pending:
        await asyncio.wait(pending)
    return await coro
