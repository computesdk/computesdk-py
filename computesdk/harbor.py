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
import binascii
import codecs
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
from typing import Any, Literal, NoReturn

try:
    import yaml  # type: ignore[import-untyped]
    from harbor.constants import MAIN_SERVICE_NAME
    from harbor.environments.base import BaseEnvironment, ExecResult, OutputCallback, SandboxBuildFailedError
    from harbor.environments.capabilities import EnvironmentCapabilities, EnvironmentResourceCapabilities
    from harbor.environments.compose_service_ops import ComposeServiceOpsMixin
    from harbor.environments.definition import (
        COMPOSE_FILE_NAME,
        DOCKERFILE_NAME,
        effective_exec_cwd,
        parse_dockerfile_workdir,
        require_agent_environment_definition,
        should_use_prebuilt_docker_image,
    )
    from harbor.environments.dind_compose import DinDComposeOps
    from harbor.environments.docker import (
        COMPOSE_BUILD_PATH,
        COMPOSE_PREBUILT_PATH,
        ENV_COMPOSE_NAME,
        RESOURCES_COMPOSE_NAME,
        self_bind_mount,
        write_mounts_compose_file,
        write_resources_compose_file,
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
    from harbor.models.task.config import NetworkMode, NetworkPolicy
    from harbor.models.trial.config import ResourceMode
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
_OOM_ERROR_CODES = frozenset({"oom_killed", "out_of_memory", "memory_limit_exceeded"})
_OOM_ERROR_PATTERN = re.compile(r"\boom(?:_?killed)?\b|out of memory|memory limit exceeded", re.IGNORECASE)
_CLIENT_POOL: dict[tuple[int, Any], tuple[Compute, int]] = {}


class SandboxLikelyOutOfMemoryError(RuntimeError):
    """Raised when a sandbox dies or fails due to out-of-memory."""


class RuntimeRequestError(RuntimeError):
    """Raised on transient ComputeSDK transport or platform API failures."""


def _acquire_compute() -> tuple[tuple[int, Any], Compute]:
    key = (id(asyncio.get_running_loop()), Compute)
    entry = _CLIENT_POOL.get(key)
    if entry is not None:
        client, refs = entry
        _CLIENT_POOL[key] = (client, refs + 1)
        return key, client
    client = Compute()
    _CLIENT_POOL[key] = (client, 1)
    return key, client


async def _release_compute(key: tuple[int, Any], client: Compute) -> None:
    entry = _CLIENT_POOL.get(key)
    if entry is None or entry[0] is not client:
        await client.aclose()
        return
    _, refs = entry
    if refs > 1:
        _CLIENT_POOL[key] = (client, refs - 1)
        return
    _CLIENT_POOL.pop(key, None)
    await client.aclose()


def _is_oom_error(error: Exception) -> bool:
    if isinstance(error, ApiError) and error.code in _OOM_ERROR_CODES:
        return True
    return bool(_OOM_ERROR_PATTERN.search(str(error)))


def _translate_infra_error(error: Exception) -> NoReturn:
    if _is_oom_error(error):
        raise SandboxLikelyOutOfMemoryError(str(error)) from error
    raise RuntimeRequestError(str(error)) from error


def _resolve_registry_creds(creds: str) -> str:
    if creds.startswith("env:"):
        var_name = creds[4:].strip()
        value = os.environ.get(var_name)
        if not value:
            raise SandboxBuildFailedError(f"Registry auth environment variable {var_name!r} is not set")
        return value
    return creds


def _docker_config_secrets(config_path: Path) -> dict[str, str]:
    try:
        raw = json.loads(config_path.read_text())
    except Exception:
        return {}
    secrets: dict[str, str] = {}
    auths = raw.get("auths") if isinstance(raw, dict) else None
    if not isinstance(auths, dict):
        return secrets
    idx = 0
    for entry in auths.values():
        if not isinstance(entry, dict):
            continue
        for field in ("identitytoken", "password", "registrytoken"):
            val = entry.get(field)
            if isinstance(val, str) and val:
                secrets[f"DOCKER_CONFIG_TOKEN_{idx}"] = val
                idx += 1
        auth_b64 = entry.get("auth")
        if isinstance(auth_b64, str) and auth_b64:
            secrets[f"DOCKER_CONFIG_TOKEN_{idx}"] = auth_b64
            idx += 1
            try:
                decoded = base64.b64decode(auth_b64).decode("utf-8", errors="ignore")
                _, sep, pwd = decoded.partition(":")
                if sep and pwd:
                    secrets[f"DOCKER_CONFIG_PASSWORD_{idx}"] = pwd
                    idx += 1
            except Exception:
                pass
    return secrets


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
    dockerd_wait_sec: int = Field(
        default=60, gt=0, description="Seconds to wait for dockerd to start inside a DinD sandbox."
    )
    compose_up_timeout_sec: int | None = Field(
        default=None,
        gt=0,
        description="Timeout in seconds for docker compose up (defaults to max(300, build_timeout_sec)).",
    )
    snapshot_id: str | None = Field(
        default=None, description="Platform snapshot ID to boot instead of a container image."
    )
    secrets: list[str] = Field(
        default_factory=list,
        description="ComputeSDK secret names to inject into the sandbox (comma-separated).",
    )
    region_class: str | None = Field(default=None, description="Target region class for sandbox placement.")
    docker_config_path: str | None = Field(
        default=None,
        description="Local Docker config.json to stage into DinD sandboxes for private registry authentication.",
    )
    registry_auth: dict[str, str] = Field(
        default_factory=dict,
        description="Private registry credentials for DinD docker login (mapping registry host to 'user:password').",
    )
    uncapped_output: bool = Field(
        default=False,
        description="Capture full stdout/stderr via scratch files on short commands to avoid the 1 MiB platform cap.",
    )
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

    @field_validator("provider_order", "compose_provider_order", "watch_files", "secrets", mode="before")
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
        return EnvironmentResourceCapabilities(
            cpu_limit=True,
            memory_limit=True,
            fractional_cpus=True,
        )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._compute: Compute | None = None
        self._compute_key: tuple[int, Any] | None = None
        self._unsettled: list[tuple[str, str]] = []
        self._sandbox: Sandbox | None = None
        self._creating: asyncio.Task[Sandbox] | None = None
        self._stopping = False
        self._compose = _Compose(self) if self._uses_compose else None
        self._log = EventLog(self.trial_paths.trial_dir, self.session_id)
        self._log.hide_secrets(self._startup_env())
        if self.options.registry_auth:
            reg_secrets: dict[str, str] = {}
            for i, raw_creds in enumerate(self.options.registry_auth.values()):
                resolved = os.environ.get(raw_creds[4:].strip(), "") if raw_creds.startswith("env:") else raw_creds
                pwd = resolved.partition(":")[2] or resolved
                if pwd:
                    reg_secrets[f"REGISTRY_PASSWORD_{i}"] = pwd
            self._log.hide_secrets(reg_secrets, min_chars=4)
        if self.options.docker_config_path:
            cfg = Path(self.options.docker_config_path).expanduser()
            if cfg.is_file():
                self._log.hide_secrets(_docker_config_secrets(cfg), min_chars=4)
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
        return EnvironmentCapabilities(
            docker_compose=True,
            disable_internet=True,
            dynamic_network_policy=True,
        )

    @property
    def _has_compose_files(self) -> bool:
        return (self.environment_dir / COMPOSE_FILE_NAME).is_file() or bool(self.extra_docker_compose_paths)

    @property
    def _needs_dockerfile_build(self) -> bool:
        return (
            not self.task_env_config.docker_image
            and not self.options.snapshot_id
            and (self.environment_dir / DOCKERFILE_NAME).is_file()
        )

    @property
    def _uses_compose(self) -> bool:
        return self._has_compose_files or self._needs_dockerfile_build

    def _validate_definition(self) -> None:
        if self.options.snapshot_id:
            return
        require_agent_environment_definition(
            self.environment_dir,
            docker_image=self.task_env_config.docker_image,
            extra_docker_compose_paths=self.extra_docker_compose_paths,
        )

    def _compose_service_transport(self, service: str | None) -> _Compose:
        if self._compose is None or not self._has_compose_files:
            raise self._compose_unsupported(service)
        return self._compose

    def _require_sandbox(self) -> Sandbox:
        if self._sandbox is None:
            raise RuntimeError("ComputeSDK sandbox is not running. Call start() first.")
        return self._sandbox

    # -- lifecycle --

    async def start(self, force_build: bool) -> None:
        if (
            force_build
            and self._compose is None
            and not self.options.snapshot_id
            and (self.environment_dir / DOCKERFILE_NAME).is_file()
        ):
            self._compose = _Compose(self)
            self._image_user = None
            self._image_home = None
        elif force_build and self._compose is None:
            self.logger.warning("ComputeSDK has no Dockerfile to rebuild; ignoring force_build.")
        self._validate_user_mounts()
        # Harbor cancels start() when it takes too long. The create keeps going so stop() can
        # destroy the sandbox instead of leaking it.
        self._stopping = False
        self._creating = asyncio.create_task(self._create_sandbox())
        try:
            self._sandbox = await asyncio.shield(self._creating)
        except asyncio.CancelledError:
            self._stopping = True
            raise
        except BaseException:
            self._creating = None
            if (
                self._compute is not None
                and self._compute_key is not None
                and not self._unsettled
                and self._sandbox is None
            ):
                await _release_compute(self._compute_key, self._compute)
                self._compute = None
                self._compute_key = None
            raise
        self._creating = None
        self.logger.debug(f"ComputeSDK sandbox {self._sandbox.id} is running on {self._sandbox.provider}")
        try:
            if self.options.lease_sec:
                await self._start_lease(self._sandbox)
            if self.options.watch_interval_sec:
                self._watching = asyncio.create_task(self._watch())
            if self._compose is not None:
                await self._compose.start(force_build=force_build)
                # Harbor skips this unless extra compose files alone made this a compose task.
                await self._upload_environment_dir_after_start()
                return
            if self._network_disabled:
                await self._ensure_offline_namespace()
            if workdir := self.task_env_config.workdir:
                self._check(await self.exec(f"mkdir -p {shlex.quote(workdir)}", cwd="/", user="root"), "create workdir")
            file_targets = self._user_file_mount_targets()
            dir_targets = [t for t in self._mount_targets(writable_only=True) if t not in file_targets]
            if created := await self.ensure_dirs(dir_targets):
                self._check(created, "create mount directories")
            await self._upload_user_mounts()
            await self._upload_environment_dir_after_start()
        except BaseException:
            await self.stop(delete=True)
            raise

    def _validate_user_mounts(self) -> None:
        for mount in self._host_mounts:
            if mount.get("type") != "bind":
                if self._compose is not None:
                    continue
                raise ValueError(
                    f"ComputeSDK does not support user mount type {mount.get('type')!r} for {mount.get('target')!r}"
                )
            source = Path(mount["source"])
            if not source.exists():
                raise ValueError(f"User bind mount source does not exist: {source}")

    def _user_file_mount_targets(self) -> set[str]:
        return {
            mount["target"]
            for mount in self._host_mounts
            if mount.get("type") == "bind" and Path(mount["source"]).is_file()
        }

    async def _upload_user_mounts(self) -> None:
        for mount in self._host_mounts:
            if mount.get("type") != "bind":
                continue
            source = Path(mount["source"])
            target = mount["target"]
            if source.is_dir():
                await self._put_dir(source, target)
            else:
                await self._put_file(source, target)
            if self._compose is None and mount.get("read_only"):
                q = shlex.quote(target)
                ro_cmd = f"(mount --bind {q} {q} && mount -o remount,ro,bind {q}) 2>/dev/null || chmod -R a-w {q}"
                res = await self._sandbox_exec(ro_cmd, shell="sh", timeout_sec=30)
                if res.return_code != 0:
                    raise RuntimeRequestError(f"Could not mark mount {target} read-only: {res.stderr or res.stdout}")

    async def _ensure_offline_namespace(self) -> None:
        command = (
            f"[ -e {_OFFLINE_NETWORK} ] && nsenter --net={_OFFLINE_NETWORK} true 2>/dev/null || ({_OFFLINE_SETUP})"
        )
        result = await self._sandbox_exec(command, shell="sh", timeout_sec=30)
        if result.return_code != 0:
            raise RuntimeRequestError(
                f"Could not cut the network (exit {result.return_code}): {result.stderr or result.stdout}"
            )

    async def _apply_network_policy(self, network_policy: NetworkPolicy) -> None:
        if self._compose is not None:
            await self._compose.apply_network_policy(network_policy)
            return
        if network_policy.network_mode == NetworkMode.NO_NETWORK:
            await self._ensure_offline_namespace()

    def _sandbox_label(self) -> str:
        base = f"{self.options.label_prefix}:{self.session_id}"
        if self.context_id is not None:
            return f"{base}:{self.context_id}"
        return base

    async def _create_sandbox(self) -> Sandbox:
        if self._compute is None:
            self._compute_key, self._compute = _acquire_compute()
        options = self.options
        providers = list(options.compose_provider_order if self._compose is not None else options.provider_order)
        if self._compose is None and self._image_user is not None:
            # Harbor sets up the sandbox as root, whatever user the image declares.
            allowed = [provider for provider in providers if provider not in _IMAGE_USER_PROVIDERS]
            if not allowed:
                raise SandboxBuildFailedError(
                    f"The image runs as {self._image_user}, and {providers} cannot run commands as root"
                )
            providers = allowed
        last_error: Exception | None = None
        lifetime = options.sandbox_timeout_sec
        label = self._sandbox_label()
        for index, provider in enumerate(providers):
            if self._stopping:
                raise RuntimeError("The environment was stopped before a sandbox was created")
            if self._compose is None and self._image_user is not None and provider in _IMAGE_USER_PROVIDERS:
                continue
            request: dict[str, Any] = {
                "provider": provider,
                "cpus": self._effective_cpus,
                "memory_mb": self._effective_memory_mb,
                "disk_mb": self._effective_storage_mb,
                # A create can take minutes, and the sandbox's clock may start before it answers.
                "timeout": min(options.lease_sec + _PENDING_CREATE_WAIT_S if options.lease_sec else lifetime, lifetime)
                if provider in _EXTENDABLE_PROVIDERS
                else lifetime,
                "label": label,
            }
            if self._compose is not None:
                request["image"] = options.dind_image
            elif options.snapshot_id:
                request["snapshot_id"] = options.snapshot_id
            else:
                request["image"] = self.task_env_config.docker_image
            if options.secrets:
                request["secrets"] = list(options.secrets)
            if options.region_class:
                request["region_class"] = options.region_class
            self._create_started = asyncio.get_running_loop().time()
            try:
                with self._log.span("create", **request):
                    sandbox = await self._compute.sandbox.create(credential_source=options.credential_source, **request)
                # Record the sandbox immediately so spend accounting and cancel cleanup always see it.
                self._sandbox = sandbox
                rate = ((sandbox.info.raw.get("placement") or {}).get("rateUsd") or {}).get("perSecond")
                self._log.event(
                    "sandbox_created",
                    sandbox_id=sandbox.id,
                    provider=sandbox.provider,
                    usd_per_second=rate,
                    context_id=str(self.context_id) if self.context_id is not None else None,
                )
                if self._compose is None and await self._probe_image_identity(sandbox, provider):
                    # Detected a non-root image USER on a provider that cannot become root; fail over.
                    await self._destroy(self._compute, sandbox.id)
                    self._sandbox = None
                    remaining = [p for p in providers[index + 1 :] if p not in _IMAGE_USER_PROVIDERS]
                    if not remaining:
                        raise SandboxBuildFailedError(
                            f"The image runs as {self._image_user}, and {providers} cannot run commands as root"
                        )
                    continue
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
                        raise RuntimeRequestError(str(error)) from error
                    self._unsettled.append((provider, request["label"]))
                self.logger.warning(f"ComputeSDK could not create a sandbox on {provider}: {error}")
                last_error = error
        is_transient = (isinstance(last_error, ClientError) and last_error.code != "create_failed") or (
            isinstance(last_error, ApiError) and (last_error.status == 429 or last_error.status >= 500)
        )
        if is_transient:
            raise RuntimeRequestError(
                f"No provider in {providers} could create the sandbox: {last_error}"
            ) from last_error
        raise SandboxBuildFailedError(
            f"No provider in {providers} could create the sandbox: {last_error}"
        ) from last_error

    async def _probe_image_identity(self, sandbox: Sandbox, provider: str) -> bool:
        """Detect inherited/prebuilt image USER and WORKDIR when no local Dockerfile declared them.

        Returns True when the sandbox runs as a non-root user on a provider that cannot become root,
        signaling that create should fail over to a root-capable provider.
        """
        need_user = self._image_user is None and provider in _IMAGE_USER_PROVIDERS
        need_workdir = self._image_workdir is None and not self.task_env_config.workdir
        if not need_user and not need_workdir:
            return False
        try:
            probe = await sandbox.run_command(
                'id -u; id -un 2>/dev/null || id -u; printf "%s\\n" "$HOME"; pwd', timeout=15
            )
        except Exception as error:
            self.logger.debug(f"Could not probe image identity on {provider}: {error}")
            return False
        if probe.exit_code != 0:
            return False
        lines = (probe.stdout or "").splitlines()
        if len(lines) < 4:
            return False
        uid_str, uname, home, pwd = (line.strip() for line in lines[:4])
        if need_user and uid_str.isdigit() and int(uid_str) != 0:
            self._image_user = uname or uid_str
            self._image_home = home or None
            self.logger.info(
                f"Detected non-root image user {self._image_user} on {provider}; "
                "failing over to a root-capable provider"
            )
            return True
        if need_workdir and pwd.startswith("/") and pwd != "/" and not (uid_str == "0" and pwd == "/root"):
            self._image_workdir = pwd
        return False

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
            compute_key, self._compute_key = self._compute_key, None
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
                if compute is not None and compute_key is not None:
                    await _release_compute(compute_key, compute)
                elif compute is not None:
                    await compute.aclose()

    async def _finish_background_work(self) -> None:
        if self._creating is not None:
            creating, self._creating = self._creating, None
            try:
                self._sandbox = await asyncio.wait_for(creating, timeout=_PENDING_CREATE_WAIT_S)
            except (Exception, asyncio.CancelledError) as error:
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
                stream=True,
                uncapped=self.options.uncapped_output,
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
        stream: bool = False,
        uncapped: bool = False,
        raw_errors: bool = False,
    ) -> ExecResult:
        """Run ``command`` in the sandbox itself, which for compose tasks is the Docker host."""
        sandbox = self._require_sandbox()
        marker = uuid.uuid4().hex
        env = {**(env or {}), _EXEC_ID_VAR: marker}
        script = None
        callback = self._output_callback() if stream else None
        # Harbor means "no limit" by no timeout, so the sandbox lifetime is the only bound.
        timeout = float(timeout_sec) if timeout_sec else float(self.options.sandbox_timeout_sec)
        try:
            if len(shlex.quote(shlex.quote(command)).encode()) > _INLINE_COMMAND_LIMIT_BYTES:
                script = _scratch_path()
                try:
                    await sandbox.filesystem.write_file(script, command)
                    await sandbox.run_command(f"chmod 644 {script}", timeout=30)
                except (ApiError, ClientError, SandboxNotFoundError) as error:
                    if not raw_errors:
                        _translate_infra_error(error)
                    raise
                command = f"{shell} {script}"
            else:
                command = f"{shell} -c {shlex.quote(command)}"
            if user is not None and str(user) not in _ROOT_USERS:
                command = _as_user(command, str(user), keep_home="HOME" in env)
            if offline:
                command = f"nsenter --net={_OFFLINE_NETWORK} sh -c {shlex.quote(command)}"
            try:
                if timeout > COMMAND_TIMEOUT_LIMIT_S or uncapped:
                    return await self._run_detached(
                        command, cwd=cwd, env=env, timeout=timeout, user=user, callback=callback
                    )
                started = asyncio.get_running_loop().time()
                run_kwargs: dict[str, Any] = {}
                if callback is not None:
                    run_kwargs["on_stdout"] = lambda chunk: callback(chunk, "stdout")
                    run_kwargs["on_stderr"] = lambda chunk: callback(chunk, "stderr")
                try:
                    result = await sandbox.run_command(command, cwd=cwd, env=env, timeout=timeout, **run_kwargs)
                except ApiError as error:
                    # Modal can report a command that ran out of time as a failed request.
                    if error.status >= 500 and asyncio.get_running_loop().time() - started >= timeout:
                        raise CommandTimeoutError(str(error)) from error
                    if not raw_errors:
                        _translate_infra_error(error)
                    raise
                except ClientError as error:
                    if not raw_errors:
                        raise RuntimeRequestError(str(error)) from error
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
        callback: OutputCallback | None = None,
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
        streamed_pos = {"stdout": 0, "stderr": 0}
        decoders = {
            "stdout": codecs.getincrementaldecoder("utf-8")(errors="replace"),
            "stderr": codecs.getincrementaldecoder("utf-8")(errors="replace"),
        }
        try:
            try:
                launched = await sandbox.run_command(launch, cwd=cwd, env=env, timeout=60)
            except (ApiError, ClientError, SandboxNotFoundError) as error:
                _translate_infra_error(error)
            if launched.exit_code != 0:
                raise RuntimeRequestError(f"Could not start the command: {launched.stderr or launched.stdout}")
            last_answer = loop.time()
            poll_interval = 10 if callback is not None else _POLL_S
            while not finished:
                wait_s = max(1, min(poll_interval, int(deadline - loop.time())))
                try:
                    status = await sandbox.run_command(
                        f"i=0; while [ ! -f {run}.exit ] && [ $i -lt {wait_s} ]; do sleep 1; i=$((i+1)); done; "
                        f"cat {run}.exit 2>/dev/null || true",
                        timeout=poll_interval + 30,
                    )
                except (ApiError, ClientError, CommandTimeoutError, SandboxNotFoundError) as error:
                    if _is_oom_error(error):
                        raise SandboxLikelyOutOfMemoryError(str(error)) from error
                    transient = (
                        (not isinstance(error, SandboxNotFoundError) and error.retryable)
                        if isinstance(error, ApiError)
                        else error.code in _POLL_RETRY_CODES
                    )
                    if not transient or loop.time() - last_answer > _POLL_OUTAGE_S:
                        raise RuntimeRequestError(str(error)) from error
                    if loop.time() >= deadline:
                        exit_code = _TIMEOUT_EXIT_CODE
                        break
                    self.logger.debug(f"Retrying a failed poll: {error}")
                    await asyncio.sleep(5)
                    continue
                last_answer = loop.time()
                if finished := bool(status.stdout.strip()):
                    exit_code = int(status.stdout)
                else:
                    if callback is not None:
                        await self._stream_detached_output(run, streamed_pos, decoders, callback)
                    if loop.time() >= deadline:
                        exit_code = _TIMEOUT_EXIT_CODE
                        break
            if not finished:
                await self._kill_marked(marker, user)
            if callback is not None:
                await self._stream_detached_output(run, streamed_pos, decoders, callback, final=True)
            stdout = (await self._read_bytes(f"{run}.out")).decode(errors="replace")
            stderr = (await self._read_bytes(f"{run}.err")).decode(errors="replace")
            return ExecResult(stdout=stdout, stderr=stderr, return_code=exit_code)
        finally:
            await self._remove(f"{run}.*")

    async def _stream_detached_output(
        self,
        run: str,
        positions: dict[str, int],
        decoders: Mapping[str, codecs.IncrementalDecoder],
        callback: OutputCallback,
        *,
        final: bool = False,
    ) -> None:
        sandbox = self._require_sandbox()
        for stream_name, suffix in (("stdout", "out"), ("stderr", "err")):
            while True:
                pos = positions[stream_name]
                try:
                    cmd = (
                        f"[ -f {run}.{suffix} ] && tail -c +{pos + 1} {run}.{suffix}"
                        f" | head -c {_WATCH_CHUNK_BYTES} | base64 || true"
                    )
                    part = await sandbox.run_command(cmd, timeout=15)
                except Exception:
                    break
                try:
                    data = base64.b64decode(part.stdout or "")
                except (binascii.Error, ValueError):
                    break
                if not data:
                    break
                positions[stream_name] = pos + len(data)
                text = decoders[stream_name].decode(data, final=False)
                if text:
                    await callback(text, stream_name)
                if len(data) < _WATCH_CHUNK_BYTES:
                    break
            if final:
                tail = decoders[stream_name].decode(b"", final=True)
                if tail:
                    await callback(tail, stream_name)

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
                try:
                    await self._retry_server_error(partial(sandbox.filesystem.write_file, name, part))
                except (ApiError, ClientError, SandboxNotFoundError) as error:
                    _translate_infra_error(error)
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
            try:
                chunks = [await self._retry_server_error(partial(sandbox.filesystem.read_file, name)) for name in names]
            except (ApiError, ClientError, SandboxNotFoundError, FileNotFoundError) as error:
                _translate_infra_error(error)
        finally:
            await self._remove(f"{parts}.*")
        try:
            data = base64.b64decode("".join(chunks))
        except (binascii.Error, ValueError) as exc:
            raise RuntimeRequestError(f"Could not decode {path}: {exc}") from exc
        if len(data) != int(size):
            raise RuntimeRequestError(f"Could not read {path}: got {len(data)} of {size} bytes")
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
        try:
            result: ExecResult = await self._retry_server_error(
                partial(
                    self._sandbox_exec,
                    command,
                    shell="sh",
                    cwd="/",
                    timeout_sec=_TRANSFER_TIMEOUT_S,
                    raw_errors=True,
                )
            )
            return result
        except (ApiError, ClientError, SandboxNotFoundError) as error:
            _translate_infra_error(error)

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
            raise RuntimeRequestError(
                f"Could not {action} (exit {result.return_code}): {result.stderr or result.stdout}"
            )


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
        self._use_prebuilt = False

    async def start(self, *, force_build: bool = False) -> None:
        env = self._env
        self._use_prebuilt = should_use_prebuilt_docker_image(
            env.environment_dir,
            docker_image=env.task_env_config.docker_image,
            force_build=force_build,
        )
        with env._log.span("docker_start"):
            await self._start_docker()
        await self._configure_registries()
        self._check_build(
            await self._host_exec(f"mkdir -p {self._COMPOSE_DIR} {self._ENVIRONMENT_DIR}"), "create directories"
        )
        for compose_template in (COMPOSE_PREBUILT_PATH, COMPOSE_BUILD_PATH):
            await self._stage_file_to_host(compose_template, f"{self._COMPOSE_DIR}/{compose_template.name}")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / self._KEEPALIVE_FILE
            path.write_text(json.dumps({"services": {MAIN_SERVICE_NAME: {"command": ["sh", "-c", "sleep infinity"]}}}))
            await self._stage_file_to_host(path, f"{self._COMPOSE_DIR}/{self._KEEPALIVE_FILE}")
            resources_path = write_resources_compose_file(
                Path(directory) / RESOURCES_COMPOSE_NAME,
                cpu_request=env._resource_request_value("cpu", auto_mode=ResourceMode.LIMIT),
                cpu_limit=env._resource_limit_value("cpu", auto_mode=ResourceMode.LIMIT),
                memory_request_mb=env._resource_request_value("memory", auto_mode=ResourceMode.LIMIT),
                memory_limit_mb=env._resource_limit_value("memory", auto_mode=ResourceMode.LIMIT),
            )
            await self._stage_file_to_host(resources_path, f"{self._COMPOSE_DIR}/{RESOURCES_COMPOSE_NAME}")
        if env.environment_dir.is_dir():
            await self._stage_dir_to_host(env.environment_dir, self._ENVIRONMENT_DIR)
        for source, target in zip(env.extra_docker_compose_paths, self._extra_files(), strict=True):
            await self._stage_file_to_host(source, target)
        mounts = self._mounts()
        with tempfile.TemporaryDirectory() as directory:
            path = write_mounts_compose_file(Path(directory) / self._MOUNTS_FILE, mounts)
            await self._stage_file_to_host(path, f"{self._COMPOSE_DIR}/{self._MOUNTS_FILE}")
        await self._stage_env_compose_file(self._COMPOSE_DIR)
        file_targets = env._user_file_mount_targets()
        dir_binds = [
            mount["source"] for mount in mounts if mount["type"] == "bind" and mount["source"] not in file_targets
        ]
        if binds := shlex.join(dir_binds):
            self._check_build(await self._host_exec(f"mkdir -p {binds} && chmod 777 {binds}"), "create bind mounts")
        # Upload explicit user bind mounts onto the DinD host before compose up.
        await env._upload_user_mounts()
        build_timeout = max(round(env.task_env_config.build_timeout_sec), 300)
        up_timeout = env.options.compose_up_timeout_sec or build_timeout
        with env._log.span("compose_build"):
            build_cmd = ["build", "--no-cache"] if force_build else ["build"]
            self._check_build(await self._compose_exec(build_cmd, timeout_sec=build_timeout), "build compose images")
        with env._log.span("compose_pull"):
            self._check_build(
                await self._compose_exec(
                    ["pull", "--policy", "missing", "--ignore-buildable"], timeout_sec=build_timeout
                ),
                "pull compose images",
            )
        if env._network_disabled:
            await self.apply_network_policy(env._network_policy)
        with env._log.span("compose_up"):
            self._check_build(
                await self._compose_exec(["up", "-d", "--no-build"], timeout_sec=up_timeout),
                "start compose services",
            )
        await self._wait_until(
            lambda: self._compose_exec(["exec", "-T", MAIN_SERVICE_NAME, "true"], timeout_sec=10),
            self._MAIN_WAIT_S,
            "The main compose service did not start",
            build_error=True,
        )
        if workdir := env.task_env_config.workdir:
            make = ["exec", "-T", "-u", "root", MAIN_SERVICE_NAME, "mkdir", "-p", workdir]
            env._check(await self._compose_exec(make, timeout_sec=30), "create workdir")

    @staticmethod
    def _check_build(result: ExecResult, action: str) -> None:
        if result.return_code != 0:
            raise SandboxBuildFailedError(
                f"Could not {action} (exit {result.return_code}): {result.stderr or result.stdout}"
            )

    async def _configure_registries(self) -> None:
        options = self._env.options
        if options.docker_config_path:
            config_path = Path(options.docker_config_path).expanduser()
            if not config_path.is_file():
                raise SandboxBuildFailedError(f"Docker config file not found: {config_path}")
            self._env._log.hide_secrets(_docker_config_secrets(config_path), min_chars=4)
            await self._stage_file_to_host(config_path, "/root/.docker/config.json")
        for index, (registry, raw_creds) in enumerate(options.registry_auth.items()):
            creds = _resolve_registry_creds(raw_creds)
            username, sep, password = creds.partition(":")
            if not sep or not username:
                raise SandboxBuildFailedError(
                    f"Invalid registry_auth entry for {registry!r}; expected 'username:password' or 'env:VAR_NAME'"
                )
            self._env._log.hide_secrets({f"REGISTRY_PASSWORD_{index}": password}, min_chars=4)
            result = await self._env._sandbox_exec(
                f'printf "%s" "$HARBOR_REG_PASS" | docker login {shlex.quote(registry)} '
                f"-u {shlex.quote(username)} --password-stdin",
                shell="sh",
                cwd="/",
                env={"HARBOR_REG_PASS": password},
                timeout_sec=60,
            )
            self._check_build(result, f"log in to registry {registry}")

    def _validate_no_network_services(self) -> None:
        compose_paths = [
            self._env.environment_dir / COMPOSE_FILE_NAME,
            *self._env.extra_docker_compose_paths,
        ]
        for path in compose_paths:
            if not path.is_file():
                continue
            try:
                data = yaml.safe_load(path.read_text())
            except Exception:
                continue
            services = data.get("services") if isinstance(data, dict) else None
            if not isinstance(services, dict):
                continue
            for name, svc in services.items():
                if isinstance(svc, dict) and str(svc.get("network_mode") or "").strip().lower() == "host":
                    raise ValueError(
                        f"ComputeSDK cannot enforce NO_NETWORK for Compose service {name!r} with network_mode: host"
                    )

    async def apply_network_policy(self, network_policy: NetworkPolicy) -> None:
        # Block external egress from all Docker bridge interfaces via DOCKER-USER while keeping
        # inter-service container traffic and the DinD host's own provider agent unaffected.
        if network_policy.network_mode == NetworkMode.NO_NETWORK:
            self._validate_no_network_services()
            cmd = (
                "set -e; "
                "uplink=$(ip route show default 2>/dev/null "
                "| awk '{for(i=1;i<=NF;i++) if($i==\"dev\"){print $(i+1); exit}}'); "
                "uplink6=$(ip -6 route show default 2>/dev/null "
                "| awk '{for(i=1;i<=NF;i++) if($i==\"dev\"){print $(i+1); exit}}'); "
                "(iptables -N HARBOR-EGRESS 2>/dev/null || iptables -F HARBOR-EGRESS) && "
                "iptables -A HARBOR-EGRESS -i br-+ ! -o br-+ -j DROP && "
                "iptables -A HARBOR-EGRESS -i docker0 ! -o docker0 -j DROP && "
                '(test -z "$uplink" || iptables -A HARBOR-EGRESS ! -i "$uplink" -o "$uplink" -j DROP) && '
                "(iptables -C DOCKER-USER -j HARBOR-EGRESS 2>/dev/null || iptables -I DOCKER-USER 1 -j HARBOR-EGRESS); "
                "if command -v ip6tables >/dev/null 2>&1 && ip6tables -S DOCKER-USER >/dev/null 2>&1; then "
                "(ip6tables -N HARBOR-EGRESS 2>/dev/null || ip6tables -F HARBOR-EGRESS) && "
                "ip6tables -A HARBOR-EGRESS -i br-+ ! -o br-+ -j DROP && "
                "ip6tables -A HARBOR-EGRESS -i docker0 ! -o docker0 -j DROP && "
                '(test -z "$uplink6" || ip6tables -A HARBOR-EGRESS ! -i "$uplink6" -o "$uplink6" -j DROP) && '
                "(ip6tables -C DOCKER-USER -j HARBOR-EGRESS 2>/dev/null "
                "|| ip6tables -I DOCKER-USER 1 -j HARBOR-EGRESS); "
                "fi"
            )
            result = await self._host_exec(cmd, timeout_sec=15)
            if result.return_code != 0:
                raise RuntimeRequestError(
                    f"Could not block compose egress (exit {result.return_code}): {result.stderr or result.stdout}"
                )
        elif network_policy.network_mode == NetworkMode.PUBLIC:
            cmd = (
                "set -e; "
                "while iptables -D DOCKER-USER -j HARBOR-EGRESS 2>/dev/null; do :; done; "
                "iptables -F HARBOR-EGRESS 2>/dev/null || true; "
                "if command -v ip6tables >/dev/null 2>&1; then "
                "while ip6tables -D DOCKER-USER -j HARBOR-EGRESS 2>/dev/null; do :; done; "
                "ip6tables -F HARBOR-EGRESS 2>/dev/null || true; "
                "fi"
            )
            result = await self._host_exec(cmd, timeout_sec=15)
            if result.return_code != 0:
                raise RuntimeRequestError(
                    f"Could not restore compose egress (exit {result.return_code}): {result.stderr or result.stdout}"
                )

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
        if result.return_code != 0:
            raise RuntimeRequestError(
                f"Could not start dockerd (exit {result.return_code}): {result.stderr or result.stdout}"
            )
        await self._wait_until(
            lambda: self._host_exec("docker info 2>&1 || { tail -n 20 /var/log/dockerd.log; exit 1; }", timeout_sec=15),
            self._env.options.dockerd_wait_sec,
            "The Docker daemon did not start",
            request_error=True,
        )

    @staticmethod
    async def _wait_until(
        probe: Any,
        timeout_s: float,
        message: str,
        *,
        build_error: bool = False,
        request_error: bool = False,
    ) -> None:
        deadline = asyncio.get_running_loop().time() + timeout_s
        while True:
            result = await probe()
            if result.return_code == 0:
                return
            if asyncio.get_running_loop().time() >= deadline:
                if request_error:
                    raise RuntimeRequestError(f"{message}: {result.stdout} {result.stderr}")
                exc_cls = SandboxBuildFailedError if build_error else RuntimeError
                raise exc_cls(f"{message}: {result.stdout} {result.stderr}")
            await asyncio.sleep(2)

    def _mounts(self) -> list[Any]:
        return [self_bind_mount(mount) if mount["type"] == "bind" else mount for mount in self._env._mounts]

    def _extra_files(self) -> list[str]:
        return [
            f"{self._COMPOSE_DIR}/docker-compose-extra-{index}.yaml"
            for index in range(len(self._env.extra_docker_compose_paths))
        ]

    def _compose_defines_main(self) -> bool:
        for compose_path in (self._env.environment_dir / COMPOSE_FILE_NAME, *self._env.extra_docker_compose_paths):
            if not compose_path.is_file():
                continue
            try:
                data = yaml.safe_load(compose_path.read_text())
            except Exception:
                continue
            services = data.get("services") if isinstance(data, dict) else None
            if isinstance(services, dict) and isinstance(main := services.get(MAIN_SERVICE_NAME), dict):
                if main.get("image") or main.get("build"):
                    return True
        return False

    def _compose_command(self, subcommand: list[str]) -> list[str]:
        if self._use_prebuilt:
            base_file = COMPOSE_PREBUILT_PATH.name
        elif not self._env._has_compose_files:
            base_file = COMPOSE_BUILD_PATH.name
        elif self._compose_defines_main() or not (self._env.environment_dir / DOCKERFILE_NAME).is_file():
            base_file = self._KEEPALIVE_FILE
        else:
            base_file = COMPOSE_BUILD_PATH.name
        files = [
            f"{self._COMPOSE_DIR}/{RESOURCES_COMPOSE_NAME}",
            f"{self._COMPOSE_DIR}/{base_file}",
        ]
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

    def _compose_referenced_env_vars(self) -> dict[str, str]:
        compose_paths = [
            self._env.environment_dir / COMPOSE_FILE_NAME,
            *self._env.extra_docker_compose_paths,
        ]
        var_names: set[str] = set()
        pattern = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(?::?[-+?])[^}]*)?\}|\$([A-Za-z_][A-Za-z0-9_]*)\b")

        def walk(node: Any) -> None:
            if isinstance(node, str):
                # Strip Compose's escaped `$$` literals before scanning for variable references.
                cleaned = node.replace("$$", "")
                for g1, g2 in pattern.findall(cleaned):
                    var_names.add(g1 or g2)
            elif isinstance(node, dict):
                for key, val in node.items():
                    walk(key)
                    walk(val)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        for path in compose_paths:
            if not path.is_file():
                continue
            try:
                walk(yaml.safe_load(path.read_text()))
            except Exception:
                continue
        var_names.difference_update({"COMPUTESDK_API_KEY", "COMPUTE_API_KEY"})
        found = {name: value for name in var_names if (value := os.environ.get(name)) is not None}
        if found:
            self._env._log.hide_secrets(found)
        return found

    def _compose_env(self) -> dict[str, str]:
        env = self._env
        infra = ComposeInfraEnvVars(
            main_image_name=env.task_env_config.docker_image or f"hb__{env.environment_name}",
            context_dir=self._ENVIRONMENT_DIR,
            prebuilt_image_name=env.task_env_config.docker_image if self._use_prebuilt else None,
            cpus=env._effective_cpus,
            memory=None if env._effective_memory_mb is None else f"{env._effective_memory_mb}M",
        ).to_env_dict()
        infra.update(legacy_log_mount_env_vars(self._mounts(), host_value="target"))
        # A task's Docker settings reach its container, but must not redirect this Docker CLI.
        infra.update(DOCKER_HOST="unix:///var/run/docker.sock", DOCKER_CONTEXT="default")
        user_env = {**self._compose_referenced_env_vars(), **env._startup_env()}
        merged: dict[str, str] = merge_compose_env(user_env=user_env, infra_env=infra, logger=env.logger)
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
        return await self._run(
            " ".join(parts), exec_env, timeout_sec, stream=True, uncapped=self._env.options.uncapped_output
        )

    async def main_sh(self, command: str) -> ExecResult:
        """Run a trace command as root in the main service."""
        argv = ["exec", "-T", "-u", "root", MAIN_SERVICE_NAME, "sh", "-c", command]
        return await self._compose_exec(argv, timeout_sec=30)

    async def _compose_exec(self, subcommand: list[str], timeout_sec: int | None = None) -> ExecResult:
        return await self._run(shlex.join(self._compose_command(subcommand)), {}, timeout_sec)

    async def _run(
        self,
        command: str,
        exec_env: dict[str, str],
        timeout_sec: int | None,
        *,
        stream: bool = False,
        uncapped: bool = False,
    ) -> ExecResult:
        return await self._env._sandbox_exec(
            command,
            shell="sh",
            cwd="/",
            env={**self._compose_env(), **exec_env},
            timeout_sec=timeout_sec,
            stream=stream,
            uncapped=uncapped,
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
        'elif chroot --userspec="$uid:$gid" / true 2>/dev/null; then '
        'd=$(pwd); exec chroot --userspec="$uid:$gid" / sh -c \'cd "$1" && shift && exec "$@"\' _ "$d" "$@"; '
        'else echo "cannot run as user $u: the image has no usable setpriv" >&2; exit 126; fi'
    )
