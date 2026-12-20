"""Pre-checks run by the verifier before approval (Section 3.9): P1, P3, P4 and P5."""

from pathlib import Path

from pydantic import ValidationError

from vca import intent
from vca.checks import health, snapshot
from vca.checks.core import CheckResult, Reader, safe
from vca.checks.policy import check_p1
from vca.render.scope import check_scope
from vca.sot import Sot, switch_roles


def check_p3(wanted, device_diffs: dict[str, str], sot: Sot) -> CheckResult:
    """Every line of every device's own diff is inside what this intent may change."""
    violations = check_scope(wanted, device_diffs, sot)
    if violations:
        return CheckResult(
            id="P3",
            status="fail",
            summary=f"out_of_scope: {violations[0]}",
            evidence={"reasons": ["out_of_scope"], "violations": violations},
        )
    return CheckResult(
        id="P3",
        status="pass",
        summary="every device diff is inside the intent's scope",
        evidence={"devices": sorted(device_diffs)},
    )


def check_p4(reader: Reader, sot: Sot, nodes: list[str]) -> CheckResult:
    """Never change a sick fabric: every session up and every existing segment's IMET complete."""

    def run() -> CheckResult:
        problems, states = health.session_problems(reader, sot.fabric, nodes, sot.drained)
        imet = {}
        for name, seg in sorted(sot.services.items()):
            if seg.type == "l2_segment":
                found, imet[name] = health.imet_problems(
                    reader, name, seg.vni, health.hosting(sot, seg)
                )
                problems += found
        evidence = {"sessions": states, "imet": imet, "problems": problems}
        if problems:
            evidence["reasons"] = ["unhealthy_baseline"]
            summary = f"unhealthy_baseline: {problems[0]}"
            return CheckResult(id="P4", status="fail", summary=summary, evidence=evidence)
        summary = f"{len(nodes)} switches healthy, {len(imet)} segments complete"
        return CheckResult(id="P4", status="pass", summary=summary, evidence=evidence)

    return safe("P4", run)


def check_p5(reader: Reader, sot: Sot, nodes: list[str], run_dir: Path) -> CheckResult:
    def run() -> CheckResult:
        taken = snapshot.with_sot(snapshot.take(reader, sot.fabric, nodes), sot)
        path = snapshot.save(taken, run_dir)
        evidence = {"id": taken["id"], "path": str(path)}
        return CheckResult(
            id="P5", status="pass", summary=f"snapshot {path.name}", evidence=evidence
        )

    return safe("P5", run)


def run_pre(
    raw: dict,
    sot: Sot,
    device_diffs: dict[str, str] | None,
    reader: Reader,
    run_dir: Path,
    nodes: list[str],
    lock_path: Path | None = None,
) -> list[CheckResult]:
    run_dir = Path(run_dir)
    lock_path = lock_path or run_dir / "locks" / "fabric.lock"
    roles = switch_roles(sot.fabric)
    leaves = [n for n in nodes if roles.get(n) == "leaf"]
    results = [check_p1(raw, sot, reader, lock_path, leaves)]
    try:
        wanted = intent.parse_intent(raw)
    except ValidationError:
        skipped = CheckResult(id="P3", status="skip", summary="the intent is invalid", evidence={})
        results.append(skipped)
    else:
        if device_diffs is None:  # the intent did not render, so no device was asked
            skipped = CheckResult(id="P3", status="skip", summary="no device diffs to check",
                                  evidence={})  # fmt: skip
            results.append(skipped)
        else:
            results.append(check_p3(wanted, device_diffs, sot))
    results.append(check_p4(reader, sot, nodes))
    results.append(check_p5(reader, sot, nodes, run_dir))
    return results
