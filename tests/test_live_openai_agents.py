"""Live tests of the OpenAI Agents SDK backend through the public Runner and session APIs."""

import io
import os
import uuid
from pathlib import Path

import pytest
from conftest import requires_api_key

pytest.importorskip("agents")

from agents import RunConfig, Runner  # noqa: E402
from agents.sandbox import Manifest, SandboxAgent, SandboxRunConfig  # noqa: E402
from agents.sandbox.capabilities import Shell  # noqa: E402
from agents.sandbox.entries import File  # noqa: E402
from agents.sandbox.errors import ConfigurationError, WorkspaceReadNotFoundError  # noqa: E402
from agents.sandbox.session.sandbox_client import BaseSandboxClientOptions  # noqa: E402
from agents.testing import ScriptedModel, assistant_message, function_call  # noqa: E402

from computesdk import Compute  # noqa: E402
from computesdk.openai_agents import (  # noqa: E402
    ComputeSDKSandboxClient,
    ComputeSDKSandboxClientOptions,
    ComputeSDKSandboxSessionState,
)

BINARY = bytes(range(256)) * 4


def test_options_parse_and_register() -> None:
    options = BaseSandboxClientOptions.parse({"type": "computesdk", "provider": "e2b", "timeout_s": 120})
    assert isinstance(options, ComputeSDKSandboxClientOptions)
    assert options.create_kwargs() == {"provider": "e2b", "timeout": 120}


@requires_api_key
async def test_runner_executes_tool_in_computesdk_sandbox() -> None:
    label = f"oa-runner-{uuid.uuid4().hex[:8]}"
    model = ScriptedModel(
        [
            [function_call("exec_command", {"cmd": "cat hello.txt && uname -s"}, call_id="call_1")],
            [assistant_message("done")],
        ]
    )
    agent = SandboxAgent(
        name="ComputeSDK agent",
        model=model,
        default_manifest=Manifest(entries={"hello.txt": File(content=b"hello from manifest\n")}),
        capabilities=[Shell()],
    )
    created: list[ComputeSDKSandboxSessionState] = []

    class RecordingClient(ComputeSDKSandboxClient):
        async def create(self, **kwargs):  # type: ignore[no-untyped-def]
            session = await super().create(**kwargs)
            created.append(session.state)  # type: ignore[arg-type]
            return session

    client = RecordingClient()
    result = await Runner.run(
        agent,
        "show hello.txt",
        run_config=RunConfig(
            sandbox=SandboxRunConfig(client=client, options=ComputeSDKSandboxClientOptions(label=label, timeout_s=600))
        ),
    )
    assert result.final_output == "done"
    tool_output = str(model.calls[1].input)
    assert "hello from manifest" in tool_output
    assert "Linux" in tool_output

    assert len(created) == 1, "the runner should create exactly one sandbox"
    async with Compute() as compute:
        sandbox = await compute.sandbox.get(created[0].sandbox_id)
        assert sandbox.info.label == label
        assert sandbox.info.status == "destroyed", "the runner-owned sandbox should be destroyed after the run"


@requires_api_key
async def test_session_files_snapshot_and_resume() -> None:
    client = ComputeSDKSandboxClient()
    options = ComputeSDKSandboxClientOptions(timeout_s=600, env={"GREETING": "hi"})
    session = await client.create(manifest=Manifest(root="/workspace"), options=options)
    replacement = None
    try:
        await session.start()
        first_id = session.state.sandbox_id
        assert first_id

        echoed = await session.exec("echo $GREETING && pwd")
        assert echoed.stdout.decode() == "hi\n/workspace\n"

        await session.write(Path("bin/blob.dat"), io.BytesIO(BINARY))
        assert (await session.read(Path("bin/blob.dat"))).read() == BINARY
        large = os.urandom(10 * 1024 * 1024)
        await session.write(Path("bin/large.dat"), io.BytesIO(large))
        assert (await session.read(Path("bin/large.dat"))).read() == large
        await session.write(Path("empty.txt"), io.BytesIO(b""))
        assert (await session.read(Path("empty.txt"))).read() == b""
        with pytest.raises(WorkspaceReadNotFoundError):
            await session.read(Path("missing.txt"))
        with pytest.raises(ConfigurationError):
            await session.exec("id", user="root")

        archive = (await session.persist_workspace()).read()
        payload = client.serialize_session_state(session.state)

        reattached = await client.resume(client.deserialize_session_state(dict(payload)))
        assert reattached.state.sandbox_id == first_id, "resume should reattach to a running sandbox"

        await client.delete(session)
        await client.delete(session)

        # Deleting a resumed, already-destroyed session must not create a sandbox (Temporal does this).
        orphan = await client.resume(client.deserialize_session_state(dict(payload)))
        await client.delete(orphan)
        assert orphan.state.sandbox_id == ""

        restored_state = client.deserialize_session_state(dict(payload))
        assert isinstance(restored_state, ComputeSDKSandboxSessionState)
        replacement = await client.resume(restored_state)
        assert replacement.state.sandbox_id == "", "a destroyed sandbox should be replaced on first use"
        await replacement.hydrate_workspace(io.BytesIO(archive))
        assert replacement.state.sandbox_id not in ("", first_id)
        assert (await replacement.read(Path("bin/blob.dat"))).read() == BINARY
        assert (await replacement.exec("echo $GREETING")).stdout.decode() == "hi\n"
    finally:
        await client.delete(session)
        if replacement is not None:
            await client.delete(replacement)
