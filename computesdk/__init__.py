"""ComputeSDK: run code in cloud sandboxes on any provider through one API.

    from computesdk import compute

    sandbox = await compute.sandbox.create()
    result = await sandbox.run_command("echo hello")
    await sandbox.destroy()

The OpenAI Agents SDK integration lives in ``computesdk.openai_agents``
(``pip install "computesdk[openai-agents]"``).
"""

from ._client import DEFAULT_BASE_URL
from ._version import __version__
from .compute import Compute, SandboxManager, compute
from .exceptions import ApiError, ClientError, CommandTimeoutError, ComputeError, SandboxNotFoundError
from .sandbox import FileSystem, Sandbox
from .types import CommandResult, FileEntry, ProcessInfo, SandboxInfo, SandboxSize

__all__ = [
    "DEFAULT_BASE_URL",
    "ApiError",
    "ClientError",
    "CommandResult",
    "CommandTimeoutError",
    "Compute",
    "ComputeError",
    "FileEntry",
    "FileSystem",
    "ProcessInfo",
    "Sandbox",
    "SandboxInfo",
    "SandboxManager",
    "SandboxNotFoundError",
    "SandboxSize",
    "__version__",
    "compute",
]
