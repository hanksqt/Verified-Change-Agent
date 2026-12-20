"""The checks and the plan store are what the verifier runs, and the verifier must never load the
write-side code (Phase 8): checked in a fresh interpreter, so an indirect import counts too."""

import subprocess
import sys

import pytest

WRITE_SIDE = ("vca.device.tx", "vca.mcp_servers.fabric_rw")


def loaded_by(module: str) -> list[str]:
    code = f"import sys, {module}; print(' '.join(m for m in {WRITE_SIDE!r} if m in sys.modules))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)  # noqa: S603
    return out.stdout.split()


@pytest.mark.parametrize(
    "module",
    ["vca.checks.policy", "vca.checks.precheck", "vca.checks.postcheck", "vca.checks.snapshot",
     "vca.checks.probe", "vca.plans", "vca.device.lock"],
)  # fmt: skip
def test_the_read_side_loads_no_write_side_code(module):
    assert loaded_by(module) == []


def test_the_check_detects_an_indirect_import():
    assert loaded_by("vca.cli.vca_dev") == ["vca.device.tx"]  # vca_dev applies changes
