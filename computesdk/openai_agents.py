"""ComputeSDK sandbox backend for the OpenAI Agents SDK.

Install with ``pip install "computesdk[openai-agents]"``, then::

    from agents.run import RunConfig
    from agents.sandbox import SandboxRunConfig
    from computesdk.openai_agents import ComputeSDKSandboxClient, ComputeSDKSandboxClientOptions

    run_config = RunConfig(
        sandbox=SandboxRunConfig(
            client=ComputeSDKSandboxClient(),
            options=ComputeSDKSandboxClientOptions(provider="e2b"),
        )
    )

The API key is read from ``COMPUTESDK_API_KEY`` (or passed to the client) and stays on
the live client; it is never written to options or serialized session state.
"""

from __future__ import annotations

import asyncio
import base64
import io
import posixpath
import shlex
import tarfile
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import urlsplit

try:
    from agents.sandbox.errors import (
        ConfigurationError,
        ErrorCode,
        ExecNonZeroError,
        ExecTimeoutError,
        ExecTransportError,
        ExposedPortUnavailableError,
        WorkspaceArchiveReadError,
        WorkspaceArchiveWriteError,
        WorkspaceReadNotFoundError,
        WorkspaceStartError,
        WorkspaceWriteTypeError,
    )
    from agents.sandbox.manifest import Manifest
    from agents.sandbox.session import SandboxSession, SandboxSessionState
    from agents.sandbox.session.base_sandbox_session import BaseSandboxSession
    from agents.sandbox.session.manager import Instrumentation
    from agents.sandbox.session.sandbox_client import BaseSandboxClient, BaseSandboxClientOptions
    from agents.sandbox.snapshot import SnapshotBase, SnapshotSpec, resolve_snapshot
    from agents.sandbox.types import ExecResult, ExposedPortEndpoint, User
    from agents.sandbox.util.tar_utils import UnsafeTarMemberError, validate_tarfile
    from agents.sandbox.workspace_paths import sandbox_path_str
except ImportError as exc:  # pragma: no cover - exercised only without the extra.
    raise ImportError(
        'computesdk.openai_agents needs the OpenAI Agents SDK: pip install "computesdk[openai-agents]"'
    ) from exc

from .compute import Compute
from .exceptions import ApiError, ClientError, CommandTimeoutError, SandboxNotFoundError
from .sandbox import COMMAND_TIMEOUT_LIMIT_S, Sandbox
from .types import SandboxSize

BACKEND_ID = "computesdk"
DEFAULT_WORKSPACE_ROOT = "/workspace"
_EXEC_GRACE_S = 30.0
# Base64 characters per file-API request; a multiple of 4 well under the platform's 32 MiB limit.
_B64_CHUNK_CHARS = 4 * 1024 * 1024
_MISSING_EXIT = 44
_IS_DIR_EXIT = 45


def _retryable(error: BaseException) -> bool:
    if isinstance(error, ApiError):
        return error.retryable or error.code == "sandbox_booting"
    return isinstance(error, ClientError) and error.code == "network_error"


class ComputeSDKSandboxClientOptions(BaseSandboxClientOptions):
    """Where and how to create the sandbox. Every field is optional.

    ``provider`` pins one provider (for example ``"e2b"``, ``"modal"``, ``"daytona"``);
    ``provider_order`` lists fallbacks; with neither, the platform routes the request.
    ``timeout_s`` is the sandbox lifetime. ``env`` applies to every command.
    """

    type: Literal["computesdk"] = "computesdk"
    provider: str | None = None
    provider_order: list[str] | None = None
    size: SandboxSize | None = None
    cpus: float | None = None
    memory_mb: int | None = None
    disk_mb: int | None = None
    image: str | None = None
    snapshot_id: str | None = None
    timeout_s: float | None = None
    label: str | None = None
    secrets: list[str] | None = None
    region_class: str | None = None
    env: dict[str, str] | None = None
    exposed_ports: tuple[int, ...] = ()

    def create_kwargs(self) -> dict[str, Any]:
        kwargs = {
            "provider": self.provider,
            "provider_order": self.provider_order,
            "size": self.size,
            "cpus": self.cpus,
            "memory_mb": self.memory_mb,
            "disk_mb": self.disk_mb,
            "image": self.image,
            "snapshot_id": self.snapshot_id,
            "timeout": self.timeout_s,
            "label": self.label,
            "secrets": self.secrets,
            "region_class": self.region_class,
        }
        return {key: value for key, value in kwargs.items() if value is not None}


class ComputeSDKSandboxSessionState(SandboxSessionState):
    """Serializable state: the platform sandbox id plus the options needed to replace it."""

    type: Literal["computesdk"] = "computesdk"
    sandbox_id: str = ""
    provider: str | None = None
    create_options: dict[str, Any] = {}
    env: dict[str, str] | None = None


def _ensure_dir_script(path: str) -> str:
    """Creates a writable directory, using sudo when the user can't write the parent (e.g. ``/workspace``)."""
    quoted = shlex.quote(path)
    return (
        f"{{ mkdir -p -- {quoted} 2>/dev/null && [ -w {quoted} ]; }} || "
        f'{{ sudo -n mkdir -p -- {quoted} && sudo -n chown "$(id -u):$(id -g)" {quoted}; }}'
    )


def _resolve_manifest(manifest: Manifest | None) -> Manifest:
    return manifest if manifest is not None else Manifest(root=DEFAULT_WORKSPACE_ROOT)


class ComputeSDKSandboxSession(BaseSandboxSession):
    """A ComputeSDK platform sandbox driven over ``/api/v1/sandboxes``."""

    state: ComputeSDKSandboxSessionState

    def __init__(
        self,
        *,
        state: ComputeSDKSandboxSessionState,
        compute: Compute,
        sandbox: Sandbox | None = None,
    ) -> None:
        self.state = state
        self._compute = compute
        self._sandbox = sandbox
        self._sandbox_lock = asyncio.Lock()
        self._destroyed = False

    @classmethod
    def from_state(
        cls,
        state: ComputeSDKSandboxSessionState,
        *,
        compute: Compute,
        sandbox: Sandbox | None = None,
    ) -> ComputeSDKSandboxSession:
        return cls(state=state, compute=compute, sandbox=sandbox)

    @property
    def sandbox(self) -> Sandbox | None:
        """The underlying ComputeSDK sandbox, once created."""
        return self._sandbox

    async def _ensure_sandbox(self) -> Sandbox:
        if self._sandbox is not None:
            return self._sandbox
        async with self._sandbox_lock:
            if self._sandbox is None:
                if self._destroyed:
                    raise ClientError("sandbox_destroyed", "This session's sandbox was already destroyed")
                sandbox = await self._compute.sandbox.create(env=self.state.env, **self.state.create_options)
                self._sandbox = sandbox
                self.state.sandbox_id = sandbox.id
                self.state.provider = sandbox.provider
        return self._sandbox

    def supports_pty(self) -> bool:
        return False

    def _reject_user_arg(self, *, op: Literal["exec", "read", "write"], user: str | User) -> None:
        user_name = user.name if isinstance(user, User) else user
        raise ConfigurationError(
            message=(
                f"ComputeSDKSandboxSession does not support sandbox-local users; `{op}` must be called without `user`"
            ),
            error_code=ErrorCode.SANDBOX_CONFIG_INVALID,
            op=op,
            context={"backend": BACKEND_ID, "user": user_name},
        )

    def _prepare_exec_command(
        self,
        *command: str | Path,
        shell: bool | list[str],
        user: str | User | None,
    ) -> list[str]:
        if user is not None:
            self._reject_user_arg(op="exec", user=user)
        return super()._prepare_exec_command(*command, shell=shell, user=user)

    async def _validate_path_access(self, path: Path | str, *, for_write: bool = False) -> Path:
        return await self._validate_remote_path_access(path, for_write=for_write)

    async def _prepare_backend_workspace(self) -> None:
        root = PurePosixPath(posixpath.normpath(self.state.manifest.root)).as_posix()
        script = _ensure_dir_script(root)
        try:
            sandbox = await self._ensure_sandbox()
            result = await sandbox.run_command(script, timeout=60)
        except Exception as exc:
            raise WorkspaceStartError(path=Path(root), cause=exc, retryable=_retryable(exc)) from exc
        if result.exit_code != 0:
            raise WorkspaceStartError(
                path=Path(root),
                context={"exit_code": result.exit_code, "stdout": result.stdout, "stderr": result.stderr},
            )

    async def _exec_internal(self, *command: str | Path, timeout: float | None = None) -> ExecResult:
        parts = [str(part) for part in command]
        if not parts:
            return ExecResult(stdout=b"", stderr=b"", exit_code=0)
        command_line = shlex.join(parts)
        platform_timeout = min(timeout, COMMAND_TIMEOUT_LIMIT_S) if timeout else None
        try:
            sandbox = await self._ensure_sandbox()
            result = await asyncio.wait_for(
                sandbox.run_command(command_line, cwd=self.state.manifest.root, timeout=platform_timeout),
                timeout=(timeout + _EXEC_GRACE_S) if timeout else None,
            )
        except asyncio.TimeoutError as exc:
            raise ExecTimeoutError(command=parts, timeout_s=timeout, cause=exc) from exc
        except Exception as exc:
            if isinstance(exc, CommandTimeoutError):
                raise ExecTimeoutError(command=parts, timeout_s=timeout, cause=exc) from exc
            raise ExecTransportError(
                command=parts,
                context={"backend": BACKEND_ID, "sandbox_id": self.state.sandbox_id},
                cause=exc,
                retryable=_retryable(exc),
            ) from exc
        if timeout and result.exit_code == 124 and result.duration_ms >= timeout * 1000 * 0.95:
            raise ExecTimeoutError(command=parts, timeout_s=timeout)
        return ExecResult(
            stdout=result.stdout.encode("utf-8"),
            stderr=result.stderr.encode("utf-8"),
            exit_code=result.exit_code,
        )

    async def _shell(self, script: str, *, timeout: float = 120) -> Any:
        # Runs from / because the workspace root may not exist yet (for example before hydrate).
        sandbox = await self._ensure_sandbox()
        return await sandbox.run_command(script, cwd="/", timeout=timeout)

    def _scratch_path(self, suffix: str) -> str:
        return f"/tmp/openai-agents-{self.state.session_id.hex}-{uuid.uuid4().hex[:8]}{suffix}"

    async def _read_bytes(self, remote: str) -> bytes:
        """Binary-safe read: base64 the file in the sandbox, then fetch the text in chunks."""
        sandbox = await self._ensure_sandbox()
        scratch = self._scratch_path(".b64")
        src, dst = shlex.quote(remote), shlex.quote(scratch)
        result = await self._shell(
            f"[ -e {src} ] || exit {_MISSING_EXIT}; [ -d {src} ] && exit {_IS_DIR_EXIT}; "
            # One staged copy: base64 streams into split; a failed read is recorded in .err.
            f"{{ base64 < {src} || echo $? > {dst}.err; }} | split -b {_B64_CHUNK_CHARS} -a 6 - {dst}.part. && "
            f"[ ! -e {dst}.err ] && {{ ls -1 -- {dst}.part.* 2>/dev/null || true; }}",
            timeout=COMMAND_TIMEOUT_LIMIT_S,
        )
        try:
            if result.exit_code in (_MISSING_EXIT, _IS_DIR_EXIT):
                raise FileNotFoundError(remote)
            if result.exit_code != 0:
                raise ClientError("read_failed", f"base64 exited {result.exit_code}: {result.stderr.strip()}")
            parts = [line for line in result.stdout.splitlines() if line]
            encoded = [await sandbox.filesystem.read_file(part) for part in parts]
            # The encoded text keeps base64's line breaks, which b64decode skips.
            return base64.b64decode("".join(encoded))
        finally:
            await self._remove_quietly(scratch)

    async def _write_bytes(self, remote: str, payload: bytes) -> None:
        """Binary-safe write: upload base64 text in chunks, decode it into place in the sandbox."""
        sandbox = await self._ensure_sandbox()
        scratch = self._scratch_path(".b64")
        encoded = base64.b64encode(payload).decode("ascii")
        dest = shlex.quote(remote)
        try:
            for index, start in enumerate(range(0, max(len(encoded), 1), _B64_CHUNK_CHARS)):
                await sandbox.filesystem.write_file(
                    f"{scratch}.part.{index:06d}", encoded[start : start + _B64_CHUNK_CHARS]
                )
            result = await self._shell(
                f'mkdir -p -- "$(dirname -- {dest})" && cat -- {shlex.quote(scratch)}.part.* | base64 -d > {dest}',
                timeout=COMMAND_TIMEOUT_LIMIT_S,
            )
            if result.exit_code != 0:
                raise ClientError("write_failed", f"base64 -d exited {result.exit_code}: {result.stderr.strip()}")
        finally:
            await self._remove_quietly(scratch)

    async def _remove_quietly(self, remote: str) -> None:
        try:
            quoted = shlex.quote(remote)
            await self._shell(f"rm -f -- {quoted} {quoted}.err {quoted}.part.*", timeout=30)
        except Exception:
            pass

    async def read(self, path: Path, *, user: str | User | None = None) -> io.IOBase:
        if user is not None:
            self._reject_user_arg(op="read", user=user)
        normalized = await self._validate_path_access(path)
        try:
            return io.BytesIO(await self._read_bytes(sandbox_path_str(normalized)))
        except FileNotFoundError:
            raise WorkspaceReadNotFoundError(path=normalized) from None
        except Exception as exc:
            raise WorkspaceArchiveReadError(path=normalized, cause=exc, retryable=_retryable(exc)) from exc

    async def write(self, path: Path, data: io.IOBase, *, user: str | User | None = None) -> None:
        if user is not None:
            self._reject_user_arg(op="write", user=user)
        normalized = await self._validate_path_access(path, for_write=True)
        payload = data.read()
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        if not isinstance(payload, bytes | bytearray):
            raise WorkspaceWriteTypeError(path=normalized, actual_type=type(payload).__name__)
        try:
            await self._write_bytes(sandbox_path_str(normalized), bytes(payload))
        except Exception as exc:
            raise WorkspaceArchiveWriteError(path=normalized, cause=exc, retryable=_retryable(exc)) from exc

    async def running(self) -> bool:
        if self._sandbox is None or self._destroyed:
            return False
        try:
            return (await self._sandbox.refresh()).status == "running"
        except Exception:
            return False

    async def _resolve_exposed_port(self, port: int) -> ExposedPortEndpoint:
        try:
            sandbox = await self._ensure_sandbox()
            url = await sandbox.get_url(port)
        except Exception as exc:
            raise ExposedPortUnavailableError(
                port=port,
                exposed_ports=self.state.exposed_ports,
                reason="backend_unavailable",
                context={"backend": BACKEND_ID, "sandbox_id": self.state.sandbox_id},
                cause=exc,
                retryable=_retryable(exc),
            ) from exc
        parsed = urlsplit(url)
        if not parsed.hostname:
            raise ExposedPortUnavailableError(
                port=port,
                exposed_ports=self.state.exposed_ports,
                reason="backend_unavailable",
                context={"backend": BACKEND_ID, "url": url},
            )
        tls = parsed.scheme == "https"
        return ExposedPortEndpoint(host=parsed.hostname, port=parsed.port or (443 if tls else 80), tls=tls)

    async def persist_workspace(self) -> io.IOBase:
        root = self._workspace_root_path()
        archive = self._scratch_path(".tar")
        excludes = " ".join(
            shlex.quote(f"--exclude=./{rel.as_posix()}")
            for rel in sorted(self._persist_workspace_skip_relpaths(), key=lambda item: item.as_posix())
        )
        try:
            result = await self._shell(
                f"tar cf {shlex.quote(archive)} --no-wildcards {excludes} -C {shlex.quote(root.as_posix())} .",
                timeout=COMMAND_TIMEOUT_LIMIT_S,
            )
            if result.exit_code != 0:
                raise WorkspaceArchiveReadError(
                    path=root,
                    cause=ExecNonZeroError(
                        ExecResult(
                            stdout=result.stdout.encode(), stderr=result.stderr.encode(), exit_code=result.exit_code
                        ),
                        command=("tar", "cf", archive),
                        context={"backend": BACKEND_ID, "sandbox_id": self.state.sandbox_id},
                    ),
                )
            return io.BytesIO(await self._read_bytes(archive))
        except WorkspaceArchiveReadError:
            raise
        except Exception as exc:
            raise WorkspaceArchiveReadError(path=root, cause=exc, retryable=_retryable(exc)) from exc
        finally:
            await self._remove_quietly(archive)

    async def hydrate_workspace(self, data: io.IOBase) -> None:
        root = self._workspace_root_path()
        raw = data.read()
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        try:
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tar:
                validate_tarfile(tar, allow_external_symlink_targets=False)
        except (UnsafeTarMemberError, tarfile.TarError, OSError) as exc:
            raise WorkspaceArchiveWriteError(path=root, cause=exc) from exc
        archive = self._scratch_path(".tar")
        try:
            await self._write_bytes(archive, raw)
            quoted_root = shlex.quote(root.as_posix())
            result = await self._shell(
                f"{{ {_ensure_dir_script(root.as_posix())}; }} && tar xf {shlex.quote(archive)} -C {quoted_root}",
                timeout=COMMAND_TIMEOUT_LIMIT_S,
            )
            if result.exit_code != 0:
                raise ClientError("hydrate_failed", f"tar xf exited {result.exit_code}: {result.stderr.strip()}")
        except Exception as exc:
            raise WorkspaceArchiveWriteError(path=root, cause=exc, retryable=_retryable(exc)) from exc
        finally:
            await self._remove_quietly(archive)

    async def _shutdown_backend(self) -> None:
        """Destroy the platform sandbox. Safe to call repeatedly and after a failed start."""
        sandbox = self._sandbox
        self._destroyed = True
        if sandbox is None:
            return
        await sandbox.destroy()


class ComputeSDKSandboxClient(BaseSandboxClient[ComputeSDKSandboxClientOptions]):
    """Creates OpenAI Agents sandbox sessions on any ComputeSDK provider.

    Pass ``compute=`` to share an existing ``Compute``; otherwise ``api_key``,
    ``base_url`` and ``org`` configure a new one (defaults come from the environment).
    """

    backend_id = BACKEND_ID
    _instrumentation: Instrumentation

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        org: str | None = None,
        compute: Compute | None = None,
        instrumentation: Instrumentation | None = None,
        dependencies: Any = None,
    ) -> None:
        super().__init__()
        self._compute = compute or Compute(api_key=api_key, base_url=base_url, org=org)
        self._instrumentation = instrumentation or Instrumentation()
        self._dependencies = dependencies

    async def create(
        self,
        *,
        snapshot: SnapshotSpec | SnapshotBase | None = None,
        manifest: Manifest | None = None,
        options: ComputeSDKSandboxClientOptions | None = None,
    ) -> SandboxSession:
        options = options or ComputeSDKSandboxClientOptions()
        resolved_manifest = self._validate_manifest_for_create(_resolve_manifest(manifest))
        session_id = uuid.uuid4()
        state = ComputeSDKSandboxSessionState(
            session_id=session_id,
            manifest=resolved_manifest,
            snapshot=resolve_snapshot(snapshot, str(session_id)),
            create_options=options.create_kwargs(),
            env=dict(options.env) if options.env else None,
            exposed_ports=options.exposed_ports,
        )
        inner = ComputeSDKSandboxSession.from_state(state, compute=self._compute)
        await inner._ensure_sandbox()
        return self._wrap_session(inner, instrumentation=self._instrumentation)

    async def delete(self, session: SandboxSession) -> SandboxSession:
        inner = session._inner
        if not isinstance(inner, ComputeSDKSandboxSession):
            raise TypeError("ComputeSDKSandboxClient.delete expects a ComputeSDKSandboxSession")
        await inner.shutdown()
        return session

    async def resume(self, state: SandboxSessionState) -> SandboxSession:
        if not isinstance(state, ComputeSDKSandboxSessionState):
            raise TypeError("ComputeSDKSandboxClient.resume expects a ComputeSDKSandboxSessionState")
        state.assert_path_grants_rebound()
        sandbox: Sandbox | None = None
        if state.sandbox_id:
            try:
                candidate = await self._compute.sandbox.get(state.sandbox_id, env=state.env)
                if candidate.info.status == "running":
                    sandbox = candidate
            except SandboxNotFoundError:
                pass
        inner = ComputeSDKSandboxSession.from_state(state, compute=self._compute, sandbox=sandbox)
        if sandbox is None:
            # Replace lazily: Temporal resumes an already-shut-down session just to delete it.
            state.sandbox_id = ""
            state.workspace_root_ready = False
        inner._set_start_state_preserved(sandbox is not None)
        return self._wrap_session(inner, instrumentation=self._instrumentation)

    def deserialize_session_state(self, payload: dict[str, object]) -> SandboxSessionState:
        return self._deserialize_session_state_payload(payload, ComputeSDKSandboxSessionState)


__all__ = [
    "BACKEND_ID",
    "ComputeSDKSandboxClient",
    "ComputeSDKSandboxClientOptions",
    "ComputeSDKSandboxSession",
    "ComputeSDKSandboxSessionState",
]
