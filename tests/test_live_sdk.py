"""Live tests against platform.computesdk.com. Each test creates and destroys real sandboxes."""

import uuid

import pytest
from conftest import requires_api_key

from computesdk import ClientError, Compute, SandboxNotFoundError

pytestmark = requires_api_key


async def test_sandbox_lifecycle() -> None:
    async with Compute() as compute:
        sandbox = await compute.sandbox.create(
            provider="superserve", timeout=600, label=f"py-sdk-test-{uuid.uuid4().hex[:8]}"
        )
        try:
            assert sandbox.info.status == "running"
            assert sandbox.provider == "superserve"

            result = await sandbox.run_command("echo out; echo err >&2; exit 3")
            assert (result.stdout, result.stderr, result.exit_code) == ("out\n", "err\n", 3)

            chunks: list[str] = []
            streamed = await sandbox.run_command("for i in 1 2 3; do echo $i; done", on_stdout=chunks.append)
            assert "".join(chunks) == streamed.stdout == "1\n2\n3\n"

            env = await sandbox.run_command("echo $FOO; pwd", env={"FOO": "bar"}, cwd="/tmp")
            assert env.stdout == "bar\n/tmp\n"

            fs = sandbox.filesystem
            await fs.mkdir("/tmp/pysdk")
            await fs.write_file("/tmp/pysdk/a.txt", "héllo\n")
            assert await fs.read_file("/tmp/pysdk/a.txt") == "héllo\n"
            assert [entry.name for entry in await fs.readdir("/tmp/pysdk")] == ["a.txt"]
            await fs.remove("/tmp/pysdk/a.txt")
            assert not await fs.exists("/tmp/pysdk/a.txt")
            with pytest.raises(FileNotFoundError):
                await fs.read_file("/tmp/pysdk/a.txt")

            process = await sandbox.start_process("sleep 1; echo done")
            finished = await sandbox.wait_process(process.id, timeout=30)
            assert (finished.status, finished.exit_code, finished.stdout) == ("exited", 0, "done\n")

            assert sandbox.id in {info.id for info in await compute.sandbox.list()}
            attached = await compute.sandbox.get(sandbox.id)
            assert (await attached.run_command("echo attached")).stdout == "attached\n"
        finally:
            await sandbox.destroy()
        await sandbox.destroy()
        assert (await sandbox.refresh()).status == "destroyed"

        with pytest.raises(SandboxNotFoundError):
            await compute.sandbox.get(str(uuid.uuid4()))


async def test_bad_api_key_is_rejected() -> None:
    async with Compute(api_key="csk_invalid") as compute:
        with pytest.raises(Exception) as info:
            await compute.sandbox.list()
        assert getattr(info.value, "status", None) == 401


def test_untrusted_host_is_refused() -> None:
    compute = Compute(api_key="x", base_url="https://example.com")
    with pytest.raises(ClientError) as info:
        compute.sandbox._compute._client  # noqa: B018
    assert info.value.code == "untrusted_host"
