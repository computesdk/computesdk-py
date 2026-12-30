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
import os
import shlex
import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path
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
from .exceptions import ApiError, ClientError, SandboxNotFoundError
from .harbor_watch import EventLog
from .sandbox import COMMAND_LENGTH_LIMIT_BYTES, COMMAND_TIMEOUT_LIMIT_S, Sandbox

_B64_CHUNK_CHARS = 4 * 1024 * 1024
_TRANSFER_TIMEOUT_S = 600
# Leaves room for the `bash -c '...'` wrapper around a command.
_INLINE_COMMAND_LIMIT_BYTES = COMMAND_LENGTH_LIMIT_BYTES - 1024
_PENDING_CREATE_WAIT_S = 400
_POLL_S = 45
_POLL_OUTAGE_S = 600
_TIMEOUT_EXIT_CODE = 124
_WATCH_CHUNK_BYTES = 512 * 1024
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
        default=36_000, gt=0, description="Sandbox lifetime. A leaked sandbox is destroyed by the platform after this."
    )
    dind_image: str = Field(default="docker:28.3.3-dind", description="Image that hosts Docker Compose tasks.")
    watch_interval_sec: float = Field(
        default=15, ge=0, description="Seconds between resource samples and live file copies; 0 turns both off."
    )
    watch_files: list[str] = Field(
        default=["/logs/agent/*", "/logs/verifier/*", "/installed-agent/codex-home/sessions/*/*/*/*.jsonl"],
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
        return EnvironmentResourceCapabilities(cpu_limit=True, memory_limit=True)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._compute: Compute | None = None
        self._sandbox: Sandbox | None = None
        self._creating: asyncio.Task[Sandbox] | None = None
        self._compose = _Compose(self) if self._uses_compose else None
        self._log = EventLog(self.trial_paths.trial_dir, self.session_id)
        self._log.hide_secrets(self._startup_env())
        self._watching: asyncio.Task[None] | None = None
        self._watched: dict[str, int] = {}
        self._image_workdir = parse_dockerfile_workdir(self.environment_dir / DOCKERFILE_NAME)

    @staticmethod
    def type() -> str:
        return "computesdk"

    @property
    def capabilities(self) -> EnvironmentCapabilities:
        return EnvironmentCapabilities(docker_compose=True)

    @property
    def _uses_compose(self) -> bool:
        return (self.environment_dir / COMPOSE_FILE_NAME).is_file() or bool(self.extra_docker_compose_paths)

    def _validate_definition(self) -> None:
        require_agent_environment_definition(
            self.environment_dir,
            docker_image=self.task_env_config.docker_image,
            extra_docker_compose_paths=self.extra_docker_compose_paths,
        )
        if not self.task_env_config.docker_image:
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
        self._creating = asyncio.create_task(self._create_sandbox())
        self._sandbox = await asyncio.shield(self._creating)
        self._creating = None
        self.logger.debug(f"ComputeSDK sandbox {self._sandbox.id} is running on {self._sandbox.provider}")
        try:
            if self.options.watch_interval_sec:
                self._watching = asyncio.create_task(self._watch())
            if self._compose is not None:
                await self._compose.start()
                return
            if workdir := self.task_env_config.workdir:
                self._check(await self.exec(f"mkdir -p {shlex.quote(workdir)}", cwd="/", user="root"), "create workdir")
            await self.ensure_dirs(self._mount_targets(writable_only=True))
            await self._upload_environment_dir_after_start()
        except BaseException:
            await self.stop(delete=True)
            raise

    async def _create_sandbox(self) -> Sandbox:
        self._compute = Compute()
        options = self.options
        providers = options.compose_provider_order if self._compose is not None else options.provider_order
        last_error: Exception | None = None
        for provider in providers:
            request: dict[str, Any] = {
                "provider": provider,
                "image": options.dind_image if self._compose is not None else self.task_env_config.docker_image,
                "cpus": self._effective_cpus,
                "memory_mb": self._effective_memory_mb,
                "disk_mb": self._effective_storage_mb,
                "timeout": options.sandbox_timeout_sec,
                "label": f"{options.label_prefix}:{self.session_id}",
            }
            try:
                with self._log.span("create", **request):
                    sandbox = await self._compute.sandbox.create(credential_source=options.credential_source, **request)
                rate = ((sandbox.info.raw.get("placement") or {}).get("rateUsd") or {}).get("perSecond")
                self._log.event(
                    "sandbox_created", sandbox_id=sandbox.id, provider=sandbox.provider, usd_per_second=rate
                )
                return sandbox
            except (ApiError, ClientError) as error:
                # An unknown outcome may have left a sandbox behind; booting another would double it.
                if isinstance(error, ClientError) and error.code != "create_failed":
                    raise
                self.logger.warning(f"ComputeSDK could not create a sandbox on {provider}: {error}")
                last_error = error
        raise RuntimeError(f"No provider in {providers} could create the sandbox: {last_error}") from last_error

    async def stop(self, delete: bool) -> None:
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
            await self._watch_once()
        sandbox, self._sandbox = self._sandbox, None
        try:
            if sandbox is not None and delete:
                await self._destroy(sandbox)
            elif sandbox is not None:
                self.logger.info(f"Leaving ComputeSDK sandbox {sandbox.id} running")
        finally:
            compute, self._compute = self._compute, None
            if compute is not None:
                await compute.aclose()

    async def _destroy(self, sandbox: Sandbox) -> None:
        status, cost, failure = None, None, None
        for attempt in range(3):
            try:
                await sandbox.destroy()
                info = await sandbox.refresh()
                status, cost = info.status, info.cost_usd
            except SandboxNotFoundError:
                status = "destroyed"
            except Exception as error:
                failure = error
            if status == "destroyed":
                break
            await asyncio.sleep(2 * (attempt + 1))
        confirmed = status == "destroyed"
        self._log.event("sandbox_destroyed", sandbox_id=sandbox.id, confirmed=confirmed, status=status, cost_usd=cost)
        if not confirmed:
            self.logger.error(
                f"Could not confirm that ComputeSDK sandbox {sandbox.id} is destroyed: {failure or status}"
            )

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
            seen = self._watched.get(path, 0)
            target = root / path.lstrip("/")
            if ".." in target.parts:
                continue
            if size < seen:  # rewritten from the start
                seen = 0
                target.unlink(missing_ok=True)
            while seen < size:
                part = await self._container_sh(
                    f"tail -c +{seen + 1} {shlex.quote(path)} | head -c {_WATCH_CHUNK_BYTES} | base64"
                )
                data = base64.b64decode(part.stdout or "")
                if not data:
                    break
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("ab") as file:
                    file.write(data)
                seen += len(data)
            self._watched[path] = seen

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
        cwd = effective_exec_cwd(cwd, self.task_env_config.workdir, self._image_workdir)
        with self._exec_span(command, cwd=cwd, env=env, timeout_sec=timeout_sec, user=user) as span:
            result = await self._sandbox_exec(
                command, shell="bash", cwd=cwd, env=env, timeout_sec=timeout_sec, user=user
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
    ) -> ExecResult:
        """Run ``command`` in the sandbox itself, which for compose tasks is the Docker host."""
        sandbox = self._require_sandbox()
        script = None
        if len(shlex.quote(shlex.quote(command)).encode()) > _INLINE_COMMAND_LIMIT_BYTES:
            script = _scratch_path()
            await sandbox.filesystem.write_file(script, command)
            command = f"{shell} {script}"
        else:
            command = f"{shell} -c {shlex.quote(command)}"
        if user is not None and str(user) not in ("root", "0"):
            name = f'"$(getent passwd {user} | cut -d: -f1)"' if str(user).isdigit() else shlex.quote(str(user))
            command = f"su {name} -s /bin/bash -c {shlex.quote(command)}"
        # Harbor means "no limit" by no timeout, so the sandbox lifetime is the only bound.
        timeout = float(timeout_sec) if timeout_sec else float(self.options.sandbox_timeout_sec)
        try:
            if timeout > COMMAND_TIMEOUT_LIMIT_S:
                return await self._run_detached(command, cwd=cwd, env=env, timeout=timeout)
            result = await sandbox.run_command(command, cwd=cwd, env=env, timeout=timeout)
        finally:
            if script is not None:
                await self._remove(script)
        return ExecResult(stdout=result.stdout, stderr=result.stderr, return_code=result.exit_code)

    async def _run_detached(
        self, command: str, *, cwd: str | None, env: Mapping[str, str] | None, timeout: float
    ) -> ExecResult:
        """Run a command longer than the platform's limit in the background and poll for its exit.

        The platform's tracked processes need glibc, which the Docker host image lacks, and there the
        SDK would cap the command at the limit. Polling also lets an hours-long agent run outlive a
        dropped request.
        """
        sandbox = self._require_sandbox()
        run = _scratch_path()
        wrapped = f"{command} >{run}.out 2>{run}.err; echo $? >{run}.tmp; mv {run}.tmp {run}.exit"
        launch = f"setsid sh -c {shlex.quote(wrapped)} </dev/null >/dev/null 2>&1 & echo $! >{run}.pid"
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
                except (ApiError, ClientError) as error:
                    transient = error.retryable if isinstance(error, ApiError) else error.code == "network_error"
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
                await self._kill_detached(run)
            stdout = (await self._read_bytes(f"{run}.out")).decode(errors="replace")
            stderr = (await self._read_bytes(f"{run}.err")).decode(errors="replace")
            return ExecResult(stdout=stdout, stderr=stderr, return_code=exit_code)
        except BaseException:
            if not finished:
                await self._kill_detached(run)
            raise
        finally:
            await self._remove(f"{run}.*")

    async def _kill_detached(self, run: str) -> None:
        """Kill a detached command's process group; ``setsid`` made its pid the group id."""
        try:
            await self._require_sandbox().run_command(f"kill -9 -- -$(cat {run}.pid)", timeout=30)
        except Exception as error:
            self.logger.debug(f"Could not stop a detached command: {error}")

    # -- transfers --

    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        with self._log.span("upload_file", source=str(source_path), target=target_path):
            if self._compose is not None:
                await self._compose.upload_file(source_path, target_path)
            else:
                await self._put_file(source_path, target_path)

    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> None:
        with self._log.span("upload_dir", source=str(source_dir), target=target_dir):
            if self._compose is not None:
                await self._compose.upload_dir(source_dir, target_dir)
            else:
                await self._put_dir(source_dir, target_dir)

    async def download_file(self, source_path: str, target_path: Path | str) -> None:
        with self._log.span("download_file", source=source_path, target=str(target_path)):
            if self._compose is not None:
                await self._compose.download_file(source_path, target_path)
            else:
                await self._get_file(source_path, target_path)

    async def download_dir(self, source_dir: str, target_dir: Path | str) -> None:
        with self._log.span("download_dir", source=source_dir, target=str(target_dir)):
            if self._compose is not None:
                await self._compose.download_dir(source_dir, target_dir)
            else:
                await self._get_dir(source_dir, target_dir)

    async def _put_file(self, source_path: Path | str, target_path: str) -> None:
        await self._write_bytes(await asyncio.to_thread(Path(source_path).read_bytes), target_path)

    async def _put_dir(self, source_dir: Path | str, target_dir: str) -> None:
        archive = _scratch_path()
        buffer = await asyncio.to_thread(pack_dir_to_bytes, source_dir, compress=True)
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
                await sandbox.filesystem.write_file(f"{parts}.{index:06d}", encoded[start : start + _B64_CHUNK_CHARS])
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
                f'wc -c < {source} && for part in {parts}.*; do [ -e "$part" ] && echo "$part"; done; true'
            )
            self._check(result, f"read {path}")
            size, *names = (result.stdout or "").split()
            chunks = [await sandbox.filesystem.read_file(name) for name in names]
        finally:
            await self._remove(f"{parts}.*")
        data = base64.b64decode("".join(chunks))
        if len(data) != int(size):
            raise RuntimeError(f"Could not read {path}: got {len(data)} of {size} bytes")
        return data

    async def _transfer_exec(self, command: str) -> ExecResult:
        return await self._sandbox_exec(command, shell="sh", cwd="/", timeout_sec=_TRANSFER_TIMEOUT_S)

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
    _EXEC_ENV_PREFIX = "HARBOR_EXEC_ENV_"
    _EXEC_ID_VAR = "HARBOR_EXEC_ID"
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
        files = [f"{self._COMPOSE_DIR}/{COMPOSE_PREBUILT_PATH.name}", f"{self._COMPOSE_DIR}/{self._MOUNTS_FILE}"]
        if (self._env.environment_dir / COMPOSE_FILE_NAME).is_file():
            files.append(f"{self._ENVIRONMENT_DIR}/{COMPOSE_FILE_NAME}")
        files += [*self._extra_files(), f"{self._COMPOSE_DIR}/{ENV_COMPOSE_NAME}"]
        flags = [arg for path in files for arg in ("-f", path)]
        return [
            "docker", "compose", "-p", "harbor", "--project-directory", self._ENVIRONMENT_DIR, *flags, *subcommand,
        ]  # fmt: skip

    def _compose_env(self) -> dict[str, str]:
        env = self._env
        infra = ComposeInfraEnvVars(
            main_image_name="harbor-main",
            context_dir=self._ENVIRONMENT_DIR,
            prebuilt_image_name=env.task_env_config.docker_image,
        ).to_env_dict()
        infra.update(legacy_log_mount_env_vars(self._mounts(), host_value="target"))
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
        if timeout_sec:
            # Killing the Docker CLI leaves the process running in the container, so the deadline
            # applies inside the container first.
            argv = ["timeout", "-k", "5", str(timeout_sec), *argv]
            timeout_sec += 15
        with self._env._exec_span(
            command, service=service, cwd=cwd, env=env, timeout_sec=timeout_sec, user=user
        ) as span:
            result = await self._exec_in(service, argv, flags, exec_env, timeout_sec)
            span.update(exit_code=result.return_code, stdout=result.stdout, stderr=result.stderr)
        return result

    async def _exec_in(
        self, service: str, argv: list[str], flags: list[str], exec_env: dict[str, str], timeout_sec: int | None
    ) -> ExecResult:
        marker = uuid.uuid4().hex
        flags.append(f"-e {self._EXEC_ID_VAR}={marker}")
        parts = [shlex.join(self._compose_command(["exec", "-T"])), *flags, shlex.join([service, *argv])]
        try:
            return await self._run(" ".join(parts), exec_env, timeout_sec)
        except BaseException:
            await self._kill_exec(marker)
            raise

    async def main_sh(self, command: str) -> ExecResult:
        """Run a trace command as root in the main service."""
        argv = ["exec", "-T", "-u", "root", MAIN_SERVICE_NAME, "sh", "-c", command]
        return await self._compose_exec(argv, timeout_sec=30)

    async def _kill_exec(self, marker: str) -> None:
        """Kill what an interrupted exec left running in its container, found by inherited env."""
        try:
            await self._host_exec(
                f"for env in $(grep -l {self._EXEC_ID_VAR}={marker} /proc/[0-9]*/environ 2>/dev/null); do "
                'pid=${env#/proc/}; kill -9 "${pid%/environ}"; done; true',
                timeout_sec=30,
            )
        except Exception as error:
            self._env.logger.debug(f"Could not stop an interrupted compose command: {error}")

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
