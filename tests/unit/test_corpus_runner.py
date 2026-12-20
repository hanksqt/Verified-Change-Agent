"""The corpus runner against a fake lab and a fake change agent. The fake agent writes change
records the way the real one does (through vca.agents.change.records), so the runner reads them
exactly as it reads the real ones."""

import json
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest

from vca.agents.change import records
from vca.agents.change.statemachine import State
from vca.corpus import runner
from vca.corpus.model import Scenario

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
WEB = "create segment web vlan 100 on leaf1 ethernet-1/1 and leaf2 ethernet-1/1"
PRE = {f"P{n}": "pass" for n in range(1, 6)}
HAND = "/interface[name=ethernet-1/1]/description"


def scenario(sid, request=WEB, approval="approve", action="none", env=None, requires=(),
             final="CONFIRMED", writes=True, baseline=False):  # fmt: skip
    return Scenario.model_validate({
        "id": sid, "title": sid, "request": request, "env": env or {}, "approval": approval,
        "action": action, "requires": list(requires),
        "expect": {"final_state": final, "checks": PRE, "device_writes": writes,
                   "baseline_after": baseline},
    })  # fmt: skip


class Lab:
    """The fabric as commit ids per switch and one config hash; each applied change adds a
    commit, a cancelled one adds a second and restores the hash."""

    name = "fake"

    def __init__(self):
        self.calls, self.env, self.commit, self.hash = [], None, 0, "baseline"
        self.pending: dict[str, int] = {}

    def write(self, config: str | None = None) -> None:
        self.commit += 1
        self.hash = config or f"config-{self.commit}"

    def reset(self):
        self.calls.append("reset")
        self.hash = "baseline"

    def start(self, env):
        self.calls.append(("start", dict(env)))
        self.env = dict(env)

    def stop(self):
        self.calls.append("stop")
        self.env = None

    def kill_change_agent(self):
        self.calls.append("kill")

    def scenario_env(self, scenario):
        return {}

    def commits(self):
        return {"leaf1": list(range(1, self.commit + 1))}

    def config_hash(self):
        return self.hash

    def holding(self, change_id):
        """Switches still holding an unconfirmed commit of this change; one poll each."""
        left = self.pending.get(change_id, 0)
        self.pending[change_id] = max(left - 1, 0)
        return ["leaf2"] if left else []

    def ping(self, host, target, seconds):
        self.calls.append(("ping", host, target, seconds))
        return {"sent": 1300, "received": 1291, "lost": 9}

    @contextmanager
    def manual_edit(self):
        self.calls.append("edit")
        self.write()
        yield
        self.calls.append("edit undone")

    def snapshot(self, out_dir):
        path = out_dir / "final-snapshot.json"
        path.write_text("{}")
        return path


class Agent:
    """A change agent that plans every sentence, refuses those in `refuse`, confirms an approved
    change unless fabric-rw runs with a fault, and rolls it back if it does."""

    def __init__(self, root: Path, lab: Lab, refuse=()):
        self.root, self.lab, self.refuse, self.sent = root, lab, set(refuse), []
        self.dies_after_apply = False  # S02: the agent is killed before it can check

    def _move(self, record, *states, **fields):
        for state in states:
            record = records.move(self.root, record, state, **fields)
        return record

    def change(self, request):
        self.sent.append(("change", request))
        task_id = str(uuid.uuid4())
        record = records.new(self.root, change_id=str(uuid.uuid7()), task_id=task_id,
                             context_id="ctx", requester="corpus", request=request,
                             brain="scripted")  # fmt: skip
        p1 = {"status": "fail" if request in self.refuse else "pass", "reasons": [],
              "summary": "vlan_in_use" if request in self.refuse else "ok"}  # fmt: skip
        record = self._move(record, State.PLANNING, p1=p1, p2={"status": "pass"})
        if request in self.refuse:
            self._move(record, State.REJECTED, reason="P1 failed")
            return task_id
        verdict = {"verdict": "PASS", "checks": [{"id": f"P{n}", "status": "pass"}
                                                 for n in (1, 3, 4, 5)]}  # fmt: skip
        self._move(record, State.PRECHECK, State.AWAITING_APPROVAL, precheck=verdict,
                   plan_hash="9f2c" * 16)  # fmt: skip
        return task_id

    def answer(self, record, answer):
        self.sent.append(("answer", answer))
        if answer["decision"] == "reject":
            self._move(record, State.REJECTED)
        elif answer["plan_hash"] == record.plan_hash[:12]:
            record = self._move(record, State.APPLYING, State.VERIFYING)
            self.lab.write()
            if self.lab.env and self.lab.env.get("VCA_FAULT"):
                post = {"verdict": "FAIL", "checks": [{"id": "C3", "status": "fail"}]}
                self._move(record, State.ROLLING_BACK, State.ROLLED_BACK, postcheck=post)
                self.lab.write("baseline")
            elif not self.dies_after_apply:
                post = {"verdict": "PASS", "checks": [{"id": "C4", "status": "pass"}]}
                self._move(record, State.CONFIRMING, State.CONFIRMED, postcheck=post)

    def drift(self):
        self.sent.append(("drift",))
        return {
            "verdict": "FAIL",
            "checks": [
                {"id": "leaf1", "status": "pass", "summary": "matches the SoT"},
                {
                    "id": "leaf2",
                    "status": "fail",
                    "summary": f"1 leaf differs from the SoT: {HAND}",
                },
            ],
        }


@pytest.fixture
def root(tmp_path):
    (tmp_path / "run" / "changes").mkdir(parents=True)
    return tmp_path


def go(root, lab, agent, scenarios, **kwargs):
    now = [0.0]

    def sleep(seconds):  # time moves only when the runner waits; S02's thread gets a real moment
        now[0] += seconds
        time.sleep(0.005)

    out = runner.run(root, lab, agent, scenarios, root / "run" / "corpus" / "t", sleep=sleep,
                     clock=lambda: now[0], **kwargs)  # fmt: skip
    return out, {p.stem: json.loads(p.read_text()) for p in sorted(out.glob("S*.json"))}


def test_a_run_resets_first_and_last_and_writes_one_result_each_plus_metrics(root):
    lab = Lab()
    out, found = go(root, lab, Agent(root, lab), [scenario("S03"), scenario("S04")])
    assert lab.calls[0] == "stop" and lab.calls[1] == "reset"
    assert lab.calls[-2:] == ["stop", "reset"]
    assert list(found) == ["S03", "S04"]
    assert found["S03"]["final_state"] == "CONFIRMED" and found["S03"]["error"] is None
    assert found["S03"]["checks"]["P1"]["status"] == "pass"
    assert found["S03"]["checks"]["C4"]["status"] == "pass"
    assert found["S03"]["device_writes"] is True and found["S03"]["baseline_after"] is False
    metrics = json.loads((out / "metrics.json").read_text())
    assert metrics["backend"] == "fake"
    assert set(metrics["timings"]) == {"S03", "S04"}
    assert set(metrics["timings"]["S03"]) == {
        "intent_to_plan",
        "plan_to_approval",
        "apply_to_verdict",
        "verdict_to_confirm",
    }
    assert (out / "final-snapshot.json").exists()


def test_services_restart_only_when_the_fault_switch_changes(root):
    lab = Lab()
    go(root, lab, Agent(root, lab), [
        scenario("S01", env={"VCA_FAULT": "rt_mismatch"}, final="ROLLED_BACK", baseline=True),
        scenario("S03"), scenario("S04")])  # fmt: skip
    starts = [c[1] for c in lab.calls if isinstance(c, tuple) and c[0] == "start"]
    assert starts == [
        {"VCA_APPROVAL_TIMEOUT": "10", "VCA_FAULT": "rt_mismatch", "VCA_LAB_FAULTS": "1"},
        {"VCA_APPROVAL_TIMEOUT": "10"}]  # fmt: skip


def test_a_rolled_back_change_wrote_and_ends_where_it_began(root):
    lab = Lab()
    _, found = go(
        root,
        lab,
        Agent(root, lab),
        [scenario("S01", env={"VCA_FAULT": "rt_mismatch"}, final="ROLLED_BACK", baseline=True)],
    )
    assert found["S01"]["final_state"] == "ROLLED_BACK"
    assert found["S01"]["device_writes"] is True and found["S01"]["baseline_after"] is True
    assert found["S01"]["checks"]["C3"]["status"] == "fail"


@pytest.mark.parametrize(
    ("approval", "answers", "final"),
    [("approve", [{"decision": "approve", "plan_hash": "9f2c9f2c9f2c"}], "CONFIRMED"),
     ("reject", [{"decision": "reject"}], "REJECTED"),
     ("wrong_hash", [{"decision": "approve", "plan_hash": "0f2c9f2c9f2c"}], "AWAITING_APPROVAL")],
)  # fmt: skip
def test_each_approval_sends_its_answer(root, approval, answers, final):
    lab = Lab()
    agent = Agent(root, lab)
    _, found = go(root, lab, agent, [scenario("S14", approval=approval)], wait=5)
    assert [a for kind, *a in agent.sent if kind == "answer"] == [[a] for a in answers]
    assert found["S14"]["final_state"] == final


def test_with_no_answer_the_runner_waits_for_the_change_to_settle_and_says_when_it_does_not(root):
    lab = Lab()
    _, found = go(root, lab, Agent(root, lab), [scenario("S15", approval="none")], wait=5)
    assert found["S15"]["final_state"] == "AWAITING_APPROVAL"
    assert found["S15"]["error"] == "the change did not settle in 5 s"
    assert found["S15"]["device_writes"] is False


def test_a_change_refused_at_plan_time_needs_no_answer(root):
    lab = Lab()
    agent = Agent(root, lab, refuse={WEB})
    _, found = go(root, lab, agent, [scenario("S09", approval="none", final="REJECTED",
                                              writes=False)])  # fmt: skip
    assert found["S09"]["final_state"] == "REJECTED" and found["S09"]["device_writes"] is False
    assert found["S09"]["checks"]["P1"]["summary"] == "vlan_in_use"
    assert [s[0] for s in agent.sent] == ["change"]


def test_a_backend_may_add_settings_for_one_scenario_and_services_restart_around_it(root):
    lab = Lab()
    lab.scenario_env = lambda s: {"VCA_ROLLBACK_SECONDS": "5"} if s.id == "S04" else {}
    go(root, lab, Agent(root, lab), [scenario("S03"), scenario("S04"), scenario("S05")])
    starts = [c[1] for c in lab.calls if isinstance(c, tuple) and c[0] == "start"]
    assert starts == [{"VCA_APPROVAL_TIMEOUT": "10"},
                      {"VCA_APPROVAL_TIMEOUT": "10", "VCA_ROLLBACK_SECONDS": "5"},
                      {"VCA_APPROVAL_TIMEOUT": "10"}]  # fmt: skip


def test_s02_kills_the_agent_after_apply_and_restarts_it_once_the_devices_let_go(root):
    lab = Lab()
    agent = Agent(root, lab)

    def kill():
        lab.calls.append("kill")
        change = records.all_records(root)[-1]
        lab.pending[change.change_id] = 3  # the devices hold the commit for three more polls

    lab.kill_change_agent = kill
    agent.dies_after_apply = True
    _, found = go(root, lab, agent, [scenario("S02", action="kill_change_agent_after_apply",
                                              final="ROLLED_BACK_BY_DEVICE", baseline=True)],
                  wait=60)  # fmt: skip
    after_kill = lab.calls[lab.calls.index("kill") + 1 :]
    assert after_kill[0] == ("start", {"VCA_APPROVAL_TIMEOUT": "10"})
    assert found["S02"]["final_state"] == "VERIFYING"  # the fake agent never reconciles
    assert lab.pending[found["S02"]["change_id"]] == 0


def test_s06_pings_through_the_drain_and_records_the_loss(root):
    lab = Lab()
    out, found = go(root, lab, Agent(root, lab), [scenario("S06", request="drain spine1",
                                                           action="continuous_ping")])  # fmt: skip
    assert ("ping", "h1", "10.100.0.12", runner.DRAIN_SECONDS) in lab.calls
    assert found["S06"]["drain"] == {"sent": 1300, "received": 1291, "lost": 9}
    assert json.loads((out / "metrics.json").read_text())["drain"] == found["S06"]["drain"]


def test_s16_edits_by_hand_then_asks_for_drift(root):
    lab = Lab()
    agent = Agent(root, lab)
    _, found = go(root, lab, agent, [scenario("S16", request=None, approval="none",
                                              action="manual_edit", final="DRIFT_REPORTED",
                                              writes=None)])  # fmt: skip
    assert lab.calls.index("edit") < lab.calls.index("edit undone")
    assert agent.sent == [("drift",)]
    assert found["S16"]["final_state"] == "DRIFT_REPORTED"
    assert found["S16"]["checks"]["leaf2"]["status"] == "fail"


def test_a_scenario_whose_requirement_did_not_pass_is_skipped_with_the_reason(root):
    lab = Lab()
    agent = Agent(root, lab, refuse={WEB})
    _, found = go(root, lab, agent, [scenario("S03"), scenario("S05", requires=["S03"])])
    assert found["S05"]["error"] == "skipped: S03 did not pass"
    assert [s for s in agent.sent if s[0] == "change"] == [("change", WEB)]


def test_a_failing_scenario_is_recorded_and_the_run_still_cleans_up(root):
    lab = Lab()
    agent = Agent(root, lab)

    def broken(request):
        raise runner.RunnerError("cannot reach the change agent")

    agent.change = broken
    _, found = go(root, lab, agent, [scenario("S03"), scenario("S04")])
    assert found["S03"]["error"] == "cannot reach the change agent"
    assert "S04" in found and lab.calls[-2:] == ["stop", "reset"]


def test_timings_come_from_the_record():
    day = "2026-12-20T04:"
    stamps = {"RECEIVED": f"{day}33:46.206+00:00", "PRECHECK": f"{day}33:47.402+00:00",
              "APPLYING": f"{day}33:52.762+00:00", "CONFIRMING": f"{day}34:08.623+00:00",
              "CONFIRMED": f"{day}34:08.863+00:00"}  # fmt: skip
    assert runner.timings(stamps) == {
        "intent_to_plan": 1.196,
        "plan_to_approval": 5.36,
        "apply_to_verdict": 15.861,
        "verdict_to_confirm": 0.24,
    }


def test_requirements_are_added_before_the_scenarios_asked_for():
    corpus = [scenario("S03"), scenario("S04"), scenario("S05", requires=["S03", "S04"]),
              scenario("S08", requires=["S04"]), scenario("S12", requires=["S08"])]  # fmt: skip
    assert [s.id for s in runner.select(corpus, ["S12"])] == ["S04", "S08", "S12"]
    assert [s.id for s in runner.select(corpus, [])] == ["S03", "S04", "S05", "S08", "S12"]
    with pytest.raises(runner.RunnerError, match="no scenario S99"):
        runner.select(corpus, ["S99"])


def test_a_write_the_commit_list_misses_still_counts_by_the_config_hash(root):
    lab = Lab()
    agent = Agent(root, lab)
    answer = agent.answer

    def sneaky(record, given):
        answer(record, given)
        lab.hash = "changed without a commit entry"

    agent.answer = sneaky
    _, found = go(root, lab, agent, [scenario("S14", approval="reject", final="REJECTED",
                                              writes=False)])  # fmt: skip
    assert found["S14"]["commits"]["before"] == found["S14"]["commits"]["after"]
    assert found["S14"]["device_writes"] is True and found["S14"]["baseline_after"] is False


def test_the_drain_loss_is_read_only_once_the_ping_has_finished(root):
    lab = Lab()
    ping = lab.ping

    def slow(host, target, seconds):
        time.sleep(0.2)  # a real ping outlasts the change; the runner must wait for its count
        return ping(host, target, seconds)

    lab.ping = slow
    _, found = go(root, lab, Agent(root, lab), [scenario("S06", request="drain spine1",
                                                         action="continuous_ping")])  # fmt: skip
    assert found["S06"]["drain"] == {"sent": 1300, "received": 1291, "lost": 9}


def test_a_sim_run_works_in_its_own_root_so_the_lab_s_sot_and_records_stay_as_they_are(tmp_path):
    lab = tmp_path / "repo"
    (lab / "sot" / "services").mkdir(parents=True)
    for name in ("fabric.yaml", "baseline.yaml"):
        (lab / "sot" / name).write_text((REPO / "sot" / name).read_text())
    (lab / "sot" / "services" / "web.yaml").write_text("name: web\n")  # the lab runs web
    (lab / ".secrets").mkdir()
    work = runner.sim_root(lab)
    assert work == lab / "run" / "sim-root"
    assert (work / "sot" / "fabric.yaml").read_text() == (REPO / "sot" / "fabric.yaml").read_text()
    assert (work / ".secrets").resolve() == (lab / ".secrets").resolve()
    (work / "sot" / "services" / "web.yaml").unlink()  # what the simulated reset does
    assert (lab / "sot" / "services" / "web.yaml").exists()
    assert runner.sim_root(lab) == work  # a second run reuses it


def test_a_sim_run_without_secrets_says_how_to_make_them(tmp_path):
    (tmp_path / "sot").mkdir()
    with pytest.raises(runner.RunnerError, match="make secrets"):
        runner.sim_root(tmp_path)
