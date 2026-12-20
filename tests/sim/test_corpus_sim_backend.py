"""The corpus backend for the simulator, against a real simulator process: it starts and stops
vca-sim, reads the fabric through VCA_SIM, shortens S02's rollback window, and makes S16's hand
edit commit-confirmed so it never outlives the scenario."""

import os
import shutil
from pathlib import Path

import pytest

from vca.corpus import runner
from vca.corpus.model import Scenario

REPO = Path(__file__).resolve().parents[2]
EDIT_PATH = "/interface[name=ethernet-1/1]"


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.delenv("VCA_SIM", raising=False)
    root = tmp_path / "repo"
    (root / ".secrets").mkdir(parents=True)
    shutil.copytree(REPO / "sot", root / "sot")  # a copy: reset clears agent files under sot/
    for name in ("srl_vca_ro", "srl_vca_rw"):
        (root / ".secrets" / name).write_text(f"test-only-{name}\n")
    return root


def scenario(action: str) -> Scenario:
    return Scenario.model_validate({
        "id": "S02", "title": "t", "request": "r", "env": {}, "approval": "approve",
        "action": action, "requires": [],
        "expect": {"final_state": "CONFIRMED", "checks": {}, "reasons": {},
                   "device_writes": None, "baseline_after": False},
    })  # fmt: skip


def description(backend) -> str | None:
    found = backend.reader.config("leaf2", [EDIT_PATH])[EDIT_PATH]
    return next((v.get("description") for _, v in found), None)


def test_the_sim_backend_runs_the_simulator_only_while_it_is_open(root):
    with runner.SimBackend(root) as backend:
        assert backend.name == "sim" and runner.LabBackend.name == "lab"
        target = Path(os.environ["VCA_SIM"])
        assert target == root / "run" / "sim" / "fabric.json" and target.exists()
        assert backend.commits() == dict.fromkeys(["spine1", "spine2", "leaf1", "leaf2", "leaf3"],
                                                  [1])  # fmt: skip
        assert backend.holding("any") == [] and len(backend.config_hash()) == 64
        pid = int((root / "run" / "pids" / "sim.pid").read_text())
    assert "VCA_SIM" not in os.environ
    assert not target.exists() and not Path(f"/proc/{pid}/cmdline").exists()


def test_only_s02_gets_the_five_second_rollback_window(root):
    with runner.SimBackend(root) as backend:
        assert backend.scenario_env(scenario("kill_change_agent_after_apply")) == {
            "VCA_ROLLBACK_SECONDS": "5"
        }
        assert backend.scenario_env(scenario("none")) == {}


def test_the_hand_edit_is_seen_while_open_and_gone_after(root):
    with runner.SimBackend(root) as backend:
        before = backend.config_hash()
        with backend.manual_edit():
            assert description(backend) == runner.EDIT
        assert description(backend) is None
        assert backend.config_hash() == before
        assert backend.holding(runner.EDIT) == []


def test_a_backend_that_cannot_open_leaves_no_simulator_behind(root):
    with pytest.raises(runner.RunnerError, match="no profile named nope"):
        runner.SimBackend(root, profile="nope")
    assert "VCA_SIM" not in os.environ
    assert not (root / "run" / "pids" / "sim.pid").exists()
