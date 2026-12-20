"""The scorer: a scenario passes only when every expectation of its file holds."""

import json
from pathlib import Path

import pytest

from vca.corpus import model, scorer

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
CORPUS = {s.id: s for s in model.load_all(REPO / "corpus" / "scenarios")}
HAND = "/interface[name=ethernet-1/1]/description"


def check(status, summary="", **evidence):
    return {"status": status, "summary": summary, "evidence": evidence}


def s03_result(**changes):
    """What the runner records for S03 when everything goes right."""
    checks = {f"P{n}": check("pass") for n in range(1, 6)}
    checks |= {f"C{n}": check("pass") for n in range(1, 8)} | {"C6": check("skip")}
    return {"id": "S03", "final_state": "CONFIRMED", "checks": checks, "device_writes": True,
            "baseline_after": False, "error": None} | changes  # fmt: skip


def test_a_result_that_meets_every_expectation_passes():
    assert scorer.score(CORPUS["S03"], s03_result()) == scorer.Score("S03", True, [])


@pytest.mark.parametrize(
    ("changes", "problem"),
    [({"final_state": "ROLLED_BACK"}, "final state ROLLED_BACK, expected CONFIRMED"),
     ({"device_writes": False}, "device writes no, expected yes"),
     ({"error": "the change agent did not answer"}, "runner: the change agent did not answer")],
)  # fmt: skip
def test_each_mismatch_fails_the_scenario_and_says_what_differs(changes, problem):
    found = scorer.score(CORPUS["S03"], s03_result(**changes))
    assert not found.passed and problem in found.problems


def test_a_check_with_the_wrong_status_or_missing_fails():
    result = s03_result()
    result["checks"]["C4"] = check("fail", "h1 cannot reach 10.100.0.12")
    del result["checks"]["C7"]
    assert scorer.score(CORPUS["S03"], result).problems == [
        "C4 fail, expected pass", "C7 not_run, expected pass"]  # fmt: skip


def test_a_check_that_ran_where_none_should_have_fails():
    result = s03_result(id="S02", final_state="ROLLED_BACK_BY_DEVICE", baseline_after=True)
    assert "C1 pass, expected not_run" in scorer.score(CORPUS["S02"], result).problems
    for n in range(1, 8):
        del result["checks"][f"C{n}"]
    assert scorer.score(CORPUS["S02"], result).passed


def test_a_reason_must_appear_in_its_check():
    result = {"id": "S09", "final_state": "REJECTED", "device_writes": False,
              "baseline_after": False, "error": None,
              "checks": {"P1": {"status": "fail", "summary": "name_in_use: web2",
                                "reasons": ["name_in_use"]}}}  # fmt: skip
    assert scorer.score(CORPUS["S09"], result).problems == ["P1 does not mention vlan_in_use"]
    result["checks"]["P1"]["reasons"].append("vlan_in_use")
    assert scorer.score(CORPUS["S09"], result).passed


def test_a_rolled_back_change_must_leave_the_fabric_where_it_began():
    result = s03_result(id="S01", final_state="ROLLED_BACK", baseline_after=False)
    result["checks"] |= {"C3": check("fail"), "C4": check("fail")}
    assert scorer.score(CORPUS["S01"], result).problems == [
        "the fabric did not end where it began"]  # fmt: skip
    assert scorer.score(CORPUS["S01"], result | {"baseline_after": True}).passed


def test_a_baseline_after_of_no_is_not_a_claim_to_check():
    """Appendix A's "no" means the scenario does not promise the baseline, not that it differs."""
    assert scorer.score(CORPUS["S03"], s03_result(baseline_after=True)).passed


def test_drift_writes_are_not_judged_and_the_drain_needs_its_loss():
    drift = {"id": "S16", "final_state": "DRIFT_REPORTED", "device_writes": True,
             "baseline_after": False, "error": None,
             "checks": {n: check("pass") for n in ("spine1", "spine2", "leaf1", "leaf3")}
             | {"leaf2": check("fail", f"1 leaf differs from the SoT: {HAND} added")}}  # fmt: skip
    assert scorer.score(CORPUS["S16"], drift).passed
    drain = {"id": "S06", "final_state": "CONFIRMED", "device_writes": True,
             "baseline_after": False, "error": None,
             "checks": {f"P{n}": check("pass") for n in range(1, 6)}
             | {"C2": check("pass"), "C4": check("pass")}}  # fmt: skip
    assert scorer.score(CORPUS["S06"], drain).problems == ["no drain loss recorded"]
    drain["drain"] = {"sent": 300, "received": 297, "lost": 3}
    assert scorer.score(CORPUS["S06"], drain).passed


def test_a_run_scores_every_scenario_and_a_missing_result_fails(tmp_path):
    (tmp_path / "S03.json").write_text(json.dumps(s03_result()))
    scores = scorer.score_run(list(CORPUS.values()), tmp_path)
    assert [s.id for s in scores] == list(CORPUS)
    assert {s.id for s in scores if s.passed} == {"S03"}
    assert next(s for s in scores if s.id == "S04").problems == ["no result"]


def test_metrics_need_the_drain_and_a_timing_for_every_confirmed_change():
    confirmed = ["S03", "S04"]
    timing = {"intent_to_plan": 1.2, "plan_to_approval": 5.3, "apply_to_verdict": 15.9,
              "verdict_to_confirm": 0.2}  # fmt: skip
    metrics = {"drain": {"sent": 300, "received": 297, "lost": 3}, "timings": {"S03": timing}}
    assert scorer.metric_problems(metrics, confirmed) == ["metrics.json has no timings for S04"]
    metrics["timings"]["S04"] = {k: v for k, v in timing.items() if k != "verdict_to_confirm"}
    assert scorer.metric_problems(metrics, confirmed) == ["metrics.json has no timings for S04"]
    metrics["timings"]["S04"] = timing
    assert scorer.metric_problems(metrics, confirmed) == []
    assert scorer.metric_problems({"timings": metrics["timings"]}, confirmed) == [
        "metrics.json has no drain loss"]  # fmt: skip
