"""Phase 10 check, on the newest run/corpus/<timestamp>/ that `vca-corpus run --backend lab` wrote:
the criteria of the check table, asserted one by one, and the fabric back at the baseline."""

import json
from pathlib import Path

import pytest

from vca import sot
from vca.cli import vca_dev, vca_lab
from vca.corpus import model, scorer
from vca.device import gnmi

pytestmark = pytest.mark.lab

REPO = Path(__file__).resolve().parents[2]
CORPUS = model.load_all(REPO / "corpus" / "scenarios")
REJECTED = [f"S{n:02d}" for n in range(9, 16)]


@pytest.fixture(scope="module")
def newest():
    runs = sorted(p for p in (REPO / "run" / "corpus").glob("*") if p.is_dir())
    assert runs, "no corpus run: run uv run vca-corpus run --backend lab first"
    folder = runs[-1]
    return folder, {s.id: json.loads((folder / f"{s.id}.json").read_text()) for s in CORPUS}


def test_16_of_16_scenarios_match(newest):
    folder, _ = newest
    scores = scorer.score_run(CORPUS, folder)
    assert [(s.id, s.problems) for s in scores if not s.passed] == []
    assert len(scores) == 16


def test_the_7_rejected_scenarios_wrote_nothing(newest):
    _, found = newest
    for sid in REJECTED:
        assert found[sid]["final_state"] in ("REJECTED", "EXPIRED"), sid
        assert found[sid]["commits"]["before"] == found[sid]["commits"]["after"], sid
        assert found[sid]["device_writes"] is False, sid


def test_the_2_rolled_back_scenarios_end_at_the_baseline(newest):
    _, found = newest
    assert found["S01"]["final_state"] == "ROLLED_BACK"
    assert found["S02"]["final_state"] == "ROLLED_BACK_BY_DEVICE"
    for sid in ("S01", "S02"):
        assert found[sid]["device_writes"] is True and found[sid]["baseline_after"] is True, sid


def test_metrics_hold_the_drain_loss_and_the_timings(newest):
    folder, _ = newest
    metrics = json.loads((folder / "metrics.json").read_text())
    assert metrics["drain"]["sent"] > 0 and metrics["drain"]["lost"] >= 0
    confirmed = [s.id for s in CORPUS if s.expect.final_state == "CONFIRMED"]
    assert sorted(metrics["timings"]) == confirmed
    assert scorer.metric_problems(metrics, confirmed) == []


def test_the_run_left_the_fabric_at_the_baseline_with_no_service_running():
    assert list((REPO / "sot" / "services").glob("*.yaml")) == []
    assert list((REPO / "run" / "pids").glob("*.pid")) == []
    fabric = sot.load(REPO).fabric
    for node in sot.switch_roles(fabric, fabric["profiles"]["full"]):
        with vca_dev.gnmi_client(REPO, node, "vca-ro") as client:
            snapshot = gnmi.read_config(client, vca_lab.reset_reads(fabric, node))
        assert vca_lab.reset_ops(fabric, node, snapshot) == [], node
