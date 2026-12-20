"""Scores a corpus run: a scenario passes only when every expectation of its file holds."""

import json
from dataclasses import dataclass
from pathlib import Path

from vca.corpus.model import Scenario

TIMINGS = ("intent_to_plan", "plan_to_approval", "apply_to_verdict", "verdict_to_confirm")


@dataclass(frozen=True)
class Score:
    id: str
    passed: bool
    problems: list[str]


def _yes(value: object) -> str:
    return "yes" if value else "no"


def problems(scenario: Scenario, result: dict) -> list[str]:
    expect, found = scenario.expect, []
    if result.get("error"):
        found.append(f"runner: {result['error']}")
    if result.get("final_state") != expect.final_state:
        found.append(f"final state {result.get('final_state')}, expected {expect.final_state}")
    checks = result.get("checks") or {}
    for check_id, want in expect.checks.items():
        got = checks[check_id]["status"] if check_id in checks else "not_run"
        if got != want:
            found.append(f"{check_id} {got}, expected {want}")
    for check_id, texts in expect.reasons.items():
        said = json.dumps(checks.get(check_id, {}))
        found += [f"{check_id} does not mention {t}" for t in texts if t not in said]
    if expect.device_writes is not None and result.get("device_writes") != expect.device_writes:
        found.append(
            f"device writes {_yes(result.get('device_writes'))}, "
            f"expected {_yes(expect.device_writes)}"
        )
    # Appendix A's "no" means the scenario does not promise the baseline, not that it differs.
    if expect.baseline_after and result.get("baseline_after") is not True:
        found.append("the fabric did not end where it began")
    if scenario.action == "continuous_ping" and not (result.get("drain") or {}).get("sent"):
        found.append("no drain loss recorded")
    return found


def score(scenario: Scenario, result: dict | None) -> Score:
    found = ["no result"] if result is None else problems(scenario, result)
    return Score(scenario.id, not found, found)


def score_run(scenarios: list[Scenario], run_dir: Path) -> list[Score]:
    """One score per scenario, from `<run_dir>/<id>.json`; a missing or unreadable file fails."""
    scores = []
    for scenario in scenarios:
        path = Path(run_dir) / f"{scenario.id}.json"
        try:
            result = json.loads(path.read_text()) if path.exists() else None
        except (OSError, ValueError) as e:
            scores.append(Score(scenario.id, False, [f"unreadable result: {e}"[:200]]))
            continue
        scores.append(score(scenario, result))
    return scores


def metric_problems(metrics: dict, confirmed: list[str], drain: bool = True) -> list[str]:
    """metrics.json must hold the drain loss and the four timings of every confirmed change."""
    found = (
        []
        if not drain or (metrics.get("drain") or {}).get("sent")
        else ["metrics.json has no drain loss"]
    )
    timings = metrics.get("timings") or {}
    for scenario_id in confirmed:
        if not set(TIMINGS) <= set(timings.get(scenario_id) or {}):
            found.append(f"metrics.json has no timings for {scenario_id}")
    return found
