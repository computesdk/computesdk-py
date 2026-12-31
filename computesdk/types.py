"""Typed views of platform API responses. ``raw`` keeps the full response."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

SandboxSize = Literal["small", "medium", "large", "xlarge", "2xlarge", "3xlarge"]


@dataclass(frozen=True)
class SandboxInfo:
    id: str
    status: str
    provider: str | None
    provider_sandbox_id: str | None
    label: str | None
    image: str | None
    created_at: str | None
    timeout_ms: int | None
    cost_usd: float | None
    raw: dict[str, Any] = field(repr=False, compare=False)

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> SandboxInfo:
        cost = data.get("cost") or {}
        return cls(
            id=data["id"],
            status=data.get("status", "unknown"),
            provider=data.get("provider"),
            provider_sandbox_id=data.get("providerSandboxId"),
            label=data.get("label"),
            image=data.get("image"),
            created_at=data.get("createdAt"),
            timeout_ms=data.get("timeoutMs"),
            cost_usd=cost.get("costUsd") if isinstance(cost, dict) else None,
            raw=data,
        )


@dataclass(frozen=True)
class CommandResult:
    stdout: str
    stderr: str
    exit_code: int
    duration_ms: int
    command_id: str | None = None
    timed_out: bool = False
    truncated: bool = False
    """The platform kept only the end of stdout or stderr."""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> CommandResult:
        return cls(
            stdout=data.get("stdout") or "",
            stderr=data.get("stderr") or "",
            exit_code=int(data.get("exitCode", -1)),
            duration_ms=int(data.get("durationMs") or 0),
            command_id=data.get("commandId"),
            timed_out=bool(data.get("timedOut")),
            truncated=bool(data.get("truncated")),
        )


@dataclass(frozen=True)
class FileEntry:
    name: str
    type: Literal["file", "directory"] | str
    size: int | None = None
    modified: str | None = None

    @property
    def is_dir(self) -> bool:
        return self.type == "directory"

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> FileEntry:
        return cls(
            name=data["name"], type=data.get("type", "file"), size=data.get("size"), modified=data.get("modified")
        )


@dataclass(frozen=True)
class ProcessInfo:
    """A background process. ``id`` is the platform's job id, used by every process route."""

    id: str
    command: str
    status: str
    pid: int | None
    exit_code: int | None
    stdout: str | None
    stderr: str | None
    raw: dict[str, Any] = field(repr=False, compare=False)

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> ProcessInfo:
        return cls(
            id=data.get("jobId") or data["id"],
            command=data.get("command", ""),
            status=data.get("status", "unknown"),
            pid=data.get("pid"),
            exit_code=data.get("exitCode"),
            stdout=data.get("stdout"),
            stderr=data.get("stderr"),
            raw=data,
        )
