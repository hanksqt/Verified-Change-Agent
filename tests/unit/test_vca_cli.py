import json
import shutil
from pathlib import Path

import pytest
import yaml
from a2a.helpers import get_data_parts, get_text_parts, new_data_part, new_text_part
from a2a.types import Artifact, Message, Role, Task, TaskState, TaskStatus
from typer.testing import CliRunner

from vca import sot
from vca.agents.change import records
from vca.agents.change.statemachine import State
from vca.checks import snapshot
from vca.checks.core import CheckResult
from vca.checks.probe import PingResult
from vca.cli import vca
from vca.device.jsonrpc import JsonRpcError
from vca.device.values import Entry

REPO = Path(__file__).resolve().parents[2]
INTENTS = REPO / "tests" / "fixtures" / "intents"
CHANGE = "01a29095-8caf-72c0-8f67-0447bb1fac41"
MINI = ["spine1", "leaf1", "leaf2"]  # recorded with services, and a Containerlab profile


class Prober:
    def ping(self, host, target):
        return PingResult(host, target, 3, 3)

    def ping_large(self, host, target):
        return PingResult(host, target, 1, 1)


@pytest.fixture
def lab(tmp_path, monkeypatch, recorded):
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(vca, "lab_reader", lambda root: recorded("services"))
    monkeypatch.setattr(vca, "prober", lambda fabric: Prober())
    monkeypatch.setattr(vca, "device_diffs", lambda root, cs: dict.fromkeys(cs.devices(), ""))
    return tmp_path


def invoke(*args):
    return CliRunner().invoke(vca.app, [str(a) for a in args])


def test_the_table_has_one_line_per_check():
    results = [
        CheckResult(id="P1", status="pass", summary="fits", evidence={}),
        CheckResult(id="P3", status="skip", summary="no diffs", evidence={}),
        CheckResult(id="C7", status="fail", summary="leaf3 moved", evidence={}),
    ]
    assert vca.table(results) == "P1  PASS  fits\nP3  SKIP  no diffs\nC7  FAIL  leaf3 moved"


def test_verify_pre_runs_p1_p3_p4_p5_and_writes_the_snapshot(lab):
    db = {"type": "l2_segment", "action": "create", "name": "db", "vlan": 300,
          "members": [{"device": "leaf1", "port": "ethernet-1/1"},
                      {"device": "leaf2", "port": "ethernet-1/1"}]}  # fmt: skip
    (lab / "db.yaml").write_text(yaml.safe_dump(db))
    done = invoke("verify", "pre", "db.yaml", "--profile", "mini", "--json")
    assert done.exit_code == 0, done.output
    results = json.loads(done.output)
    assert [(r["id"], r["status"]) for r in results] == [
        ("P1", "pass"), ("P3", "pass"), ("P4", "pass"), ("P5", "pass"),
    ]  # fmt: skip
    assert Path(results[3]["evidence"]["path"]).parent == lab / "run" / "snapshots"


def test_verify_pre_exits_1_when_a_check_fails(lab):
    done = invoke("verify", "pre", INTENTS / "web-create.yaml", "--profile", "mini")
    assert done.exit_code == 1
    assert "P1  FAIL  name_in_use: mac-web already exists on leaf1" in done.output


def baseline(lab, reader):
    before = sot.load(lab)  # no services yet: web is created after this snapshot
    return snapshot.save(snapshot.with_sot(snapshot.take(reader, before.fabric, MINI), before), lab)


def test_verify_post_passes_web_create_against_its_baseline(lab, recorded):
    path = baseline(lab, recorded("services"))
    (lab / "sot" / "services" / "web.yaml").write_text(  # what apply-raw records after the commit
        (INTENTS / "web-create.yaml").read_text() + "placement: [leaf1, leaf2]\n"
    )
    done = invoke("verify", "post", INTENTS / "web-create.yaml", "--baseline", path,
                  "--change-id", CHANGE)  # fmt: skip
    assert done.exit_code == 0, done.output
    assert [line[:8] for line in done.output.splitlines()] == [
        "C1  PASS", "C2  PASS", "C3  PASS", "C4  PASS", "C5  PASS", "C6  SKIP", "C7  PASS",
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--baseline", "missing.json", "--change-id", CHANGE], "no snapshot at missing.json"),
        (["--baseline", "missing.json", "--change-id", "nope"], "change id"),
    ],
)
def test_verify_post_refuses_a_missing_snapshot_or_a_bad_change_id(lab, args, message):
    done = invoke("verify", "post", INTENTS / "web-create.yaml", *args)
    assert done.exit_code == 1 and message in done.output


def test_an_intent_file_that_is_not_yaml_is_a_clear_error(lab):
    (lab / "bad.yaml").write_text("type: [unclosed")
    done = invoke("verify", "pre", "bad.yaml", "--profile", "mini")
    assert done.exit_code == 1 and "bad.yaml" in done.output


def test_verify_post_takes_the_newest_change_under_run_changes(lab, recorded, monkeypatch):
    path = baseline(lab, recorded("services"))
    for change in ("01a29095-0000-7000-8000-000000000000", CHANGE):
        (lab / "run" / "changes" / change).mkdir(parents=True)
    commits = recorded("services").read("leaf1", "commits")  # newest recorded id is 165
    ours = Entry({"id": "166"}, {"persist-id": CHANGE, "username": "vca-rw", "status": "complete"})
    after = recorded("services", answers={("leaf1", "commits"): [*commits, ours]})
    monkeypatch.setattr(vca, "lab_reader", lambda root: after)
    done = invoke("verify", "post", INTENTS / "web-create.yaml", "--baseline", path)
    assert done.exit_code == 0, done.output


def test_verify_post_without_a_change_id_or_a_change_is_refused(lab, recorded):
    path = baseline(lab, recorded("services"))
    done = invoke("verify", "post", INTENTS / "web-create.yaml", "--baseline", path)
    assert done.exit_code == 1 and "pass --change-id" in done.output


def test_a_baseline_without_the_sot_is_refused(lab, recorded):
    taken = snapshot.take(recorded("services"), sot.load(lab).fabric, MINI)
    path = snapshot.save(taken, lab)
    done = invoke("verify", "post", INTENTS / "web-create.yaml", "--baseline", path,
                  "--change-id", CHANGE)  # fmt: skip
    assert done.exit_code == 1 and "holds no SoT services" in done.output


def test_a_switch_that_cannot_diff_fails_p3_and_the_other_checks_still_run(lab, monkeypatch):
    def refuse(root, changeset):
        raise JsonRpcError("clab-vca-leaf2: connection refused")

    monkeypatch.setattr(vca, "device_diffs", refuse)
    done = invoke("verify", "pre", INTENTS / "app-create.yaml", "--profile", "mini")
    assert done.exit_code == 1
    lines = done.output.splitlines()
    assert (
        lines[1]
        == "P3  FAIL  P3 could not read the device diffs: clab-vca-leaf2: connection refused"
    )
    assert [line[:2] for line in lines] == ["P1", "P3", "P4", "P5"]


# The change commands: the agent behind `ask` is faked; the sim test drives the real one.

HASH = "3f1c9a7e5b2d" + "0" * 52
REQUEST = "create segment web vlan 100 on leaf1 ethernet-1/1 and leaf2 ethernet-1/1"


def task(state, *texts, data=None, artifact=None):
    parts = [new_text_part(t) for t in texts] + ([new_data_part(data)] if data else [])
    message = Message(role=Role.ROLE_AGENT, message_id="m1", parts=parts)
    found = Task(id="t1", context_id="c1", status=TaskStatus(state=state, message=message))
    if artifact is not None:
        found.artifacts.append(Artifact(artifact_id="a1", parts=[new_data_part(artifact)]))
    return found


class Agent:
    """Streams the lines it is given, then returns the task; `then` runs first (a record move)."""

    def __init__(self, lines=(), reply=None, then=None, error=None):
        self.lines, self.reply, self.then, self.error, self.calls = lines, reply, then, error, []

    async def __call__(
        self, url, parts, *, task_id="", context_id="", metadata=None, show, timeout
    ):
        self.calls.append(
            {
                "url": url,
                "text": get_text_parts(parts),
                "data": get_data_parts(parts),
                "task_id": task_id,
                "context_id": context_id,
                "metadata": metadata,
            }
        )
        if self.error:
            raise vca.AgentError(self.error)
        for line in self.lines:
            show(line)
        if self.then:
            self.then()
        return self.reply


@pytest.fixture
def ops(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def use(monkeypatch, agent):
    monkeypatch.setattr(vca, "ask", agent)
    return agent


def waiting(root, state=State.AWAITING_APPROVAL):
    """A change as the agent leaves it while it waits for an answer."""
    record = records.new(
        root,
        change_id=CHANGE,
        task_id="t1",
        context_id="c1",
        requester="hank",
        request=REQUEST,
        brain="scripted",
    )
    record = records.move(root, record, State.PLANNING, intent={"type": "l2_segment"})
    record = records.move(root, record, State.PRECHECK, plan_hash=HASH)
    to = State.AWAITING_APPROVAL if state != State.REJECTED else State.REJECTED
    record = records.move(root, record, to, summary="Creates segment web on leaf1 and leaf2.")
    if state == State.EXPIRED:
        record = records.move(root, record, State.EXPIRED, reason="no answer in 300 s")
    return record


def ends(root, *states):
    def move():
        record = records.load(root, CHANGE)
        for state in states:
            record = records.move(root, record, state)

    return move


def test_vca_change_sends_the_sentence_and_shows_the_plan_with_its_approve_line(ops, monkeypatch):
    agent = use(
        monkeypatch,
        Agent(
            lines=[
                f"change {CHANGE} received",
                "PLANNING",
                "PRECHECK",
                f"Creates segment web.\nApprove: vca approve {CHANGE} {HASH[:12]}",
            ],
            reply=task(TaskState.TASK_STATE_INPUT_REQUIRED, "Creates segment web."),
        ),
    )
    result = invoke("change", REQUEST, "--requester", "hank")
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[1:3] == ["PLANNING", "PRECHECK"]
    assert f"vca approve {CHANGE} {HASH[:12]}" in result.output
    assert agent.calls == [
        {
            "url": "http://127.0.0.1:8301/",
            "text": [REQUEST],
            "data": [],
            "task_id": "",
            "context_id": "",
            "metadata": {"brain": "scripted", "requester": "hank"},
        }
    ]


def test_vca_change_takes_the_claude_brain_and_refuses_any_other(ops, monkeypatch):
    agent = use(monkeypatch, Agent(reply=task(TaskState.TASK_STATE_INPUT_REQUIRED, "ok")))
    assert invoke("change", REQUEST, "--brain", "claude").exit_code == 0
    assert agent.calls[0]["metadata"]["brain"] == "claude"
    assert invoke("change", REQUEST, "--brain", "gpt").exit_code == 2
    assert len(agent.calls) == 1


def test_a_rejected_change_exits_1_with_the_reason(ops, monkeypatch):
    use(
        monkeypatch,
        Agent(
            lines=["P1 failed: vlan_in_use"],
            reply=task(TaskState.TASK_STATE_REJECTED, "P1 failed: vlan_in_use"),
        ),
    )
    result = invoke("change", REQUEST)
    assert result.exit_code == 1 and "vlan_in_use" in result.output


def test_an_agent_that_is_down_is_a_one_line_error(ops, monkeypatch):
    use(monkeypatch, Agent(error="cannot reach http://127.0.0.1:8301/: run make services-up"))
    result = invoke("change", REQUEST)
    assert result.exit_code == 1
    assert result.output == "vca: cannot reach http://127.0.0.1:8301/: run make services-up\n"


def test_vca_approve_answers_the_changes_task_with_the_hash_typed(ops, monkeypatch):
    waiting(ops)
    agent = use(
        monkeypatch,
        Agent(
            lines=["APPLYING", "VERIFYING", "CONFIRMING", f"change {CHANGE} CONFIRMED"],
            reply=task(TaskState.TASK_STATE_COMPLETED, f"change {CHANGE} CONFIRMED"),
            then=ends(ops, State.APPLYING, State.VERIFYING, State.CONFIRMING, State.CONFIRMED),
        ),
    )
    result = invoke("approve", CHANGE, HASH[:12], "--requester", "hank")
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[-1] == f"change {CHANGE} CONFIRMED"
    assert agent.calls == [
        {
            "url": "http://127.0.0.1:8301/",
            "text": [],
            "data": [{"decision": "approve", "change_id": CHANGE, "plan_hash": HASH[:12]}],
            "task_id": "t1",
            "context_id": "c1",
            "metadata": {"requester": "hank"},
        }
    ]


def test_an_approval_that_ends_rolled_back_exits_1(ops, monkeypatch):
    waiting(ops)
    use(
        monkeypatch,
        Agent(
            reply=task(TaskState.TASK_STATE_FAILED, "rolled back"),
            then=ends(ops, State.APPLYING, State.ROLLING_BACK, State.ROLLED_BACK),
        ),
    )
    assert invoke("approve", CHANGE, HASH[:12]).exit_code == 1


def test_a_wrong_hash_exits_1_and_the_change_still_waits(ops, monkeypatch):
    waiting(ops)
    use(
        monkeypatch,
        Agent(
            lines=["plan hash '000000000000' does not match this change's plan"],
            reply=task(TaskState.TASK_STATE_INPUT_REQUIRED, "does not match"),
        ),
    )
    result = invoke("approve", CHANGE, "000000000000")
    assert result.exit_code == 1 and "does not match" in result.output
    assert records.load(ops, CHANGE).state == State.AWAITING_APPROVAL


def test_vca_reject_sends_reject_and_exits_0_when_the_change_ends_rejected(ops, monkeypatch):
    waiting(ops)
    agent = use(
        monkeypatch,
        Agent(
            reply=task(TaskState.TASK_STATE_REJECTED, "rejected"), then=ends(ops, State.REJECTED)
        ),
    )
    assert invoke("reject", CHANGE).exit_code == 0
    assert agent.calls[0]["data"] == [{"decision": "reject", "change_id": CHANGE}]


@pytest.mark.parametrize("command", [["approve", CHANGE, HASH[:12]], ["reject", CHANGE]])
def test_a_change_that_no_longer_waits_is_not_sent(ops, monkeypatch, command):
    waiting(ops, State.EXPIRED)
    agent = use(monkeypatch, Agent())
    result = invoke(*command)
    assert result.exit_code == 1 and agent.calls == []
    assert result.output == f"vca: change {CHANGE} is EXPIRED, not waiting for an answer\n"


@pytest.mark.parametrize(
    ("change_id", "message"),
    [(CHANGE, f"no record for change {CHANGE}"), ("../../etc", "change id must be a UUIDv7")],
)
def test_approve_and_show_refuse_a_change_with_no_record_or_a_bad_id(
    ops, monkeypatch, change_id, message
):
    agent = use(monkeypatch, Agent())
    for command in (["approve", change_id, HASH[:12]], ["show", change_id]):
        result = invoke(*command)
        assert result.exit_code == 1 and message in result.output
    assert agent.calls == []


def test_vca_show_prints_the_state_hash_and_summary_and_json_prints_the_record(ops):
    waiting(ops)
    result = invoke("show", CHANGE)
    assert result.exit_code == 0
    for line in (
        f"change     {CHANGE}",
        "state      AWAITING_APPROVAL",
        f"plan hash  {HASH}",
        "summary    Creates segment web on leaf1 and leaf2.",
        f"request    {REQUEST}",
    ):
        assert line in result.output.splitlines()
    shown = json.loads(invoke("show", CHANGE, "--json").output)
    assert shown == records.load(ops, CHANGE).model_dump(mode="json")


def test_vca_show_lists_the_states_in_the_order_they_happened(ops):
    waiting(ops)  # records keep their timestamps sorted by name, not by time
    lines = [line.split()[-1] for line in invoke("show", CHANGE).output.splitlines()
             if line.startswith("  ")]  # fmt: skip
    assert lines == ["RECEIVED", "PLANNING", "PRECHECK", "AWAITING_APPROVAL"]


def test_vca_list_prints_one_line_per_change_oldest_first(ops):
    assert invoke("list").output == "no changes yet\n"
    waiting(ops)
    (line,) = invoke("list").output.splitlines()
    assert line.startswith(f"{CHANGE}  AWAITING_APPROVAL ") and line.endswith(REQUEST[:60])


def test_vca_status_asks_the_agent_and_shows_open_changes_and_services(ops, monkeypatch):
    found = {
        "changes": [
            {
                "change_id": CHANGE,
                "state": "AWAITING_APPROVAL",
                "request": REQUEST,
                "updated": "2026-12-19T10:00:00Z",
            },
            {
                "change_id": "01a29095-8caf-72c0-8f67-0447bb1fac42",
                "state": "CONFIRMED",
                "request": "old",
                "updated": "x",
            },
        ],
        "services": ["app", "web"],
    }
    agent = use(monkeypatch, Agent(reply=task(TaskState.TASK_STATE_COMPLETED, artifact=found)))
    result = invoke("status")
    assert result.exit_code == 0
    assert result.output.splitlines() == [
        f"{CHANGE}  AWAITING_APPROVAL  {REQUEST}",
        "services: app, web",
    ]
    assert agent.calls[0]["data"] == [{"kind": "status"}]


def test_vca_status_with_nothing_open_says_so(ops, monkeypatch):
    use(
        monkeypatch,
        Agent(reply=task(TaskState.TASK_STATE_COMPLETED, artifact={"changes": [], "services": []})),
    )
    assert invoke("status").output.splitlines() == ["no change in progress", "services: none"]


def test_vca_drift_asks_the_verifier_and_exits_1_on_a_refusal_or_drift(ops, monkeypatch):
    agent = use(
        monkeypatch,
        Agent(lines=["drift is not served yet"], reply=task(TaskState.TASK_STATE_REJECTED, "no")),
    )
    result = invoke("drift")
    assert result.exit_code == 1 and "drift is not served yet" in result.output
    assert agent.calls[0]["url"] == "http://127.0.0.1:8302/"
    assert agent.calls[0]["data"] == [{"kind": "drift"}]
    verdict = {
        "verdict": "FAIL",
        "checks": [
            {
                "id": "D1",
                "status": "fail",
                "summary": "leaf2 /interface[name=ethernet-1/1]/description",
            }
        ],
    }
    use(monkeypatch, Agent(reply=task(TaskState.TASK_STATE_COMPLETED, artifact=verdict)))
    result = invoke("drift")
    assert result.exit_code == 1
    assert result.output == "D1  FAIL  leaf2 /interface[name=ethernet-1/1]/description\n"
