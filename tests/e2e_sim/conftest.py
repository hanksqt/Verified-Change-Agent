"""A root of its own per test module (a copy of sot/ and fresh secrets, nothing shared with the
lab) and, for the flow, the simulated fabric with every service. Teardown stops each process it
started and fails if one is left."""

import os
import shutil
from pathlib import Path

import pytest

from vca.cli import vca_lab
from vca.corpus import runner
from vca.sim import fabric as sim_fabric

REPO = Path(__file__).resolve().parents[2]
APPROVAL_TIMEOUT = "10"  # Section 3.16: the corpus value


@pytest.fixture(scope="module")
def repo(tmp_path_factory, monkeypatch_module) -> Path:
    monkeypatch_module.delenv("VCA_SIM", raising=False)
    root = tmp_path_factory.mktemp("e2e") / "repo"
    shutil.copytree(REPO / "sot", root / "sot")
    vca_lab.ensure_secrets(root)
    return root


@pytest.fixture(scope="module")
def monkeypatch_module():
    with pytest.MonkeyPatch.context() as patch:
        yield patch


def _alive(root: Path) -> dict[str, tuple[int, str]]:
    """Each process this root started that still runs: name to (pid, module)."""
    found = {}
    for pid_file in sorted((root / "run" / "pids").glob("*.pid")):
        name = pid_file.stem
        module = sim_fabric.MODULE if name == "sim" else vca_lab.SERVICES[name][0]
        pid = int(pid_file.read_text().strip())
        if vca_lab.process_runs(pid, module):
            found[name] = (pid, module)
    return found


@pytest.fixture(scope="module")
def fabric(repo):
    """The simulator and every service, started from `repo` with the corpus approval timeout; the
    working directory is `repo`, where the vca commands read change records."""
    cwd = Path.cwd()
    with runner.SimBackend(repo) as sim:
        try:
            sim.start({"VCA_APPROVAL_TIMEOUT": APPROVAL_TIMEOUT})
            os.chdir(repo)
            yield repo
        finally:
            os.chdir(cwd)
            started = _alive(repo)
            sim.stop()
    assert set(started) == {"sim", *vca_lab.SERVICES}
    left = [name for name, (pid, module) in started.items() if vca_lab.process_runs(pid, module)]
    assert left == [], f"still running after teardown: {left}"
