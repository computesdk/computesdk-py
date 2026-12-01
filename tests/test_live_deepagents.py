from __future__ import annotations

import os
import sys
from collections.abc import Iterator

import pytest

if sys.version_info < (3, 11):
    pytest.skip("Deep Agents requires Python 3.11+", allow_module_level=True)
pytest.importorskip("deepagents")
pytest.importorskip("langchain_tests")
if not (os.environ.get("COMPUTESDK_API_KEY") or os.environ.get("COMPUTE_API_KEY")):
    pytest.skip("set COMPUTESDK_API_KEY to run live platform tests", allow_module_level=True)

from deepagents.backends.protocol import SandboxBackendProtocol  # noqa: E402
from langchain_tests.integration_tests import SandboxIntegrationTests  # noqa: E402

from computesdk.deepagents import ComputeSDKSandbox  # noqa: E402

# langchain-tests 1.2.0 expects relative glob paths and no-overwrite writes, which deepagents'
# own BaseSandbox (0.7.x) does not do; a bare local BaseSandbox fails these tests the same way.
_UPSTREAM_MISMATCH = pytest.mark.xfail(
    strict=True, reason="langchain-tests 1.2.0 vs deepagents BaseSandbox glob/write semantics"
)

# Some provider images ship only python3; the standard suite calls `python`.
_PYTHON_SHIM = (
    'command -v python >/dev/null || { p="$(command -v python3)"; '
    'sudo -n ln -sf "$p" /usr/local/bin/python 2>/dev/null || ln -sf "$p" /usr/local/bin/python; }'
)


@pytest.mark.filterwarnings("ignore::pytest.PytestRemovedIn10Warning")
class TestComputeSDKSandboxStandard(SandboxIntegrationTests):
    @pytest.fixture(scope="class")
    def sandbox(self) -> Iterator[SandboxBackendProtocol]:
        provider = os.environ.get("COMPUTESDK_TEST_PROVIDER", "e2b")
        with ComputeSDKSandbox.create(provider=provider, timeout=1800, label="deepagents-standard-tests") as backend:
            backend.execute(_PYTHON_SHIM)
            yield backend

    @_UPSTREAM_MISMATCH
    def test_write_existing_file_fails(self, sandbox_backend: SandboxBackendProtocol, sandbox_test_root: str) -> None:
        super().test_write_existing_file_fails(sandbox_backend, sandbox_test_root)

    @_UPSTREAM_MISMATCH
    def test_glob(self, sandbox_backend: SandboxBackendProtocol, sandbox_test_root: str) -> None:
        super().test_glob(sandbox_backend, sandbox_test_root)

    @_UPSTREAM_MISMATCH
    def test_glob_basic_pattern(self, sandbox_backend: SandboxBackendProtocol, sandbox_test_root: str) -> None:
        super().test_glob_basic_pattern(sandbox_backend, sandbox_test_root)

    @_UPSTREAM_MISMATCH
    def test_glob_with_directories(self, sandbox_backend: SandboxBackendProtocol, sandbox_test_root: str) -> None:
        super().test_glob_with_directories(sandbox_backend, sandbox_test_root)

    @_UPSTREAM_MISMATCH
    def test_glob_hidden_files_explicitly(
        self, sandbox_backend: SandboxBackendProtocol, sandbox_test_root: str
    ) -> None:
        super().test_glob_hidden_files_explicitly(sandbox_backend, sandbox_test_root)

    @_UPSTREAM_MISMATCH
    def test_glob_with_character_class(self, sandbox_backend: SandboxBackendProtocol, sandbox_test_root: str) -> None:
        super().test_glob_with_character_class(sandbox_backend, sandbox_test_root)

    @_UPSTREAM_MISMATCH
    def test_glob_with_question_mark(self, sandbox_backend: SandboxBackendProtocol, sandbox_test_root: str) -> None:
        super().test_glob_with_question_mark(sandbox_backend, sandbox_test_root)
