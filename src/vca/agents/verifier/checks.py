"""The verifier's verdicts: the Phase 6 checks run on a stored plan, bound to its plan hash.

A pre-check judges exactly the plan the operator will approve: the hash in the request has to match
the stored plan, and the stored plan has to hash to it, or the request is refused before any
check runs. A post-check reads the plan by change id and compares against the baseline its
pre-check took. Every file a request names is derived from a validated UUIDv7, never from a path
in the request.
"""

import time
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator

from vca import intent, plans
from vca.changeset import plan_hash
from vca.checks import postcheck as post_checks
from vca.checks import precheck as pre_checks
from vca.checks import snapshot
from vca.checks.core import CheckResult, Reader
from vca.sot import Sot

from .fabric import Call

REASON_LIMIT = 200


class RequestError(ValueError):
    """A request the verifier will not check; the task ends REJECTED with this text."""


def whole(value: Any) -> Any:
    """A2A data parts carry every number as a double; whole ones go back to int (vlan 100.0)."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: whole(v) for k, v in value.items()}
    if isinstance(value, list):
        return [whole(v) for v in value]
    return value


def _uuid7(value: str, what: str) -> str:
    try:
        return intent.check_change_id(value)
    except ValueError:
        raise ValueError(f"{what} must be a UUIDv7") from None


class Precheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["precheck"]
    change_id: str
    intent: dict
    changeset_ref: str
    plan_hash: str

    @field_validator("change_id")
    @classmethod
    def _change(cls, value: str) -> str:
        return _uuid7(value, "change id")


class Postcheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["postcheck"]
    change_id: str
    baseline_snapshot_id: str
    expectations: str | None = (
        None  # the post-check kind the sender expects, e.g. l2_segment:create
    )

    @field_validator("change_id")
    @classmethod
    def _change(cls, value: str) -> str:
        return _uuid7(value, "change id")

    @field_validator("baseline_snapshot_id")
    @classmethod
    def _snapshot(cls, value: str) -> str:
        return _uuid7(value, "snapshot id")


class Drift(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["drift"]


Request = Precheck | Postcheck | Drift
_REQUEST = TypeAdapter(Annotated[Request, Field(discriminator="kind")])


def parse_request(data: object) -> Request:
    try:
        return _REQUEST.validate_python(whole(data))
    except ValidationError as e:
        first = e.errors(include_input=False)[0]
        where = ".".join(str(p) for p in first["loc"]) or "request"
        raise RequestError(f"{where}: {first['msg']}"[:REASON_LIMIT]) from None


class Verdict(BaseModel):
    kind: str
    change_id: str | None  # None for drift, which checks the fabric rather than one change
    verdict: Literal["PASS", "FAIL"]
    checks: list[CheckResult]
    baseline_snapshot_id: str | None = None
    evidence: dict[str, Any] = {}


def _verdict(results: list[CheckResult]) -> Literal["PASS", "FAIL"]:
    return "FAIL" if any(r.status == "fail" for r in results) else "PASS"


def _plan(root: Path, change_id: str) -> plans.Plan:
    try:
        return plans.load(root, change_id)
    except plans.PlanError as e:
        raise RequestError(str(e)[:REASON_LIMIT]) from None


def _bind(req: Precheck, plan: plans.Plan) -> None:
    """The request, the stored plan and its hash must all agree, or nothing is checked."""
    if req.plan_hash != plan.plan_hash:
        raise RequestError(f"plan hash {req.plan_hash[:12]!r} does not match the stored plan")
    if not plan.ops:  # P1 failed at plan time: no hash to recompute, so compare the intents
        if req.intent != whole(plan.intent):
            raise RequestError(f"the intent differs from the stored plan of {req.change_id}")
        return
    try:
        same = plan_hash(intent.parse_intent(req.intent), plan.changeset(), plan.diffs)
    except ValidationError, ValueError:
        same = None
    if same != plan.plan_hash:
        raise RequestError(f"the stored plan of {req.change_id} does not hash to its plan hash")


def precheck(req: Precheck, root: Path, current: Sot, reader: Reader, nodes: list[str]) -> Verdict:
    """P1, P3, P4 and P5 (Section 3.9) on the stored plan; P5 is the post-check's baseline."""
    ref = f"run/changes/{req.change_id}/plan.json"
    if req.changeset_ref != ref:
        raise RequestError(f"changeset_ref must be {ref}")
    plan = _plan(root, req.change_id)
    _bind(req, plan)
    diffs = plan.diffs if plan.ops else None  # no ops: the intent never rendered
    results = pre_checks.run_pre(plan.intent, current, diffs, reader, root / "run", nodes)
    p5 = next(r for r in results if r.id == "P5")
    return Verdict(
        kind="precheck",
        change_id=req.change_id,
        verdict=_verdict(results),
        checks=results,
        baseline_snapshot_id=p5.evidence["id"] if p5.status == "pass" else None,
        evidence={"plan_hash": plan.plan_hash},
    )


def postcheck(
    req: Postcheck,
    root: Path,
    current: Sot,
    reader: Reader,
    prober,
    call: Call,
    budget: float = post_checks.BUDGET,
    clock=time.monotonic,
    sleep=time.sleep,
) -> Verdict:
    """C1 to C7 (Section 3.10) for the stored plan against the baseline its pre-check took."""
    plan = _plan(root, req.change_id)
    if not plan.ops:
        raise RequestError(f"change {req.change_id} has no ops to check")
    wanted = intent.parse_intent(plan.intent)
    kind = post_checks.kind(wanted)
    if kind not in post_checks.EXPECT:
        raise RequestError(f"no post-check expectations for {kind}")
    if req.expectations is not None and req.expectations != kind:
        raise RequestError(f"expectations {req.expectations[:40]} do not match the plan's {kind}")
    path = root / "run" / "snapshots" / f"{req.baseline_snapshot_id}.json"
    try:
        base = snapshot.load(path, current.fabric)
        before = snapshot.sot_before(base, current)
    except snapshot.SnapshotError as e:
        raise RequestError(str(e)[:REASON_LIMIT]) from None

    def differences() -> list[str]:
        return call("fabric-ro", "diff_changeset", {"change_id": req.change_id})["differences"]

    results = post_checks.run_post(
        wanted, plan.changeset(), before, reader, prober, base, req.change_id,
        list(base["devices"]), budget=budget, clock=clock, sleep=sleep, differences=differences,
    )  # fmt: skip
    return Verdict(
        kind="postcheck",
        change_id=req.change_id,
        verdict=_verdict(results),
        checks=results,
        baseline_snapshot_id=req.baseline_snapshot_id,
        evidence={"plan_hash": plan.plan_hash},
    )


def drift(found: dict) -> Verdict:
    """One check per switch from fabric-ro find_drift: fail with the paths when it differs."""
    results = []
    for node in found["devices"]:
        mine = [f for f in found["findings"] if f["device"] == node]
        leaves = "leaf differs" if len(mine) == 1 else "leaves differ"
        paths = ", ".join(f"{f['path']} {f['change']}" for f in mine)
        results.append(CheckResult(
            id=node, status="fail" if mine else "pass",
            summary=f"{len(mine)} {leaves} from the SoT: {paths}"[:REASON_LIMIT] if mine
            else "matches the SoT", evidence={"findings": mine},
        ))  # fmt: skip
    return Verdict(kind="drift", change_id=None, verdict=_verdict(results), checks=results)
