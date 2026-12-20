"""vca-corpus run and score, with the runner and the lab replaced; score reads real files."""

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vca.corpus import cli, model, runner

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
CORPUS = model.load_all(REPO / "corpus" / "scenarios")
TIMING = {"intent_to_plan": 1.2, "plan_to_approval": 5.3, "apply_to_verdict": 15.9,
          "verdict_to_confirm": 0.2}  # fmt: skip


def meets(scenario: model.Scenario) -> dict:
    """A result that meets every expectation of the scenario's file."""
    expect = scenario.expect
    checks = {cid: {"status": status, "summary": " ".join(expect.reasons.get(cid, []))}
              for cid, status in expect.checks.items() if status != "not_run"}  # fmt: skip
    result = {"id": scenario.id, "error": None, "final_state": expect.final_state,
              "checks": checks, "device_writes": expect.device_writes is not False,
              "baseline_after": expect.baseline_after}  # fmt: skip
    if scenario.action == "continuous_ping":
        result["drain"] = {"sent": 1300, "received": 1291, "lost": 9}
    return result


@pytest.fixture
def root(tmp_path, monkeypatch):
    shutil.copytree(REPO / "corpus", tmp_path / "corpus")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def a_run(root: Path, name: str, skip=(), broken=None, metrics=None) -> Path:
    out = root / "run" / "corpus" / name
    out.mkdir(parents=True)
    for scenario in CORPUS:
        if scenario.id in skip:
            continue
        result = meets(scenario) | (broken or {}).get(scenario.id, {})
        (out / f"{scenario.id}.json").write_text(json.dumps(result))
    confirmed = [s.id for s in CORPUS if s.expect.final_state == "CONFIRMED"]
    default = {"drain": {"sent": 1300, "received": 1291, "lost": 9},
               "timings": {sid: TIMING for sid in confirmed}}  # fmt: skip
    (out / "metrics.json").write_text(json.dumps(default if metrics is None else metrics))
    return out


def invoke(*args):
    return CliRunner().invoke(cli.app, list(args))


def test_score_require_all_passes_a_full_matching_run_and_says_so(root):
    out = a_run(root, "20261220T120000Z")
    found = invoke("score", "--run", str(out), "--require-all")
    assert found.exit_code == 0, found.output
    assert "S01  PASS  Valid but wrong (RT mismatch)" in found.output
    assert found.output.rstrip().endswith("16 of 16 scenarios match")


def test_score_without_run_reads_the_newest_run(root):
    a_run(root, "20261220T110000Z", broken={"S03": {"final_state": "REJECTED"}})
    a_run(root, "20261220T120000Z")
    assert invoke("score", "--require-all").exit_code == 0


def test_a_mismatch_fails_and_names_the_scenario_and_the_problem(root):
    out = a_run(root, "t", broken={"S09": {"device_writes": True}})
    found = invoke("score", "--run", str(out))
    assert found.exit_code == 1
    assert "S09  FAIL  device writes yes, expected no" in found.output
    assert "15 of 16 scenarios match" in found.output


def test_without_require_all_a_partial_run_scores_what_it_holds(root):
    out = a_run(root, "t", skip={f"S{n:02d}" for n in range(5, 17)})
    found = invoke("score", "--run", str(out))
    assert found.exit_code == 0, found.output
    assert "4 of 4 scenarios match" in found.output
    required = invoke("score", "--run", str(out), "--require-all")
    assert required.exit_code == 1 and "S05  FAIL  no result" in required.output


def test_require_all_needs_the_drain_and_every_timing_in_metrics(root):
    out = a_run(root, "t", metrics={"timings": {}})
    found = invoke("score", "--run", str(out), "--require-all")
    assert found.exit_code == 1
    assert "metrics.json has no drain loss" in found.output
    assert "metrics.json has no timings for S03" in found.output


def test_score_with_no_run_says_how_to_make_one(root):
    found = invoke("score")
    assert found.exit_code == 1 and "no corpus run under run/corpus" in found.output


def test_run_takes_the_scenarios_asked_for_with_their_requirements(root, monkeypatch):
    seen = {}

    def fake_run(at, backend, agent, scenarios, out_dir):
        seen.update(root=at, backend=backend, scenarios=[s.id for s in scenarios], out=out_dir)
        out_dir.mkdir(parents=True)
        return out_dir

    monkeypatch.setattr(runner, "run", fake_run)
    monkeypatch.setattr(runner, "LabBackend", lambda at, profile: ("lab", profile))
    monkeypatch.setattr(runner, "A2aAgent", lambda: "agent")
    found = invoke("run", "--backend", "lab", "--only", "S12")
    assert found.exit_code == 0, found.output
    assert seen["scenarios"] == ["S04", "S08", "S12"] and seen["backend"] == ("lab", "full")
    assert seen["out"].parent == root / "run" / "corpus"
    assert str(seen["out"].relative_to(root)) in found.output


def test_run_refuses_an_unknown_scenario_before_touching_the_lab(root, monkeypatch):
    monkeypatch.setattr(runner, "LabBackend", lambda *a: pytest.fail("the lab was touched"))
    found = invoke("run", "--backend", "lab", "--only", "S99")
    assert found.exit_code == 1 and "no scenario S99" in found.output
