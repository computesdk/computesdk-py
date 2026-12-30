"""Harbor environment backed by ComputeSDK.

Runs each Harbor trial (Terminal-Bench and other Harbor datasets) in a ComputeSDK sandbox booted
from the task's prebuilt image. Install with ``pip install "computesdk[harbor]"`` (Python 3.12+)::

    harbor run -d terminal-bench/terminal-bench@v4.1.0 -a codex -m openai/gpt-6-luna \\
        -e computesdk.harbor:ComputeSDKEnvironment

Docker Compose tasks run inside a Docker-in-Docker sandbox.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shlex
import stat
import tempfile
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, Literal

try:
    from harbor.constants import MAIN_SERVICE_NAME
    from harbor.environments.base import BaseEnvironment, ExecResult
    from harbor.environments.capabilities import EnvironmentCapabilities, EnvironmentResourceCapabilities
    from harbor.environments.compose_service_ops import ComposeServiceOpsMixin
    from harbor.environments.definition import (
        COMPOSE_FILE_NAME,
        DOCKERFILE_NAME,
        effective_exec_cwd,
        parse_dockerfile_workdir,
        require_agent_environment_definition,
    )
    from harbor.environments.dind_compose import DinDComposeOps
    from harbor.environments.docker import (
        COMPOSE_PREBUILT_PATH,
        ENV_COMPOSE_NAME,
        self_bind_mount,
        write_mounts_compose_file,
    )
    from harbor.environments.docker.compose_env import (
        ComposeInfraEnvVars,
        legacy_log_mount_env_vars,
        merge_compose_env,
    )
    from harbor.environments.options import EnvironmentOptions
    from harbor.environments.tar_transfer import (
        extract_dir_from_bytes,
        pack_dir_to_bytes,
        remote_pack_command,
        remote_unpack_command,
        tar_pack_succeeded,
    )
except ImportError as exc:  # pragma: no cover
    raise ImportError('computesdk.harbor requires Harbor on Python 3.12+: pip install "computesdk[harbor]"') from exc

from pydantic import Field, field_validator

from .compute import Compute
from .exceptions import ApiError, ClientError, CommandTimeoutError, SandboxNotFoundError
from .harbor_watch import EventLog
from .sandbox import COMMAND_LENGTH_LIMIT_BYTES, COMMAND_TIMEOUT_LIMIT_S, Sandbox

_B64_CHUNK_CHARS = 4 * 1024 * 1024
_TRANSFER_TIMEOUT_S = 600
# Leaves room for the user switch and the background wrapper around a command.
_INLINE_COMMAND_LIMIT_BYTES = COMMAND_LENGTH_LIMIT_BYTES - 8192
_PENDING_CREATE_WAIT_S = 400
_DESTROY_WAIT_S = 120
_FINAL_WATCH_S = 60
# Providers that can extend a running sandbox's lifetime. On others a process in the sandbox ends it.
_EXTENDABLE_PROVIDERS = frozenset({"daytona"})
# Providers that run every command as the image's USER and offer no way to become root.
_IMAGE_USER_PROVIDERS = frozenset({"daytona"})
_LEASE_FILE = "/run/computesdk-lease"
_LEASE_CHECKS = 30
_LEASE_RETRY_S = 30
_LEASE_RENEW_TIMEOUT_S = 60
# Errors that no later renewal can clear.
_LEASE_FINAL_CODES = ("not_found", "extend_unsupported", "extend_exceeds_provider_limit")
_POLL_S = 45
_POLL_OUTAGE_S = 600
_POLL_RETRY_CODES = ("network_error", CommandTimeoutError.code)
_TIMEOUT_EXIT_CODE = 124
_ROOT_USERS = ("root", "0", "root:root", "0:0")
_WATCH_CHUNK_BYTES = 512 * 1024
# Every process a command starts inherits this variable, so a stopped command is found by it.
_EXEC_ID_VAR = "HARBOR_EXEC_ID"
# A task without network access runs in this network namespace, which has only a loopback device. The
# sandbox itself stays online, because the provider's own agent needs that.
_OFFLINE_NETWORK = "/run/computesdk-offline"
_LOOPBACK_UP = "import fcntl, socket, struct; fcntl.ioctl(socket.socket(), 0x8914, struct.pack('16sH14x', b'lo', 1))"
_OFFLINE_SETUP = (
    f"mkdir -p /run && touch {_OFFLINE_NETWORK} && unshare --net={_OFFLINE_NETWORK} true && "
    f"nsenter --net={_OFFLINE_NETWORK} sh -c "
    + shlex.quote(f"ip link set lo up 2>/dev/null || python3 -c {shlex.quote(_LOOPBACK_UP)}")
)
# Load, CPU time, memory, disk and running programs, from files every Linux image has.
_SAMPLE_COMMAND = (
    "echo load $(cat /proc/loadavg); "
    "echo cpu $(head -n 1 /sys/fs/cgroup/cpu.stat 2>/dev/null || head -n 1 /proc/stat); "
    "echo memory_bytes $(cat /sys/fs/cgroup/memory.current 2>/dev/null); "
    "echo meminfo $(head -n 3 /proc/meminfo); "
    "echo disk $(df -k / | tail -n 1); "
    "echo processes $(for p in /proc/[0-9]*/exe; do readlink $p; done 2>/dev/null "
    "| sort | uniq -c | sort -rn | head -n 30)"
)


class ComputeSDKOptions(EnvironmentOptions):
    """Options accepted through ``--ek`` / ``environment.kwargs``."""

    provider_order: list[str] = Field(
        default=["daytona", "modal"], min_length=1, description="Providers to try, in order (comma-separated)."
    )
    compose_provider_order: list[str] = Field(
        default=["daytona"],
        min_length=1,
        description="Providers for Docker Compose tasks; they must be able to run a Docker daemon.",
    )
    credential_source: Literal["auto", "byok", "house"] = Field(
        default="byok", description="Whose provider account to use. Custom images need byok."
    )
    sandbox_timeout_sec: int = Field(
        default=36_000, gt=0, description="Longest a sandbox may live. The platform destroys it after this."
    )
    lease_sec: int = Field(
        default=900,
        ge=0,
        description="A sandbox ends this long after its controller last answered, so one whose controller "
        "died does not run on; 0 turns this off.",
    )
    dind_image: str = Field(default="docker:28.3.3-dind", description="Image that hosts Docker Compose tasks.")
    watch_interval_sec: float = Field(
        default=15, ge=0, description="Seconds between resource samples and live file copies; 0 turns both off."
    )
    watch_files: list[str] = Field(
        default=[
            "/logs/agent/*",
            "/logs/verifier/*",
            "/installed-agent/codex-home/sessions/*/*/*/*.jsonl",
            "/installed-agent/codex-acp-home/sessions/*/*/*/*.jsonl",
        ],
        description="Shell patterns of files to copy into the trial's trace while they grow (comma-separated).",
    )
    label_prefix: str = Field(default="harbor", description="Sandboxes are labelled <label_prefix>:<session id>.")

    @field_validator("provider_order", "compose_provider_order", "watch_files", mode="before")
    @classmethod
    def _split_commas(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [name.strip() for name in value.split(",") if name.strip()]
        return value


class ComputeSDKEnvironment(ComposeServiceOpsMixin, BaseEnvironment):
    """Harbor environment that runs each trial in a ComputeSDK sandbox."""

    options_model = ComputeSDKOptions
    options: ComputeSDKOptions

    @classmethod
    def preflight(cls, kwargs: dict[str, Any] | None = None) -> None:
        super().preflight(kwargs)
        if not (os.environ.get("COMPUTESDK_API_KEY") or os.environ.get("COMPUTE_API_KEY")):
            raise SystemExit("ComputeSDK requires an API key. Set COMPUTESDK_API_KEY and try again.")

    @classmethod
    def resource_capabilities(cls) -> EnvironmentResourceCapabilities:
        return EnvironmentResourceCapabilities(cpu_limit=True, memory_limit=True, fractional_cpus=True)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._compute: Compute | None = None
        self._unsettled: list[tuple[str, str]] = []
        self._sandbox: Sandbox | None = None
        self._creating: asyncio.Task[Sandbox] | None = None
        self._stopping = False
        self._compose = _Compose(self) if self._uses_compose else None
        self._log = EventLog(self.trial_paths.trial_dir, self.session_id)
        self._log.hide_secrets(self._startup_env())
        self._watching: asyncio.Task[None] | None = None
        self._leasing: asyncio.Task[None] | None = None
        self._lease_ended = asyncio.Event()
        self._create_started = 0.0
        self._watched: dict[str, tuple[int, bytes]] = {}
        self._image_workdir = parse_dockerfile_workdir(self.environment_dir / DOCKERFILE_NAME)
        self._image_user: str | None = None
        self._image_home: str | None = None
        if self._compose is None:  # Docker applies the image's USER itself in a compose service.
            self._image_user, self._image_home = _parse_dockerfile_user(self.environment_dir / DOCKERFILE_NAME)

    @staticmethod
    def type() -> str:
        return "computesdk"

    @property
    def capabilities(self) -> EnvironmentCapabilities:
        return EnvironmentCapabilities(docker_compose=True, disable_internet=not self._uses_compose)

    @property
    def _uses_compose(self) -> bool:
        return (self.environment_dir / COMPOSE_FILE_NAME).is_file() or bool(self.extra_docker_compose_paths)

    def _validate_definition(self) -> None:
        require_agent_environment_definition(
            self.environment_dir,
            docker_image=self.task_env_config.docker_image,
            extra_docker_compose_paths=self.extra_docker_compose_paths,
        )
        # A compose file can name the main service's image itself.
        if not self.task_env_config.docker_image and not self._uses_compose:
            raise ValueError(
                "ComputeSDK runs prebuilt images only. Set [environment].docker_image in task.toml "
                "to an image the provider can pull."
            )

    def _compose_service_transport(self, service: str | None) -> _Compose:
        if self._compose is None:
            raise self._compose_unsupported(service)
        return self._compose

    def _require_sandbox(self) -> Sandbox:
        if self._sandbox is None:
            raise RuntimeError("ComputeSDK sandbox is not running. Call start() first.")
        return self._sandbox

    # -- lifecycle --

    async def start(self, force_build: bool) -> None:
        if force_build:
            self.logger.warning("ComputeSDK runs prebuilt images; ignoring force_build.")
        # Harbor cancels start() when it takes too long. The create keeps going so stop() can
        # destroy the sandbox instead of leaking it.
        self._stopping = False
        self._creating = asyncio.create_task(self._create_sandbox())
        try:
            self._sandbox = await asyncio.shield(self._creating)
        except asyncio.CancelledError:
            self._stopping = True
            raise
        self._creating = None
        self.logger.debug(f"ComputeSDK sandbox {self._sandbox.id} is running on {self._sandbox.provider}")
        try:
            if self.options.lease_sec:
                await self._start_lease(self._sandbox)
            if self.options.watch_interval_sec:
                self._watching = asyncio.create_task(self._watch())
            if self._compose is not None:
                await self._compose.start()
                # Harbor skips this unless extra compose files alone made this a compose task.
                await self._upload_environment_dir_after_start()
                return
            if self._network_disabled:
                self._check(await self._sandbox_exec(_OFFLINE_SETUP, shell="sh", timeout_sec=30), "cut the network")
            if workdir := self.task_env_config.workdir:
                self._check(await self.exec(f"mkdir -p {shlex.quote(workdir)}", cwd="/", user="root"), "create workdir")
            if created := await self.ensure_dirs(self._mount_targets(writable_only=True)):
                self._check(created, "create mount directories")
            await self._upload_environment_dir_after_start()
        except BaseException:
            await self.stop(delete=True)
            raise

    async def _create_sandbox(self) -> Sandbox:
        self._compute = Compute()
        options = self.options
        providers = options.compose_provider_order if self._compose is not None else options.provider_order
        if self._compose is None and self._image_user is not None:
            # Harbor sets up the sandbox as root, whatever user the image declares.
            allowed = [provider for provider in providers if provider not in _IMAGE_USER_PROVIDERS]
            if not allowed:
                raise RuntimeError(f"The image runs as {self._image_user}, and {providers} cannot run commands as root")
            providers = allowed
        last_error: Exception | None = None
        lifetime = options.sandbox_timeout_sec
        for provider in providers:
            if self._stopping:
                raise RuntimeError("The environment was stopped before a sandbox was created")
            request: dict[str, Any] = {
                "provider": provider,
                "image": options.dind_image if self._compose is not None else self.task_env_config.docker_image,
                "cpus": self._effective_cpus,
                "memory_mb": self._effective_memory_mb,
                "disk_mb": self._effective_storage_mb,
                # A create can take minutes, and the sandbox's clock may start before it answers.
                "timeout": min(options.lease_sec + _PENDING_CREATE_WAIT_S if options.lease_sec else lifetime, lifetime)
                if provider in _EXTENDABLE_PROVIDERS
                else lifetime,
                "label": f"{options.label_prefix}:{self.session_id}",
            }
            self._create_started = asyncio.get_running_loop().time()
            try:
                with self._log.span("create", **request):
                    sandbox = await self._compute.sandbox.create(credential_source=options.credential_source, **request)
                rate = ((sandbox.info.raw.get("placement") or {}).get("rateUsd") or {}).get("perSecond")
                self._log.event(
                    "sandbox_created", sandbox_id=sandbox.id, provider=sandbox.provider, usd_per_second=rate
                )
                return sandbox
            except (ApiError, ClientError) as error:
                unknown = isinstance(error, ClientError) and error.code != "create_failed"
                if isinstance(error, ClientError) and error.sandbox_id is not None:
                    self._log.event("create_unresolved", sandbox_id=error.sandbox_id, provider=provider)
                    await self._destroy(self._compute, error.sandbox_id)
                elif unknown or (isinstance(error, ApiError) and "attempts" in (error.details or {})):
                    await self._settle_failed_create(self._compute, provider, request["label"])
                if unknown:
                    # The create may still finish. Try elsewhere only if its lease then ends that sandbox.
                    if provider not in _EXTENDABLE_PROVIDERS or not options.lease_sec:
                        raise
                    self._unsettled.append((provider, request["label"]))
                self.logger.warning(f"ComputeSDK could not create a sandbox on {provider}: {error}")
                last_error = error
        raise RuntimeError(f"No provider in {providers} could create the sandbox: {last_error}") from last_error

    async def _settle_failed_create(self, compute: Compute, provider: str, label: str) -> None:
        """Destroy what a failed create left behind, which its error does not always name."""
        try:
            listed = await compute.sandbox.list(status="active")
        except Exception as error:
            self.logger.warning(f"Could not check for a sandbox left by a failed create on {provider}: {error}")
            return
        for info in listed:
            if info.label != label or info.provider != provider:
                continue
            self._log.event("create_unresolved", sandbox_id=info.id, provider=provider)
            if info.status == "creating" and info.raw.get("placementAttempts"):
                # The platform has no provider ID to destroy; a delete would only hide the record.
                self.logger.warning(
                    f"The create of ComputeSDK sandbox {info.id} failed on {provider}. If the provider did start "
                    "it, it runs until its lifetime ends; check the provider's dashboard."
                )
            else:
                await self._destroy(compute, info.id)

    async def stop(self, delete: bool) -> None:
        # A cancelled stop still destroys the sandbox before it reports the cancellation.
        self._stopping = True
        stopping = asyncio.create_task(self._stop(delete))
        cancelled: asyncio.CancelledError | None = None
        while not stopping.done():
            try:
                await asyncio.shield(stopping)
            except asyncio.CancelledError as error:
                cancelled = error
            except Exception:
                break
        if cancelled is not None:
            raise cancelled
        stopping.result()

    async def _stop(self, delete: bool) -> None:
        try:
            await self._finish_background_work()
        finally:
            if self._leasing is not None:
                self._lease_ended.set()
                if not delete:
                    # A renewal cut short could still reach the sandbox after its lease was ended.
                    await asyncio.wait([self._leasing], timeout=2 * _LEASE_RENEW_TIMEOUT_S)
                self._leasing.cancel()
                await asyncio.gather(self._leasing, return_exceptions=True)
                self._leasing = None
            sandbox, self._sandbox = self._sandbox, None
            compute, self._compute = self._compute, None
            try:
                if compute is not None:
                    for provider, label in self._unsettled:
                        await self._settle_failed_create(compute, provider, label)
                if sandbox is not None and compute is not None and delete:
                    await self._destroy(compute, sandbox.id)
                elif sandbox is not None:
                    self.logger.info(f"Leaving ComputeSDK sandbox {sandbox.id} running")
                    if self.options.lease_sec:
                        await self._end_lease(sandbox)
            finally:
                if compute is not None:
                    await compute.aclose()

    async def _finish_background_work(self) -> None:
        if self._creating is not None:
            creating, self._creating = self._creating, None
            try:
                self._sandbox = await asyncio.wait_for(creating, timeout=_PENDING_CREATE_WAIT_S)
            except Exception as error:
                self.logger.debug(f"ComputeSDK create did not finish: {error}")
        if self._watching is not None:
            self._watching.cancel()
            await asyncio.gather(self._watching, return_exceptions=True)
            self._watching = None
            try:
                await asyncio.wait_for(self._watch_once(), timeout=_FINAL_WATCH_S)
            except asyncio.TimeoutError:
                self._log.event("watch_error", error=f"The last trace copy took over {_FINAL_WATCH_S}s")

    async def _destroy(self, compute: Compute, sandbox_id: str) -> None:
        """Destroy a sandbox and wait for the platform to report it gone, which can take minutes."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _DESTROY_WAIT_S
        status, cost, failure, delay = None, None, None, 1.0
        while True:
            try:
                failure = None
                await compute.sandbox.destroy(sandbox_id)
                info = (await compute.sandbox.get(sandbox_id)).info
                status, cost = info.status, info.cost_usd
            except SandboxNotFoundError:
                status = "destroyed"
            except Exception as error:
                failure = error
            if status == "destroyed" or loop.time() + delay > deadline:
                break
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10)
        confirmed = status == "destroyed"
        self._log.event("sandbox_destroyed", sandbox_id=sandbox_id, confirmed=confirmed, status=status, cost_usd=cost)
        if not confirmed:
            self.logger.error(
                f"Could not confirm that ComputeSDK sandbox {sandbox_id} is destroyed: {failure or status}"
            )

    # -- lease --

    async def _start_lease(self, sandbox: Sandbox) -> None:
        """Keep the sandbox alive only while this process renews it.

        Nothing on a dead machine can clean up, so the sandbox must end without being told to.
        """
        extendable = sandbox.provider in _EXTENDABLE_PROVIDERS
        if extendable and not (sandbox.info.raw.get("capabilities") or {}).get("extend"):
            raise RuntimeError(f"{sandbox.provider} cannot extend this sandbox; set lease_sec=0 to run without a lease")
        self._lease_ended.clear()
        if not extendable:
            await self._renew_lease(sandbox, 0)
        self._log.event("lease_started", sandbox_id=sandbox.id, seconds=self.options.lease_sec)
        self._leasing = asyncio.create_task(self._keep_lease(sandbox))

    async def _keep_lease(self, sandbox: Sandbox) -> None:
        loop = asyncio.get_running_loop()
        interval = self.options.lease_sec / 3
        delay, renewal = interval, 0
        while True:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._lease_ended.wait(), timeout=delay)
                return
            renewal += 1
            started = loop.time()
            try:
                await asyncio.wait_for(self._renew_lease(sandbox, renewal), timeout=_LEASE_RENEW_TIMEOUT_S)
                delay = max(0.0, interval - (loop.time() - started))
            except Exception as error:
                delay = min(interval, _LEASE_RETRY_S)
                self._log.event("lease_error", sandbox_id=sandbox.id, error=f"{type(error).__name__}: {error}")
                self.logger.warning(f"Could not renew the lease of ComputeSDK sandbox {sandbox.id}: {error}")
                if isinstance(error, ApiError) and error.code in _LEASE_FINAL_CODES:
                    return

    async def _renew_lease(self, sandbox: Sandbox, renewal: int) -> None:
        if sandbox.provider in _EXTENDABLE_PROVIDERS:
            age = asyncio.get_running_loop().time() - self._create_started
            await sandbox.extend(min(age + self.options.lease_sec, self.options.sandbox_timeout_sec))
            return
        result = await sandbox.run_command(_renew_watchdog_command(renewal, self.options.lease_sec), timeout=30)
        if result.exit_code != 0:
            raise RuntimeError(f"The lease process is not running in the sandbox: {result.stderr}")

    async def _end_lease(self, sandbox: Sandbox) -> None:
        """Let a sandbox that is left running on purpose live its full lifetime."""
        if sandbox.provider in _EXTENDABLE_PROVIDERS:
            await sandbox.extend(self.options.sandbox_timeout_sec)
            return
        result = await sandbox.run_command(f"echo off >{_LEASE_FILE}", timeout=30)
        if result.exit_code != 0:
            raise RuntimeError(f"Could not end the lease of ComputeSDK sandbox {sandbox.id}: {result.stderr}")

    # -- live trace --

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(self.options.watch_interval_sec)
            await self._watch_once()

    async def _watch_once(self) -> None:
        """Record a resource sample and copy what the watched files gained since the last call."""
        try:
            sample = await self._sandbox_exec(_SAMPLE_COMMAND, shell="sh", cwd="/", timeout_sec=20)
            self._log.event("sample", text=(sample.stdout or "").strip())
            if sizes := await self._watched_sizes():
                await self._copy_growth(sizes)
        except Exception as error:
            self._log.event("watch_error", error=f"{type(error).__name__}: {error}")

    async def _watched_sizes(self) -> dict[str, int]:
        patterns = " ".join(self.options.watch_files)
        result = await self._container_sh(
            f'for f in {patterns}; do [ -f "$f" ] && echo "$(wc -c <"$f") $f"; done; true'
        )
        lines = (line.strip().partition(" ") for line in (result.stdout or "").splitlines())
        return {path: int(size) for size, _, path in lines if size.isdigit()}

    async def _copy_growth(self, sizes: dict[str, int]) -> None:
        root = self._log.directory / "live" / self.session_id
        for path, size in sizes.items():
            seen, held = self._watched.get(path, (0, b""))
            target = root / path.lstrip("/")
            if ".." in target.parts:
                continue
            if size < seen:  # rewritten from the start
                seen, held = 0, b""
                target.unlink(missing_ok=True)
            while seen < size:
                part = await self._container_sh(
                    f"tail -c +{seen + 1} {shlex.quote(path)} | head -c {_WATCH_CHUNK_BYTES} | base64"
                )
                data = base64.b64decode(part.stdout or "")
                if not data:
                    break
                text, held = self._log.redact_stream(held + data)
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("ab") as file:
                    file.write(text)
                seen += len(data)
                self._watched[path] = seen, held

    async def _container_sh(self, command: str) -> ExecResult:
        if self._compose is not None:
            return await self._compose.main_sh(command)
        return await self._sandbox_exec(command, shell="sh", cwd="/", timeout_sec=30)

    # -- commands --

    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> ExecResult:
        user = self._resolve_user(user)
        env = self._merge_env(env)
        if self._compose is not None:
            return await self._compose.exec(
                command, cwd=cwd or self.task_env_config.workdir, env=env, timeout_sec=timeout_sec, user=user
            )
        if user is None and self._image_user is not None:
            user = self._image_user
            if self._image_home is not None:
                env = {"HOME": self._image_home, **(env or {})}
        cwd = effective_exec_cwd(cwd, self.task_env_config.workdir, self._image_workdir)
        with self._exec_span(command, cwd=cwd, env=env, timeout_sec=timeout_sec, user=user) as span:
            result = await self._sandbox_exec(
                command,
                shell="bash",
                cwd=cwd,
                env=env,
                timeout_sec=timeout_sec,
                user=user,
                offline=self._network_disabled,
            )
            span.update(exit_code=result.return_code, stdout=result.stdout, stderr=result.stderr)
        return result

    def _exec_span(self, command: str, *, env: Mapping[str, str] | None, **fields: Any) -> Any:
        self._log.hide_secrets(env or {})
        return self._log.span("exec", command=command, env_names=sorted(env or {}), **fields)

    async def _sandbox_exec(
        self,
        command: str,
        *,
        shell: str,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout_sec: float | None = None,
        user: str | int | None = None,
        offline: bool = False,
    ) -> ExecResult:
        """Run ``command`` in the sandbox itself, which for compose tasks is the Docker host."""
        sandbox = self._require_sandbox()
        marker = uuid.uuid4().hex
        env = {**(env or {}), _EXEC_ID_VAR: marker}
        script = None
        # Harbor means "no limit" by no timeout, so the sandbox lifetime is the only bound.
        timeout = float(timeout_sec) if timeout_sec else float(self.options.sandbox_timeout_sec)
        try:
            if len(shlex.quote(shlex.quote(command)).encode()) > _INLINE_COMMAND_LIMIT_BYTES:
                script = _scratch_path()
                await sandbox.filesystem.write_file(script, command)
                await sandbox.run_command(f"chmod 644 {script}", timeout=30)
                command = f"{shell} {script}"
            else:
                command = f"{shell} -c {shlex.quote(command)}"
            if user is not None and str(user) not in _ROOT_USERS:
                command = _as_user(command, str(user), keep_home="HOME" in env)
            if offline:
                command = f"nsenter --net={_OFFLINE_NETWORK} sh -c {shlex.quote(command)}"
            try:
                if timeout > COMMAND_TIMEOUT_LIMIT_S:
                    return await self._run_detached(command, cwd=cwd, env=env, timeout=timeout, user=user)
                started = asyncio.get_running_loop().time()
                try:
                    result = await sandbox.run_command(command, cwd=cwd, env=env, timeout=timeout)
                except ApiError as error:
                    # Modal can report a command that ran out of time as a failed request.
                    if error.status >= 500 and asyncio.get_running_loop().time() - started >= timeout:
                        raise CommandTimeoutError(str(error)) from error
                    raise
                if result.timed_out:
                    await self._kill_marked(marker, user)
                if result.truncated:
                    self._log.event("output_truncated", command=command)
                    self.logger.warning("The platform kept only the last 1 MiB of a command's output")
            except CommandTimeoutError as error:
                await self._kill_marked(marker, user)
                return ExecResult(stdout="", stderr=str(error), return_code=_TIMEOUT_EXIT_CODE)
            except BaseException:
                await self._kill_marked(marker, user)
                raise
        finally:
            if script is not None:
                await self._remove(script)
        return ExecResult(stdout=result.stdout, stderr=result.stderr, return_code=result.exit_code)

    async def _run_detached(
        self,
        command: str,
        *,
        cwd: str | None,
        env: Mapping[str, str],
        timeout: float,
        user: str | int | None,
    ) -> ExecResult:
        """Run a command longer than the platform's limit in the background and poll for its exit.

        The platform's tracked processes need glibc, which the Docker host image lacks, and there the
        SDK would cap the command at the limit. Polling also lets an hours-long agent run outlive a
        dropped request.
        """
        sandbox = self._require_sandbox()
        marker = env[_EXEC_ID_VAR]
        run = _scratch_path()
        wrapped = f"({command}) >{run}.out 2>{run}.err; echo $? >{run}.tmp; mv {run}.tmp {run}.exit"
        launch = f"setsid sh -c {shlex.quote(wrapped)} </dev/null >/dev/null 2>&1 &"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        finished = False
        try:
            launched = await sandbox.run_command(launch, cwd=cwd, env=env, timeout=60)
            if launched.exit_code != 0:
                raise RuntimeError(f"Could not start the command: {launched.stderr or launched.stdout}")
            last_answer = loop.time()
            while not finished:
                wait_s = max(1, min(_POLL_S, int(deadline - loop.time())))
                try:
                    status = await sandbox.run_command(
                        f"i=0; while [ ! -f {run}.exit ] && [ $i -lt {wait_s} ]; do sleep 1; i=$((i+1)); done; "
                        f"cat {run}.exit 2>/dev/null || true",
                        timeout=_POLL_S + 30,
                    )
                except (ApiError, ClientError, CommandTimeoutError) as error:
                    transient = error.retryable if isinstance(error, ApiError) else error.code in _POLL_RETRY_CODES
                    if loop.time() >= deadline:
                        exit_code = _TIMEOUT_EXIT_CODE
                        break
                    if not transient or loop.time() - last_answer > _POLL_OUTAGE_S:
                        raise
                    self.logger.debug(f"Retrying a failed poll: {error}")
                    await asyncio.sleep(5)
                    continue
                last_answer = loop.time()
                if finished := bool(status.stdout.strip()):
                    exit_code = int(status.stdout)
                elif loop.time() >= deadline:
                    exit_code = _TIMEOUT_EXIT_CODE
                    break
            if not finished:
                await self._kill_marked(marker, user)
            stdout = (await self._read_bytes(f"{run}.out")).decode(errors="replace")
            stderr = (await self._read_bytes(f"{run}.err")).decode(errors="replace")
            return ExecResult(stdout=stdout, stderr=stderr, return_code=exit_code)
        finally:
            await self._remove(f"{run}.*")

    async def _kill_marked(self, marker: str, user: str | int | None) -> None:
        """Kill every process of a stopped command, also those that left its session or container."""
        find = f"grep -l {_EXEC_ID_VAR}={marker} /proc/[0-9]*/environ 2>/dev/null"
        kill = (
            f'for i in 1 2 3 4 5; do found=$({find}); [ -z "$found" ] && exit 0; '
            'for f in $found; do pid=${f#/proc/}; kill -9 "${pid%/environ}" 2>/dev/null; done; sleep 0.2; done; exit 1'
        )
        commands = [kill]
        if user is not None and str(user) not in _ROOT_USERS:
            # Without CAP_SYS_PTRACE, root cannot read another user's process environment.
            commands.append(_as_user(f"sh -c {shlex.quote(kill)}", str(user), keep_home=True))
        for command in commands:
            try:
                result = await self._require_sandbox().run_command(command, timeout=30)
                if result.exit_code != 0:
                    self.logger.warning(f"A stopped command is still running: {result.stderr}")
            except Exception as error:
                self.logger.warning(f"Could not stop a command: {error}")

    # -- transfers --

    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        target_path = await self._absolute(target_path)
        with self._log.span("upload_file", source=str(source_path), target=target_path):
            if self._compose is not None:
                await self._compose.upload_file(source_path, target_path)
            else:
                await self._put_file(source_path, target_path)

    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> None:
        target_dir = await self._absolute(target_dir)
        with self._log.span("upload_dir", source=str(source_dir), target=target_dir):
            if self._compose is not None:
                await self._compose.upload_dir(source_dir, target_dir)
            else:
                await self._put_dir(source_dir, target_dir)

    async def download_file(self, source_path: str, target_path: Path | str) -> None:
        source_path = await self._absolute(source_path)
        with self._log.span("download_file", source=source_path, target=str(target_path)):
            if self._compose is not None:
                await self._compose.download_file(source_path, target_path)
            else:
                await self._get_file(source_path, target_path)

    async def download_dir(self, source_dir: str, target_dir: Path | str) -> None:
        source_dir = await self._absolute(source_dir)
        with self._log.span("download_dir", source=source_dir, target=str(target_dir)):
            if self._compose is not None:
                await self._compose.download_dir(source_dir, target_dir)
            else:
                await self._get_dir(source_dir, target_dir)

    async def _put_file(self, source_path: Path | str, target_path: str) -> None:
        source = Path(source_path)
        await self._write_bytes(await asyncio.to_thread(source.read_bytes), target_path)
        if source.stat().st_mode & stat.S_IXUSR:
            self._check(await self._transfer_exec(f"chmod a+x {shlex.quote(target_path)}"), f"chmod {target_path}")

    async def _put_dir(self, source_dir: Path | str, target_dir: str) -> None:
        archive = _scratch_path()
        buffer = await asyncio.to_thread(pack_dir_to_bytes, source_dir, compress=True, include_root=False)
        try:
            await self._write_bytes(buffer.getvalue(), archive)
            unpack = remote_unpack_command(archive, target_dir, no_same_owner=True)
            self._check(await self._transfer_exec(unpack), f"unpack into {target_dir}")
        finally:
            await self._remove(archive)

    async def _get_file(self, source_path: str, target_path: Path | str) -> None:
        data = await self._read_bytes(source_path)
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(target.write_bytes, data)
        mode = await self._transfer_exec(f"stat -L -c %a {shlex.quote(source_path)}")
        self._check(mode, f"read the mode of {source_path}")
        target.chmod(0o755 if int((mode.stdout or "").strip(), 8) & stat.S_IXUSR else 0o644)

    async def _get_dir(self, source_dir: str, target_dir: Path | str) -> None:
        archive = _scratch_path()
        try:
            packed = await self._transfer_exec(remote_pack_command(source_dir, archive))
            if not tar_pack_succeeded(
                packed.return_code, stdout=packed.stdout, stderr=packed.stderr, logger=self.logger
            ):
                self._check(packed, f"pack {source_dir}")
            data = await self._read_bytes(archive)
        finally:
            await self._remove(archive)
        await asyncio.to_thread(extract_dir_from_bytes, data, target_dir)

    async def _write_bytes(self, data: bytes, path: str) -> None:
        # The platform's file API carries text only, so bytes travel as base64 parts.
        sandbox = self._require_sandbox()
        parts = _scratch_path()
        encoded = base64.b64encode(data).decode("ascii")
        try:
            for index, start in enumerate(range(0, max(len(encoded), 1), _B64_CHUNK_CHARS)):
                part, name = encoded[start : start + _B64_CHUNK_CHARS], f"{parts}.{index:06d}"
                await self._retry_server_error(partial(sandbox.filesystem.write_file, name, part))
            target = shlex.quote(path)
            result = await self._transfer_exec(
                f'mkdir -p "$(dirname {target})" && cat {parts}.* | base64 -d > {target} '
                f'&& [ "$(wc -c < {target})" -eq {len(data)} ]'
            )
            self._check(result, f"write {path}")
        finally:
            await self._remove(f"{parts}.*")

    async def _read_bytes(self, path: str) -> bytes:
        sandbox = self._require_sandbox()
        parts = _scratch_path()
        source = shlex.quote(path)
        try:
            result = await self._transfer_exec(
                f"[ -f {source} ] || {{ echo 'no such file' >&2; exit 1; }}; "
                f"base64 < {source} | split -b {_B64_CHUNK_CHARS} -a 4 - {parts}. && "
                f'wc -c < {source} && for part in {parts}.*; do if [ -e "$part" ]; then echo "$part"; fi; done'
            )
            self._check(result, f"read {path}")
            size, *names = (result.stdout or "").split()
            chunks = [await self._retry_server_error(partial(sandbox.filesystem.read_file, name)) for name in names]
        finally:
            await self._remove(f"{parts}.*")
        data = base64.b64decode("".join(chunks))
        if len(data) != int(size):
            raise RuntimeError(f"Could not read {path}: got {len(data)} of {size} bytes")
        return data

    async def _retry_server_error(self, call: Callable[[], Awaitable[Any]]) -> Any:
        """Repeat a transfer step, which is safe to do twice, when the platform fails to answer it."""
        for delay in (1, 4, 10):
            try:
                return await call()
            except ApiError as error:
                if error.status < 500:
                    raise
                self.logger.debug(f"Retrying a transfer step: {error}")
            await asyncio.sleep(delay)
        return await call()

    async def _transfer_exec(self, command: str) -> ExecResult:
        result: ExecResult = await self._retry_server_error(
            partial(self._sandbox_exec, command, shell="sh", cwd="/", timeout_sec=_TRANSFER_TIMEOUT_S)
        )
        return result

    async def _absolute(self, path: str) -> str:
        """Resolve a relative path against the task's workdir, where exec runs."""
        if PurePosixPath(path).is_absolute():
            return path
        result = await self.exec("pwd", timeout_sec=30)
        self._check(result, "read the working directory")
        return str(PurePosixPath((result.stdout or "").strip()) / path)

    async def _remove(self, pattern: str) -> None:
        try:
            await self._sandbox_exec(f"rm -f {pattern}", shell="sh", cwd="/", timeout_sec=30)
        except Exception as error:
            self.logger.debug(f"Could not remove {pattern}: {error}")

    @staticmethod
    def _check(result: ExecResult, action: str) -> None:
        if result.return_code != 0:
            raise RuntimeError(f"Could not {action} (exit {result.return_code}): {result.stderr or result.stdout}")


class _Compose(DinDComposeOps):
    """Runs a task's Docker Compose project on a Docker daemon inside the sandbox."""

    _SELF_BIND_LOG_DIRS = True
    # A login shell would replace the PATH defined by the prebuilt image.
    _MAIN_LOGIN_SHELL = False
    _CP_FILE_TIMEOUT_SEC = _TRANSFER_TIMEOUT_S
    _CP_DIR_TIMEOUT_SEC = _TRANSFER_TIMEOUT_S

    _COMPOSE_DIR = "/harbor/compose"
    _ENVIRONMENT_DIR = "/harbor/environment"
    _MOUNTS_FILE = "docker-compose-mounts.json"
    _KEEPALIVE_FILE = "docker-compose-keepalive.json"
    _EXEC_ENV_PREFIX = "HARBOR_EXEC_ENV_"
    _DOCKERD_WAIT_S = 60
    _MAIN_WAIT_S = 60

    def __init__(self, env: ComputeSDKEnvironment) -> None:
        self._env = env

    async def start(self) -> None:
        env = self._env
        with env._log.span("docker_start"):
            await self._start_docker()
        env._check(await self._host_exec(f"mkdir -p {self._COMPOSE_DIR} {self._ENVIRONMENT_DIR}"), "create directories")
        await self._stage_file_to_host(COMPOSE_PREBUILT_PATH, f"{self._COMPOSE_DIR}/{COMPOSE_PREBUILT_PATH.name}")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / self._KEEPALIVE_FILE
            path.write_text(json.dumps({"services": {MAIN_SERVICE_NAME: {"command": ["sh", "-c", "sleep infinity"]}}}))
            await self._stage_file_to_host(path, f"{self._COMPOSE_DIR}/{self._KEEPALIVE_FILE}")
        if env.environment_dir.is_dir():
            await self._stage_dir_to_host(env.environment_dir, self._ENVIRONMENT_DIR)
        for source, target in zip(env.extra_docker_compose_paths, self._extra_files(), strict=True):
            await self._stage_file_to_host(source, target)
        mounts = self._mounts()
        with tempfile.TemporaryDirectory() as directory:
            path = write_mounts_compose_file(Path(directory) / self._MOUNTS_FILE, mounts)
            await self._stage_file_to_host(path, f"{self._COMPOSE_DIR}/{self._MOUNTS_FILE}")
        await self._stage_env_compose_file(self._COMPOSE_DIR)
        if binds := shlex.join(mount["source"] for mount in mounts if mount["type"] == "bind"):
            env._check(await self._host_exec(f"mkdir -p {binds} && chmod 777 {binds}"), "create bind mounts")
        # Every service must have an image: --no-build turns a build-only service into an error.
        with env._log.span("compose_pull"):
            env._check(await self._compose_exec(["pull", "--policy", "missing"]), "pull compose images")
        with env._log.span("compose_up"):
            env._check(await self._compose_exec(["up", "-d", "--no-build"], timeout_sec=300), "start compose services")
        await self._wait_until(
            lambda: self._compose_exec(["exec", "-T", MAIN_SERVICE_NAME, "true"], timeout_sec=10),
            self._MAIN_WAIT_S,
            "The main compose service did not start",
        )
        if workdir := env.task_env_config.workdir:
            make = ["exec", "-T", "-u", "root", MAIN_SERVICE_NAME, "mkdir", "-p", workdir]
            env._check(await self._compose_exec(make, timeout_sec=30), "create workdir")

    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        await self._make_dir(str(PurePosixPath(target_path).parent))
        await super().upload_file(source_path, target_path)

    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> None:
        await self._make_dir(target_dir)
        await super().upload_dir(source_dir, target_dir)

    async def _make_dir(self, path: str) -> None:
        # `docker compose cp` creates the target itself, but not its parents.
        self._env._check(await self.main_sh(f"mkdir -p {shlex.quote(path)}"), f"create {path}")

    async def _start_docker(self) -> None:
        # Some providers run the image's entrypoint, which starts dockerd; others do not.
        result = await self._host_exec(
            "for i in 1 2 3 4 5; do docker info >/dev/null 2>&1 && exit 0; pgrep dockerd >/dev/null || break; sleep 1; "
            "done; pgrep dockerd >/dev/null || "
            "(nohup dockerd-entrypoint.sh dockerd >/var/log/dockerd.log 2>&1 </dev/null &)",
            timeout_sec=60,
        )
        self._env._check(result, "start dockerd")
        await self._wait_until(
            lambda: self._host_exec("docker info 2>&1 || { tail -n 20 /var/log/dockerd.log; exit 1; }", timeout_sec=15),
            self._DOCKERD_WAIT_S,
            "The Docker daemon did not start",
        )

    @staticmethod
    async def _wait_until(probe: Any, timeout_s: float, message: str) -> None:
        deadline = asyncio.get_running_loop().time() + timeout_s
        while True:
            result = await probe()
            if result.return_code == 0:
                return
            if asyncio.get_running_loop().time() >= deadline:
                raise RuntimeError(f"{message}: {result.stdout} {result.stderr}")
            await asyncio.sleep(2)

    def _mounts(self) -> list[Any]:
        return [self_bind_mount(mount) if mount["type"] == "bind" else mount for mount in self._env._mounts]

    def _extra_files(self) -> list[str]:
        return [
            f"{self._COMPOSE_DIR}/docker-compose-extra-{index}.yaml"
            for index in range(len(self._env.extra_docker_compose_paths))
        ]

    def _compose_command(self, subcommand: list[str]) -> list[str]:
        prebuilt = self._env.task_env_config.docker_image is not None
        files = [f"{self._COMPOSE_DIR}/{COMPOSE_PREBUILT_PATH.name if prebuilt else self._KEEPALIVE_FILE}"]
        if (self._env.environment_dir / COMPOSE_FILE_NAME).is_file():
            files.append(f"{self._ENVIRONMENT_DIR}/{COMPOSE_FILE_NAME}")
        # Harbor's mounts come last so a task cannot replace its log directories.
        files += [
            *self._extra_files(),
            f"{self._COMPOSE_DIR}/{ENV_COMPOSE_NAME}",
            f"{self._COMPOSE_DIR}/{self._MOUNTS_FILE}",
        ]
        flags = [arg for path in files for arg in ("-f", path)]
        return [
            "docker", "compose", "-p", "harbor", "--project-directory", self._ENVIRONMENT_DIR, *flags, *subcommand,
        ]  # fmt: skip

    def _compose_env(self) -> dict[str, str]:
        env = self._env
        infra = ComposeInfraEnvVars(
            # A task may name main's image by either variable, and nothing is built here.
            main_image_name=env.task_env_config.docker_image or "harbor-main",
            context_dir=self._ENVIRONMENT_DIR,
            prebuilt_image_name=env.task_env_config.docker_image,
            cpus=env._effective_cpus,
            memory=None if env._effective_memory_mb is None else f"{env._effective_memory_mb}M",
        ).to_env_dict()
        infra.update(legacy_log_mount_env_vars(self._mounts(), host_value="target"))
        # A task's Docker settings reach its container, but must not redirect this Docker CLI.
        infra.update(DOCKER_HOST="unix:///var/run/docker.sock", DOCKER_CONTEXT="default")
        merged: dict[str, str] = merge_compose_env(user_env=env._startup_env(), infra_env=infra, logger=env.logger)
        return merged

    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
        *,
        service: str | None = None,
    ) -> ExecResult:
        # The platform records command text, so values (often credentials) travel in the request's
        # env under private names and the host shell expands them into `-e KEY=value`.
        exec_env = {f"{self._EXEC_ENV_PREFIX}{index}": value for index, value in enumerate((env or {}).values())}
        flags = [f'-e {shlex.quote(key)}="${{{name}}}"' for key, name in zip(env or {}, exec_env, strict=True)]
        if cwd:
            flags.append(f"-w {shlex.quote(cwd)}")
        if user is not None:
            flags.append(f"-u {shlex.quote(str(user))}")
        service = service or MAIN_SERVICE_NAME
        argv = ["bash" if service == MAIN_SERVICE_NAME else "sh", "-c", command]
        with self._env._exec_span(
            command, service=service, cwd=cwd, env=env, timeout_sec=timeout_sec, user=user
        ) as span:
            result = await self._exec_in(service, argv, flags, exec_env, timeout_sec)
            span.update(exit_code=result.return_code, stdout=result.stdout, stderr=result.stderr)
        return result

    async def _exec_in(
        self, service: str, argv: list[str], flags: list[str], exec_env: dict[str, str], timeout_sec: int | None
    ) -> ExecResult:
        # Stopping the Docker CLI leaves the process in the container, so it carries the marker too.
        flags.append(f'-e {_EXEC_ID_VAR}="${_EXEC_ID_VAR}"')
        parts = [shlex.join(self._compose_command(["exec", "-T"])), *flags, shlex.join([service, *argv])]
        return await self._run(" ".join(parts), exec_env, timeout_sec)

    async def main_sh(self, command: str) -> ExecResult:
        """Run a trace command as root in the main service."""
        argv = ["exec", "-T", "-u", "root", MAIN_SERVICE_NAME, "sh", "-c", command]
        return await self._compose_exec(argv, timeout_sec=30)

    async def _compose_exec(self, subcommand: list[str], timeout_sec: int | None = None) -> ExecResult:
        return await self._run(shlex.join(self._compose_command(subcommand)), {}, timeout_sec)

    async def _run(self, command: str, exec_env: dict[str, str], timeout_sec: int | None) -> ExecResult:
        return await self._env._sandbox_exec(
            command, shell="sh", cwd="/", env={**self._compose_env(), **exec_env}, timeout_sec=timeout_sec
        )

    async def _host_exec(self, command: str, timeout_sec: int | None = 60) -> ExecResult:
        return await self._env._sandbox_exec(command, shell="sh", cwd="/", timeout_sec=timeout_sec)

    async def _stage_file_to_host(self, source_path: Path | str, host_path: str) -> None:
        await self._env._put_file(source_path, host_path)

    async def _stage_dir_to_host(self, source_dir: Path | str, host_dir: str) -> None:
        await self._env._put_dir(source_dir, host_dir)

    async def _fetch_file_from_host(self, host_path: str, target_path: Path | str) -> None:
        await self._env._get_file(host_path, target_path)

    async def _fetch_dir_from_host(self, host_dir: str, target_dir: Path | str) -> None:
        await self._env._get_dir(host_dir, target_dir)


def _scratch_path() -> str:
    return f"/tmp/.computesdk-{uuid.uuid4().hex}"


def _renew_watchdog_command(renewal: int, lease_sec: int) -> str:
    """Record a renewal, and start the process that ends the sandbox without them unless it runs.

    It kills every process, which includes the sandbox's entrypoint, and Modal ends a sandbox whose
    entrypoint exits. Each renewal restarts it, as a task may kill processes by name.
    """
    step = max(1, lease_sec // _LEASE_CHECKS)
    # Uptime, unlike the date, cannot be changed by a task.
    watchdog = (
        f"echo $$ >{_LEASE_FILE}.pid; last=; "
        "while :; do read -r up _ </proc/uptime; up=${up%.*}; "
        f"now=$(cat {_LEASE_FILE} 2>/dev/null); "
        '[ "$now" = off ] && exit 0; '
        'if [ "$now" != "$last" ] || [ -z "$since" ]; then last=$now; since=$up; fi; '
        f"if [ $((up - since)) -ge {lease_sec} ]; then kill -9 -1; fi; sleep {step}; done"
    )
    running = f"grep -q {_LEASE_FILE} /proc/$(cat {_LEASE_FILE}.pid 2>/dev/null)/cmdline 2>/dev/null"
    return (
        '[ "$(id -u)" = 0 ] || { echo "needs root" >&2; exit 1; }; mkdir -p /run; '
        f'[ "$(cat {_LEASE_FILE} 2>/dev/null)" = off ] && exit 0; '
        f"echo {renewal} >{_LEASE_FILE} || exit 1; {running} && exit 0; "
        f"setsid sh -c {shlex.quote(watchdog)} </dev/null >/dev/null 2>&1 & "
        f"for i in 1 2 3 4 5; do {running} && exit 0; sleep 1; done; exit 1"
    )


def _parse_dockerfile_user(path: Path) -> tuple[str | None, str | None]:
    """Return the final stage's USER, or None for root, and the HOME it sets."""
    if not path.is_file():
        return None, None
    from dockerfile_parse import DockerfileParser

    with tempfile.TemporaryDirectory() as directory:
        parser = DockerfileParser(path=directory)
        parser.content = path.read_text()
        home = parser.envs.get("HOME")
        user: str | None = None
        end = 0
        for instruction in parser.structure:
            if instruction["instruction"] == "FROM":
                user = None
            elif instruction["instruction"] == "USER":
                user, end = instruction["value"], instruction["endline"]
        if user is not None:
            # USER sees only the variables set above it.
            parser.content = "".join(parser.lines[: end + 1])
            user = _expand_variables(user, {**parser.args, **parser.envs}).strip().strip("\"'")
            if not user or "$" in user:
                raise ValueError(f"Cannot tell which user the image runs as: {path} does not set the variables in USER")
    return (None if user in _ROOT_USERS else user), home


def _expand_variables(value: str, variables: Mapping[str, str]) -> str:
    """Substitute ``$NAME``, ``${NAME}``, ``${NAME:-default}`` and ``${NAME:+other}`` like a Dockerfile does."""

    def expand(match: re.Match[str]) -> str:
        current = variables.get(match["plain"] or match["braced"], "")
        if match["operator"] == "-":
            return current or match["word"]
        if match["operator"] == "+":
            return match["word"] if current else ""
        return current

    return re.sub(r"\$(?:(?P<plain>\w+)|\{(?P<braced>\w+)(?::(?P<operator>[-+])(?P<word>[^}]*))?\})", expand, value)


def _as_user(command: str, user: str, *, keep_home: bool) -> str:
    """Wrap a command to run as ``user``, given like Docker's ``--user``: name or uid, with an optional group.

    ``setpriv`` keeps the image's PATH, which PAM resets under ``su``, and takes uids without an
    account. BusyBox images only have ``su``.
    """
    name, _, group = user.partition(":")
    home = "" if keep_home else 'HOME=$(printf %s "$entry" | cut -d: -f6); export HOME="${HOME:-/}"; '
    return (
        f"u={shlex.quote(name)}; g={shlex.quote(group)}; set -- {command}; "
        'entry=$(getent passwd "$u"); account=${entry%%:*}; '
        'uid=$(id -u "$u" 2>/dev/null || echo "$u"); '
        'if [ -n "$g" ]; then gid=$(getent group "$g" | cut -d: -f3); gid=${gid:-$g}; '
        'else gid=$(id -g "$u" 2>/dev/null || echo 0); fi; '
        f'{home}export USER="${{account:-$u}}" LOGNAME="${{account:-$u}}"; '
        "groups=--clear-groups; "
        'if [ -n "$account" ] && [ -z "$g" ]; then groups=--init-groups; fi; '
        'if setpriv --reuid "$uid" --regid "$gid" "$groups" true 2>/dev/null; then '
        'exec setpriv --reuid "$uid" --regid "$gid" "$groups" "$@"; '
        'elif [ -n "$account" ] && [ -z "$g" ]; then exec su -m -s /bin/sh -c \'exec "$@"\' -- "$account" sh "$@"; '
        'else echo "cannot run as user $u: the image has no usable setpriv" >&2; exit 126; fi'
    )
