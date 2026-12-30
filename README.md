# ComputeSDK Python

Python client for [ComputeSDK](https://platform.computesdk.com): create cloud sandboxes on any supported provider (E2B, Modal, Daytona, Vercel, Superserve and more) through one API and one API key, then run commands, move files, start background processes and get preview URLs.

Version 0.2 is a rewrite on the platform API (`https://platform.computesdk.com/api/v1/sandboxes`). It replaces 0.1, which used the retired `gateway.computesdk.com`.

## Install

```bash
pip install computesdk                    # the client
pip install "computesdk[openai-agents]"   # plus the OpenAI Agents SDK sandbox backend
pip install "computesdk[deepagents]"      # plus the Deep Agents (LangChain) sandbox backend, Python 3.11+
pip install "computesdk[harbor]"          # plus the Harbor (Terminal-Bench) environment, Python 3.12+
```

Requires Python 3.10+. Create an API key at https://platform.computesdk.com and export it:

```bash
export COMPUTESDK_API_KEY=...
```

## Quick start

```python
import asyncio
from computesdk import compute

async def main():
    sandbox = await compute.sandbox.create()          # the platform picks a provider
    try:
        result = await sandbox.run_command("echo hello && uname -a")
        print(result.stdout, result.exit_code)

        await sandbox.filesystem.write_file("/tmp/app.py", "print('hi')")
        print((await sandbox.run_command("python3 /tmp/app.py")).stdout)
    finally:
        await sandbox.destroy()

asyncio.run(main())
```

## Choosing where the sandbox runs

```python
await compute.sandbox.create(provider="e2b")                     # pin one provider
await compute.sandbox.create(provider_order=["modal", "daytona"]) # ordered fallbacks
await compute.sandbox.create(size="large")                       # small … 3xlarge
await compute.sandbox.create(cpus=2, memory_mb=4096, image="python:3.12", timeout=1800, label="ci")
```

`timeout` is the sandbox lifetime in seconds. `env={...}` is applied to every command. Create is idempotent: a network failure or server error replays the same request instead of booting a second sandbox.

## Sandbox API

| Call | What it does |
| --- | --- |
| `run_command(cmd, cwd=, env=, timeout=)` | Run a shell command and return `stdout`, `stderr`, `exit_code`. Timeouts above 790 s use a tracked process automatically; on images that can't run one (bare Alpine without Node.js), the command runs once with a 790 s timeout and a warning is logged. A non-zero exit is returned, not raised. |
| `run_command(..., on_stdout=, on_stderr=)` | Same, streaming output to callbacks as it arrives. |
| `start_process(cmd)` / `wait_process(id)` / `kill_process(id)` | Background processes for servers and long jobs. |
| `filesystem.read_file / write_file / mkdir / readdir / exists / remove` | Text file operations on absolute paths. |
| `get_url(port)` | Preview URL for a port. |
| `refresh()` / `destroy()` | Re-read status; destroy (repeat calls are no-ops). |
| `extend(timeout)` | Set the lifetime, in seconds since creation, on providers that can extend a running sandbox. |

`compute.sandbox.get(id)`, `compute.sandbox.list()` and `compute.sandbox.destroy(id)` manage existing sandboxes. Errors are `ApiError` (with `status`, `code`, `retryable`), `SandboxNotFoundError`, `ClientError` and `CommandTimeoutError`, all subclasses of `ComputeError`.

The sandbox keeps only a tail of tracked command output. If a burst exceeds that tail between polls, callbacks receive the available output and the SDK logs how many bytes were missed.

## Configuration

| Setting | Argument | Environment |
| --- | --- | --- |
| API key | `Compute(api_key=...)` | `COMPUTESDK_API_KEY` (also `COMPUTE_API_KEY`) |
| Org (OAuth tokens with several orgs) | `Compute(org=...)` | `COMPUTESDK_ORG` |
| API URL | `Compute(base_url=...)` | `COMPUTESDK_BASE_URL` |

The client only sends the key to `computesdk.com` hosts over HTTPS (or to localhost). Pass `allow_untrusted_host=True` to use another host.

## OpenAI Agents SDK

`computesdk.openai_agents` is a sandbox backend for the [OpenAI Agents SDK](https://openai.github.io/openai-agents-python/sandbox/custom-providers/). Pass it as the sandbox client, and the agent's shell, file and workspace tools run in a ComputeSDK sandbox on whichever provider you choose:

```python
from agents import RunConfig, Runner
from agents.sandbox import Manifest, SandboxAgent, SandboxRunConfig
from agents.sandbox.capabilities import Shell
from computesdk.openai_agents import ComputeSDKSandboxClient, ComputeSDKSandboxClientOptions

agent = SandboxAgent(
    name="Coder",
    instructions="Use the shell to answer.",
    default_manifest=Manifest(),
    capabilities=[Shell()],
)

result = await Runner.run(
    agent,
    "What Python version is installed?",
    run_config=RunConfig(
        sandbox=SandboxRunConfig(
            client=ComputeSDKSandboxClient(),
            options=ComputeSDKSandboxClientOptions(provider="e2b", timeout_s=900),
        )
    ),
)
```

`ComputeSDKSandboxClientOptions` takes the same placement fields as `create()` (`provider`, `provider_order`, `size`, `cpus`, `memory_mb`, `disk_mb`, `image`, `timeout_s`, `label`, `env`, ...). The API key stays on the client and is never written to serialized session state.

Behavior:

- The workspace root defaults to `/workspace`.
- The runner destroys the sandbox it created when the run ends.
- `resume()` reattaches to the saved sandbox if it is still running, otherwise creates a replacement that the SDK hydrates from the workspace snapshot.
- Workspace snapshots are tar archives of the workspace.
- Not supported: PTY sessions, `user=` (sandbox-local users), and mounts that need provider-native support.

### Temporal

The backend works with [Temporal's OpenAI Agents integration](https://docs.temporal.io/develop/python/integrations/openai-agents) (`temporalio-openai-agents`), which runs each sandbox operation as an activity. Register the client on the worker with `SandboxClientProvider` and name it from the workflow:

```python
from temporalio.openai_agents import OpenAIAgentsPlugin, SandboxClientProvider
from computesdk.openai_agents import ComputeSDKSandboxClient

plugin = OpenAIAgentsPlugin(
    sandbox_clients=[SandboxClientProvider("computesdk", ComputeSDKSandboxClient())],
)
```

```python
# In the workflow
from temporalio.openai_agents.workflow import temporal_sandbox_client

run_config = RunConfig(
    sandbox=SandboxRunConfig(
        client=temporal_sandbox_client("computesdk"),
        options=ComputeSDKSandboxClientOptions(timeout_s=900),
    )
)
```

Session state is serialized into workflow history, so a worker restart mid-run reattaches to the same sandbox if it is still running (otherwise a replacement is created and hydrated from the workspace snapshot). Note that `resume()` creates the replacement eagerly, so Temporal's post-shutdown `sandbox_client_delete` briefly creates and then destroys an extra sandbox per run. Import `computesdk.openai_agents` inside `workflow.unsafe.imports_passed_through()`.

## Deep Agents (LangChain)

`computesdk.deepagents.ComputeSDKSandbox` is a Deep Agents sandbox backend (`BaseSandbox`), so the agent's shell and filesystem tools run in a ComputeSDK sandbox:

```python
from deepagents import create_deep_agent
from computesdk.deepagents import ComputeSDKSandbox

with ComputeSDKSandbox.create(provider="e2b", timeout=900) as backend:
    agent = create_deep_agent(model="anthropic:claude-sonnet-5-5", backend=backend)
    agent.invoke({"messages": [{"role": "user", "content": "Write and run a script that prints the kernel version"}]})
```

`create()` takes the same arguments as `compute.sandbox.create()` and destroys the sandbox when the `with` block exits; `attach(sandbox_id)` wraps an existing sandbox and leaves it running. Both the sync and async (`aexecute`, `aupload_files`, ...) methods are supported. Pass a longer `timeout` in seconds for long commands; the sandbox's own lifetime still applies.

## Harbor (Terminal-Bench)

`computesdk.harbor.ComputeSDKEnvironment` (beta) is a [Harbor](https://www.harborframework.com) environment, so Harbor trials run in ComputeSDK sandboxes:

```bash
harbor run -d terminal-bench/terminal-bench@v4.1.0 -a codex -m openai/gpt-6-luna \
    -e computesdk.harbor:ComputeSDKEnvironment --ek provider_order=daytona,modal
```

It needs your own provider key (BYOK) connected to ComputeSDK, because managed accounts refuse custom images and raw resource sizes. `daytona`, `daytona-v0`, `modal`, `microsandbox` and `promigence` each passed one graded Terminal-Bench task; no other provider has passed it yet.

Each sandbox boots the task's prebuilt `docker_image` on that account, trying `provider_order` in turn; single-container tasks without one are rejected, and compose files must name an image for every service. Docker Compose tasks run in a Docker-in-Docker sandbox on `compose_provider_order` (default `daytona`; Modal can't run it yet). A single-container image whose Dockerfile sets a non-root `USER` skips Daytona, which gives no root access there; commands still run as that user. Other `--ek` options: `sandbox_timeout_sec` (default 36000), `lease_sec`, `label_prefix`, `credential_source` and `dind_image`. Single-container tasks can run without network access, though a root process that sets out to escape that can; network allowlists, Compose tasks without network, GPUs and SSH aren't supported.

If the machine running Harbor dies, its sandboxes end by themselves about `lease_sec` (default 900) after its last renewal. On Daytona the sandbox gets a short lifetime that the adapter keeps extending (a new sandbox starts with about 7 minutes more). Modal can't extend one, so there, and on any other provider for now, a small process inside the sandbox ends it instead; the platform may list it as running until `sandbox_timeout_sec`. A run also loses its sandboxes if it can't reach the platform for that long.

Every trial keeps a trace in `<trial>/computesdk/`: `events.jsonl` has each sandbox create and destroy, command, transfer and resource sample (known secret values are removed), and `live/` has the agent's and grader's files, copied while they grow; the last few seconds may be missing there, but Harbor's own copy under `<trial>/agent` is complete. Follow a job's stages, tokens and spend with:

```bash
python -m computesdk.harbor_watch jobs/<job> --budget 5 --stop-pid <harbor pid>   # stops the job at 90% of the budget
```

## Development

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev,openai-agents,deepagents,harbor]" langchain-tests
.venv/bin/ruff check computesdk tests && .venv/bin/mypy computesdk
COMPUTESDK_API_KEY=... .venv/bin/pytest   # live tests create and destroy real sandboxes
```

## Releasing

Bump `version` in `pyproject.toml`, merge, then publish a GitHub release tagged `v<version>` (for example `v0.2.0`). The [release workflow](.github/workflows/release.yml) checks that the tag matches the version, builds the sdist and wheel, and uploads them to PyPI through trusted publishing.

## License

MIT
