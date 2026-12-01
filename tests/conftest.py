import os

import pytest

requires_api_key = pytest.mark.skipif(
    not (os.environ.get("COMPUTESDK_API_KEY") or os.environ.get("COMPUTE_API_KEY")),
    reason="set COMPUTESDK_API_KEY to run live platform tests",
)
