import dataclasses
from pathlib import Path

import pytest
import yaml

from vca import intent, plans, sot
from vca.agents.verifier import checks
from vca.agents.verifier.fabric import McpReader
from vca.changeset import plan_hash
from vca.checks import snapshot
from vca.checks.probe import PingResult
from vca.render import services

REPO = Path(__file__).resolve().parents[2]
INTENTS = REPO / "tests" / "fixtures" / "intents"
BASE = sot.load(REPO)
NODES = ["spine1", "leaf1", "leaf2", "leaf3"]  # recorded with web, app and tenant-a applied
CHANGE = "01a29095-8caf-72c0-8f67-0447bb1fac41"
DB = {"type": "l2_segment", "action": "create", "name": "db", "vlan": 300,
      "members": [{"device": "leaf3", "port": "ethernet-1/1"}]}  # fmt: skip
SPINE = {"type": "l2_segment", "action": "create", "name": "test", "vlan": 300,
         "members": [{"device": "spine1", "port": "ethernet-1/1"}]}  # fmt: skip


def raw(name):
    return yaml.safe_load((INTENTS / f"{name}.yaml").read_text())


def with_services(*names):
    parsed = {raw(f"{n}-create")["name"]: intent.parse_intent(raw(f"{n}-create")) for n in names}
    placement = {n: sorted({m.device for m in s.members}) for n, s in parsed.items()
                 if s.type == "l2_segment"}  # fmt: skip
    return dataclasses.replace(BASE, services=parsed, placement=placement)


ALL3 = with_services("web", "app", "tenant-a")


def over_mcp(reader):
    def call(server, tool, args):
        found = reader.read(args["device"], args["path"])
        return {"entries": [{"keys": e.keys, "value": e.value} for e in found]}

    return McpReader(call)


def store(root, raw_intent, current, diffs, ops=True):
    """A plan as fabric-rw plan_change stores it; a plan that failed P1 has no ops and no hash."""
    wanted = intent.parse_intent(raw_intent) if ops else None
    cs = services.render(wanted, current) if ops else None
    plan = plans.Plan(
        change_id=CHANGE, intent=raw_intent, ops=cs.as_dicts() if ops else [],
        plan_hash=plan_hash(wanted, cs, diffs) if ops else "", p1={}, p2={}, diffs=diffs,
    )  # fmt: skip
    plans.save(root, plan)
    return plan


def pre(plan, **changes):
    ref = f"run/changes/{CHANGE}/plan.json"
    data = {"kind": "precheck", "change_id": CHANGE, "intent": plan.intent, "changeset_ref": ref,
            "plan_hash": plan.plan_hash}  # fmt: skip
    return checks.parse_request(data | changes)


def test_a_precheck_of_a_stored_plan_passes_p1_p3_p4_p5_and_names_its_snapshot(recorded, tmp_path):
    plan = store(tmp_path, DB, ALL3, {"leaf3": ""})
    found = checks.precheck(pre(plan), tmp_path, ALL3, over_mcp(recorded("services")), NODES)
    assert [(c.id, c.status) for c in found.checks] == [
        ("P1", "pass"), ("P3", "pass"), ("P4", "pass"), ("P5", "pass"),
    ]  # fmt: skip
    assert found.verdict == "PASS" and found.change_id == CHANGE
    assert (tmp_path / "run" / "snapshots" / f"{found.baseline_snapshot_id}.json").exists()


def test_a_spine_as_a_member_fails_p1_not_a_leaf(recorded, tmp_path):
    plan = store(tmp_path, SPINE, BASE, {}, ops=False)
    found = checks.precheck(pre(plan), tmp_path, BASE, over_mcp(recorded("services")), NODES)
    p1 = found.checks[0]
    assert found.verdict == "FAIL" and (p1.id, p1.status) == ("P1", "fail")
    assert "not_a_leaf" in p1.evidence["reasons"]


def test_a_plan_hash_other_than_the_stored_plans_is_refused(recorded, tmp_path):
    plan = store(tmp_path, DB, ALL3, {"leaf3": ""})
    with pytest.raises(checks.RequestError, match="does not match the stored plan"):
        checks.precheck(pre(plan, plan_hash="0" * 64), tmp_path, ALL3, None, NODES)


def test_a_stored_plan_edited_after_hashing_is_refused(tmp_path):
    plan = store(tmp_path, DB, ALL3, {"leaf3": ""})
    edited = plan.model_copy(update={"diffs": {"leaf3": "+ something else"}})
    plans.save(tmp_path, edited)
    with pytest.raises(checks.RequestError, match="does not hash to its plan hash"):
        checks.precheck(pre(plan), tmp_path, ALL3, None, NODES)


def test_an_intent_other_than_the_failed_plans_is_refused(tmp_path):
    plan = store(tmp_path, SPINE, BASE, {}, ops=False)
    with pytest.raises(checks.RequestError, match="intent differs from the stored plan"):
        checks.precheck(pre(plan, intent=DB), tmp_path, BASE, None, NODES)


OTHER = "01a29095-8caf-72c0-8f67-0447bb1fac42"


@pytest.mark.parametrize("ref", ["run/changes/../../.secrets/approval_key", "/etc/passwd",
                                 f"run/changes/{OTHER}/plan.json"])  # fmt: skip
def test_a_changeset_ref_other_than_the_changes_own_plan_is_refused(tmp_path, ref):
    plan = store(tmp_path, DB, ALL3, {"leaf3": ""})
    with pytest.raises(checks.RequestError, match="changeset_ref must be"):
        checks.precheck(pre(plan, changeset_ref=ref), tmp_path, ALL3, None, NODES)


def test_a_change_with_no_stored_plan_is_refused(tmp_path):
    plan = plans.Plan(change_id=CHANGE, intent=DB, ops=[], plan_hash="", p1={}, p2={}, diffs={})
    with pytest.raises(checks.RequestError, match=f"no plan for change {CHANGE}"):
        checks.precheck(pre(plan), tmp_path, ALL3, None, NODES)


class Prober:
    def ping(self, host, target):
        return PingResult(host, target, 3, 3)

    def ping_large(self, host, target):
        return PingResult(host, target, 1, 1)


class Clock:
    t = 0.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def applied_web(recorded, root):
    """web planned on the empty SoT, its baseline taken, and the recorded fabric running it."""
    plan = store(root, raw("web-create"), BASE, {})
    reader = over_mcp(recorded("services"))
    base = snapshot.with_sot(snapshot.take(reader, BASE.fabric, NODES), BASE)
    snapshot.save(base, root / "run")
    return plan, reader, base["id"]


def post(snapshot_id, **changes):
    data = {"kind": "postcheck", "change_id": CHANGE, "baseline_snapshot_id": snapshot_id,
            "expectations": "l2_segment:create"}  # fmt: skip
    return checks.parse_request(data | changes)


def test_a_postcheck_passes_with_c1_from_diff_changeset(recorded, tmp_path):
    _, reader, base_id = applied_web(recorded, tmp_path)
    asked = []

    def call(server, tool, args):
        asked.append((server, tool, args))
        return {"change_id": CHANGE, "differences": [], "in_sync": True}

    clock = Clock()
    found = checks.postcheck(post(base_id), tmp_path, BASE, reader, Prober(), call,
                             clock=clock.now, sleep=clock.sleep)  # fmt: skip
    assert {c.id: c.status for c in found.checks} == {
        "C1": "pass", "C2": "pass", "C3": "pass", "C4": "pass", "C5": "pass", "C6": "skip",
        "C7": "pass",
    }  # fmt: skip
    assert found.verdict == "PASS" and found.baseline_snapshot_id == base_id
    assert asked == [("fabric-ro", "diff_changeset", {"change_id": CHANGE})]


def test_a_postcheck_fails_when_diff_changeset_names_an_op(recorded, tmp_path):
    _, reader, base_id = applied_web(recorded, tmp_path)
    line = "leaf2 update /interface[name=ethernet-1/1]/subinterface[index=100]: not in the running"

    def call(server, tool, args):
        return {"change_id": CHANGE, "differences": [line], "in_sync": False}

    clock = Clock()
    found = checks.postcheck(post(base_id), tmp_path, BASE, reader, Prober(), call,
                             clock=clock.now, sleep=clock.sleep)  # fmt: skip
    c1 = found.checks[0]
    assert found.verdict == "FAIL" and (c1.id, c1.status, c1.evidence["problems"]) == (
        "C1",
        "fail",
        [line],
    )


def test_a_postcheck_refuses_expectations_the_plan_does_not_have(recorded, tmp_path):
    _, reader, base_id = applied_web(recorded, tmp_path)
    with pytest.raises(checks.RequestError, match="expectations l2_segment:delete"):
        checks.postcheck(post(base_id, expectations="l2_segment:delete"), tmp_path, BASE, reader,
                         Prober(), lambda *a: {})  # fmt: skip


def test_a_postcheck_refuses_a_baseline_that_does_not_exist(recorded, tmp_path):
    applied_web(recorded, tmp_path)
    with pytest.raises(checks.RequestError, match="no snapshot at"):
        checks.postcheck(post(OTHER), tmp_path, BASE, None, Prober(), lambda *a: {})


@pytest.mark.parametrize(
    ("data", "reason"),
    [({"kind": "audit"}, "kind"),
     ({"kind": "drift", "change_id": CHANGE}, "change_id"),
     ({"kind": "postcheck", "change_id": CHANGE, "baseline_snapshot_id": "../../.secrets/x"},
      "snapshot id must be a UUIDv7"),
     ({"kind": "postcheck", "change_id": "web", "baseline_snapshot_id": CHANGE}, "UUIDv7"),
     ({"kind": "postcheck", "change_id": CHANGE, "baseline_snapshot_id": CHANGE, "approve": True},
      "approve"),
     ("precheck", "object")],
)  # fmt: skip
def test_a_request_that_does_not_fit_its_contract_is_refused(data, reason):
    with pytest.raises(checks.RequestError, match=reason):
        checks.parse_request(data)


def test_whole_numbers_that_came_back_as_doubles_are_ints_again():
    req = checks.parse_request({"kind": "precheck", "change_id": CHANGE, "plan_hash": "",
                                "changeset_ref": f"run/changes/{CHANGE}/plan.json",
                                "intent": DB | {"vlan": 300.0, "extra": [1.5, 2.0]}})  # fmt: skip
    assert type(req.intent["vlan"]) is int and req.intent["extra"] == [1.5, 2]
    assert type(req.intent["extra"][1]) is int
