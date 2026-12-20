"""Corpus scenarios on the simulator through the real services, with the scripted brain. Only
those whose path differs from the lab's run here: S02 (the device timer, 5 s on the simulator)
and S16 (the hand edit as a gNMI commit). `make ci` runs all 16 with vca-corpus."""

import json
from datetime import datetime
from pathlib import Path

from vca.corpus import cli, model, runner, scorer

REPO = Path(__file__).resolve().parents[2]


def test_s02_and_s16_pass_on_the_simulator(repo, tmp_path):
    root = repo
    scenarios = runner.select(model.load_all(REPO / cli.SCENARIOS), ["S02", "S16"])
    out = tmp_path / "out"
    with runner.SimBackend(runner.sim_root(root)) as sim:
        runner.run(sim.root, sim, runner.A2aAgent(), scenarios, out)
    results = {s.id: json.loads((out / f"{s.id}.json").read_text()) for s in scenarios}
    assert {s.id: scorer.score(s, results[s.id]).passed for s in scenarios} == dict.fromkeys(
        [s.id for s in scenarios], True
    )
    stamps = results["S02"]["record"]["timestamps"]
    held = datetime.fromisoformat(stamps["ROLLED_BACK_BY_DEVICE"]) - datetime.fromisoformat(
        stamps["APPLYING"]
    )
    assert 5 <= held.total_seconds() < 60  # the 5 s window, not the lab's 120 s
    assert not (root / "run" / "sim-root" / "run" / "sim" / "fabric.json").exists()
