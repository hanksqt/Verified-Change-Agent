"""The verifier never loads the write-side code (Phase 8 task 3), not even through another module:
checked in a fresh interpreter, which is what `python -m vca.agents.verifier.app` starts."""

import subprocess
import sys

import pytest

WRITE_SIDE = ("vca.device.tx", "vca.mcp_servers.fabric_rw")


@pytest.mark.parametrize("module", ["vca.agents.verifier.app", "vca.agents.verifier.executor"])
def test_the_verifier_loads_neither_tx_nor_fabric_rw(module):
    code = f"import sys, {module}; print(' '.join(m for m in {WRITE_SIDE!r} if m in sys.modules))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)  # noqa: S603
    assert out.stdout.split() == []
