"""The change agent over real HTTP: a streaming a2a-sdk client on one side; fake fabric-rw and
fabric-ro MCP servers and a fake verifier on the other. The fakes keep fabric-rw's apply.json the
way the real server does, record every call with its headers, and do what BEHAVIOR says. No
device is reached; the brain is the scripted one."""

import asyncio
import contextlib
import getpass
import json
import re
import shutil
import time
import uuid
from pathlib import Path

import httpx
import pytest
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_data_parts, get_text_parts, new_data_part, new_task, new_text_part
from a2a.server.agent_execution import AgentExecutor
from a2a.server.tasks import TaskUpdater
from a2a.types import GetTaskRequest, Message, Role, SendMessageRequest, TaskState
from local_servers import free_port, recording, serve
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel
from typer.testing import CliRunner

from vca import intent as intents
from vca import plans, sot
from vca.agents.change import app as change_app
from vca.agents.change import records
from vca.agents.change.executor import ChangeExecutor
from vca.agents.verifier import app as verifier_app
from vca.changeset import plan_hash
from vca.cli import vca
from vca.mcp_servers import auth, fabric_common
from vca.mcp_servers.fabric_rw import ChangeRecord, Check, PlanResult
from vca.render import services

REPO = Path(__file__).resolve().parents[2]
RW, RO, KEY = "c" * 64, "d" * 64, "e" * 64  # test values, never in .secrets/ of the repo
SNAPSHOT = "01a29200-0000-7000-8000-000000000001"
WEB = "create segment web vlan 100 on leaf1 ethernet-1/1 and leaf2 ethernet-1/1"
CALLS: list[tuple] = []
SEEN: list[dict] = []
BEHAVIOR: dict = {}
ROOT: list[Path] = []


def apply_json(change_id: str) -> Path:
    return ROOT[0] / "run" / "changes" / change_id / "apply.json"


def write_state(change_id: str, state: str) -> ChangeRecord:
    record = ChangeRecord(
        change_id=change_id,
        state=state,
        plan_hash="",
        devices=["leaf1", "leaf2"],
        timestamps={state: "now"},
    )
    apply_json(change_id).write_text(record.model_dump_json())
    return record


fake_rw = MCPServer(name="fake-fabric-rw")


@fake_rw.tool(name="plan_change")
def plan_change(intent: dict, change_id: str | None = None) -> PlanResult:
    CALLS.append(("plan_change", change_id))
    wanted = intents.parse_intent(intent)
    changeset = services.render(wanted, sot.load(ROOT[0]), None)
    diffs = {d: f"+ {d} mac-vrf {wanted.name}" for d in changeset.devices()}
    p1 = BEHAVIOR.get("p1", Check(status="pass", summary="P1 passed"))
    hashed = plan_hash(wanted, changeset, diffs) if p1.status == "pass" else ""
    ops = changeset.as_dicts() if p1.status == "pass" else []
    plans.save(
        ROOT[0],
        plans.Plan(
            change_id=change_id,
            intent=intent,
            ops=ops,
            plan_hash=hashed,
            p1=p1.model_dump(),
            p2={"status": "pass"},
            diffs=diffs,
        ),
    )
    return PlanResult(
        change_id=change_id,
        plan_hash=hashed,
        devices=sorted({o["device"] for o in ops}),
        p1=p1,
        p2=Check(status="pass", summary="P2 passed"),
        diffs=diffs,
    )


@fake_rw.tool(name="apply_change")
def apply_change(change_id: str, approval_token: str) -> ChangeRecord:
    CALLS.append(("apply_change", change_id, approval_token))
    plan = plans.load(ROOT[0], change_id)
    if not auth.verify(KEY, change_id, plan.plan_hash, approval_token):
        raise ToolError("the approval token does not match this plan")
    if BEHAVIOR.get("apply") == "fail":
        write_state(change_id, "ROLLED_BACK")
        raise ToolError("nothing applied: leaf2 refused the Set")
    return write_state(change_id, "VERIFYING")


@fake_rw.tool(name="confirm_change")
def confirm_change(change_id: str) -> ChangeRecord:
    CALLS.append(("confirm_change", change_id))
    return write_state(change_id, "CONFIRMED")


@fake_rw.tool(name="cancel_change")
def cancel_change(change_id: str) -> ChangeRecord:
    CALLS.append(("cancel_change", change_id))
    return write_state(change_id, "ROLLED_BACK")


class Commit(BaseModel):
    id: int
    status: str | None
    persist_id: str | None
    username: str | None
    started: str | None


class Pending(BaseModel):
    device: str
    pending: list[Commit]


class Diff(BaseModel):
    change_id: str
    differences: list[str]
    in_sync: bool


fake_ro = MCPServer(name="fake-fabric-ro")


@fake_ro.tool(name="pending_commits")
def pending_commits(device: str) -> Pending:
    CALLS.append(("pending_commits", device))
    ours = BEHAVIOR.get("pending", {}).get(device)
    commits = [Commit(id=7, status="pending", persist_id=ours, username="vca-rw", started=None)]
    return Pending(device=device, pending=commits if ours else [])


@fake_ro.tool(name="diff_changeset")
def diff_changeset(change_id: str) -> Diff:
    CALLS.append(("diff_changeset", change_id))
    ops = plans.load(ROOT[0], change_id).ops
    differences = [] if BEHAVIOR.get("in_sync") else [f"{o['device']} {o['path']}" for o in ops]
    return Diff(change_id=change_id, differences=differences, in_sync=not differences)


class FakeVerifier(AgentExecutor):
    """Answers each check with BEHAVIOR[kind]: PASS, FAIL or down."""

    async def execute(self, context, event_queue) -> None:
        data = get_data_parts(context.message.parts)[0]
        headers = context.call_context.state.get("headers", {})
        CALLS.append(("verifier", data["kind"], data, headers.get("traceparent")))
        await event_queue.enqueue_event(
            new_task(
                context.task_id,
                context.context_id,
                TaskState.TASK_STATE_SUBMITTED,
                history=[context.message],
            )
        )
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        mode = BEHAVIOR.get(data["kind"], "PASS")
        if mode == "down":
            await updater.failed(
                updater.new_agent_message([new_text_part("cannot reach fabric-ro")])
            )
            return
        failing = mode == "FAIL"
        checks = [
            {"id": "C1", "status": "pass", "summary": "running matches the plan"},
            {
                "id": "C3",
                "status": "fail" if failing else "pass",
                "summary": "leaf2 has no IMET route for VNI 10100",
            },
        ]
        verdict = {
            "kind": data["kind"],
            "change_id": data["change_id"],
            "verdict": mode,
            "checks": checks,
            "baseline_snapshot_id": SNAPSHOT,
            "evidence": {},
        }
        await updater.add_artifact([new_data_part(verdict), new_text_part(mode)], name="verdict")
        await updater.complete()

    async def cancel(self, context, event_queue) -> None:
        pass


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    root = tmp_path_factory.mktemp("root")
    ROOT[:] = [root]
    shutil.copytree(REPO / "sot", root / "sot")
    (root / ".secrets").mkdir()
    tokens = [
        {
            "client_id": "change-agent",
            "server": "fabric-rw",
            "scopes": ["fabric:write"],
            "token": RW,
        },
        {
            "client_id": "change-agent",
            "server": "fabric-ro",
            "scopes": ["fabric:read"],
            "token": RO,
        },
    ]
    (root / ".secrets" / "mcp_tokens.json").write_text(json.dumps({"tokens": tokens}))
    (root / ".secrets" / "approval_key").write_text(KEY + "\n")
    rw, ro, verifier, port = free_port(), free_port(), free_port(), free_port()
    up = [
        serve(recording(fabric_common.app(fake_rw), SEEN), rw),
        serve(recording(fabric_common.app(fake_ro), SEEN), ro),
        serve(verifier_app.app(FakeVerifier(), url=f"http://127.0.0.1:{verifier}/"), verifier),
    ]
    urls = {"fabric-rw": f"http://127.0.0.1:{rw}/mcp", "fabric-ro": f"http://127.0.0.1:{ro}/mcp"}
    url = f"http://127.0.0.1:{port}/"
    executor = ChangeExecutor(
        root, urls=urls, verifier_url=f"http://127.0.0.1:{verifier}/", approval_timeout=30
    )
    up.append(serve(change_app.app(executor, url=url), port))
    yield {
        "root": root,
        "url": url,
        "executor": executor,
        "urls": urls,
        "verifier": f"http://127.0.0.1:{verifier}/",
    }
    for server in up:
        server.should_exit = True


@pytest.fixture(autouse=True)
def fresh(world):
    CALLS.clear()
    SEEN.clear()
    BEHAVIOR.clear()
    world["executor"].timeout = 30
    for path in (world["root"] / "sot" / "services").glob("*.yaml"):
        path.unlink()


def talk(world, parts, task=None, metadata=None):
    """One message, streamed; returns the states streamed and the task as stored afterwards."""

    async def run():
        async with httpx.AsyncClient(timeout=60) as http:
            client = await create_client(
                world["url"], ClientConfig(httpx_client=http, streaming=True)
            )
            message = Message(
                role=Role.ROLE_USER,
                message_id=str(uuid.uuid4()),
                parts=parts,
                task_id=task.id if task else "",
                context_id=task.context_id if task else "",
            )
            message.metadata.update(metadata or {"requester": "operator-1"})
            states, task_id = [], task.id if task else ""
            async for response in client.send_message(SendMessageRequest(message=message)):
                kind = response.WhichOneof("payload")
                if kind == "task":
                    task_id = response.task.id
                    states.append(TaskState.Name(response.task.status.state))
                elif kind == "status_update":
                    states.append(TaskState.Name(response.status_update.status.state))
            stored = await client.get_task(GetTaskRequest(id=task_id))
            await client.close()
            return states, stored

    return asyncio.run(run())


def change(world, text=WEB, **metadata):
    states, task = talk(world, [new_text_part(text)], metadata=metadata or None)
    return states, task


def plan_of(task) -> dict:
    return get_data_parts(task.status.message.parts)[0]


def decide(world, task, decision, quoted=None):
    plan = plan_of(task)
    data = {
        "decision": decision,
        "change_id": plan["change_id"],
        "plan_hash": quoted if quoted is not None else plan["plan_hash"][:12],
    }
    return talk(world, [new_data_part(data)], task=task)


def record_of(world, change_id) -> dict:
    return records.load(world["root"], change_id).model_dump(mode="json")


def calls(name):
    return [c for c in CALLS if c[0] == name]


def test_the_card_names_the_change_agent_its_skills_and_streaming(world):
    found = httpx.get(world["url"] + ".well-known/agent-card.json", timeout=10).json()
    assert found["name"] == "VCA Change Agent" and found["capabilities"]["streaming"] is True
    assert [s["id"] for s in found["skills"]] == ["fabric-change", "fabric-status"]
    assert found["supportedInterfaces"] == [
        {"url": world["url"], "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
    ]
    assert change_app.card().supported_interfaces[0].url == "http://127.0.0.1:8301/"


def test_a_sentence_waits_for_approval_with_its_plan_then_ends_confirmed(world):
    states, task = change(world)
    assert states[-1] == "TASK_STATE_INPUT_REQUIRED" and "TASK_STATE_WORKING" in states
    plan = plan_of(task)
    assert set(plan) == {"change_id", "plan_hash", "summary", "device_diffs"}
    assert len(plan["plan_hash"]) == 64 and plan["plan_hash"][:12] in plan["summary"]
    assert set(plan["device_diffs"]) == {"leaf1", "leaf2"}
    assert record_of(world, plan["change_id"])["state"] == "AWAITING_APPROVAL"
    assert calls("apply_change") == []

    states, task = decide(world, task, "approve")
    assert task.status.state == TaskState.TASK_STATE_COMPLETED
    saved = get_data_parts(task.artifacts[-1].parts)[0]
    assert saved == record_of(world, plan["change_id"]) and saved["state"] == "CONFIRMED"
    assert set(saved["timestamps"]) == {
        "RECEIVED",
        "PLANNING",
        "PRECHECK",
        "AWAITING_APPROVAL",
        "APPLYING",
        "VERIFYING",
        "CONFIRMING",
        "CONFIRMED",
    }
    assert saved["approval"]["who"] == "operator-1"
    assert saved["approval"]["plan_hash"] == plan["plan_hash"]
    token = auth.sign(KEY, plan["change_id"], plan["plan_hash"])
    assert calls("apply_change") == [("apply_change", plan["change_id"], token)]
    assert calls("confirm_change") == [("confirm_change", plan["change_id"])]
    assert set(sot.load(world["root"]).services) == {"web"}
    pre, post = (c[2] for c in calls("verifier"))
    assert pre == {
        "kind": "precheck",
        "change_id": plan["change_id"],
        "intent": saved["intent"],
        "plan_hash": plan["plan_hash"],
        "changeset_ref": f"run/changes/{plan['change_id']}/plan.json",
    }
    assert post == {
        "kind": "postcheck",
        "change_id": plan["change_id"],
        "baseline_snapshot_id": SNAPSHOT,
        "expectations": "l2_segment:create",
    }


def test_one_trace_runs_through_every_call_of_a_change(world):
    _, task = change(world)
    decide(world, task, "approve")
    saved = record_of(world, plan_of(task)["change_id"])
    traces = {h["traceparent"].split("-")[1] for h in SEEN if "traceparent" in h}
    traces |= {c[3].split("-")[1] for c in calls("verifier")}
    assert traces == {saved["trace_id"]} and len(saved["trace_id"]) == 32
    assert {h.get("authorization") for h in SEEN} == {f"Bearer {RW}", f"Bearer {RO}"}


def test_a_reject_ends_rejected_and_nothing_is_applied(world):
    _, task = change(world)
    _, task = decide(world, task, "reject")
    assert task.status.state == TaskState.TASK_STATE_REJECTED
    saved = record_of(world, plan_of_first(task))
    assert saved["state"] == "REJECTED" and saved["approval"]["decision"] == "reject"
    assert calls("apply_change") == []


def plan_of_first(task) -> str:
    return get_data_parts(task.artifacts[-1].parts)[0]["change_id"]


def test_a_wrong_hash_is_refused_and_the_task_waits_on(world):
    _, task = change(world)
    change_id = plan_of(task)["change_id"]
    states, waiting = decide(world, task, "approve", quoted="0" * 12)
    assert waiting.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert "does not match" in get_text_parts(waiting.status.message.parts)[0]
    assert record_of(world, change_id)["state"] == "AWAITING_APPROVAL"
    assert calls("apply_change") == []
    _, done = decide(world, task, "approve")
    assert done.status.state == TaskState.TASK_STATE_COMPLETED


def test_silence_expires_the_change_and_a_late_approval_changes_nothing(world):
    world["executor"].timeout = 0.5
    _, task = change(world)
    change_id = plan_of(task)["change_id"]
    deadline = time.monotonic() + 10
    while record_of(world, change_id)["state"] != "EXPIRED":
        assert time.monotonic() < deadline, "the change did not expire"
        time.sleep(0.1)
    with contextlib.suppress(Exception):  # a2a may refuse a message to a finished task outright
        decide(world, task, "approve")
    assert record_of(world, change_id)["state"] == "EXPIRED"
    assert calls("apply_change") == []
    _, stored = talk_get(world, task)
    assert stored.status.state == TaskState.TASK_STATE_CANCELED


def talk_get(world, task):
    async def run():
        async with httpx.AsyncClient(timeout=30) as http:
            client = await create_client(world["url"], ClientConfig(httpx_client=http))
            stored = await client.get_task(GetTaskRequest(id=task.id))
            await client.close()
            return None, stored

    return asyncio.run(run())


def test_a_failed_postcheck_cancels_and_explains(world):
    BEHAVIOR["postcheck"] = "FAIL"
    _, task = change(world)
    _, task = decide(world, task, "approve")
    assert task.status.state == TaskState.TASK_STATE_FAILED
    saved = record_of(world, plan_of_first(task))
    assert saved["state"] == "ROLLED_BACK" and "C3" in saved["explanation"]
    assert calls("cancel_change") and calls("confirm_change") == []
    assert sot.load(world["root"]).services == {}


def test_a_postcheck_that_cannot_run_cancels_too(world):
    BEHAVIOR["postcheck"] = "down"
    _, task = change(world)
    _, task = decide(world, task, "approve")
    saved = record_of(world, plan_of_first(task))
    assert saved["state"] == "ROLLED_BACK" and "post-check could not run" in saved["reason"]
    assert calls("confirm_change") == []


def test_a_failed_apply_ends_rolled_back_without_a_postcheck(world):
    BEHAVIOR["apply"] = "fail"
    _, task = change(world)
    _, task = decide(world, task, "approve")
    saved = record_of(world, plan_of_first(task))
    assert saved["state"] == "ROLLED_BACK" and "leaf2 refused" in saved["reason"]
    assert [c[1] for c in calls("verifier")] == ["precheck"]


def test_p1_failing_rejects_before_the_precheck(world):
    BEHAVIOR["p1"] = Check(status="fail", summary="vlan 100 is in use", reasons=["vlan_in_use"])
    states, task = change(world, "create segment web2 vlan 100 on leaf1 ethernet-1/1")
    assert task.status.state == TaskState.TASK_STATE_REJECTED
    saved = get_data_parts(task.artifacts[-1].parts)[0]
    assert saved["state"] == "REJECTED" and "vlan_in_use" in saved["reason"]
    assert calls("verifier") == [] and calls("apply_change") == []


def test_a_failed_precheck_rejects(world):
    BEHAVIOR["precheck"] = "FAIL"
    _, task = change(world)
    assert task.status.state == TaskState.TASK_STATE_REJECTED
    assert get_data_parts(task.artifacts[-1].parts)[0]["precheck"]["verdict"] == "FAIL"


def test_a_sentence_the_brain_refuses_is_rejected_before_any_plan(world):
    _, task = change(world, "make me a sandwich")
    assert task.status.state == TaskState.TASK_STATE_REJECTED
    assert (
        "I can only parse the documented commands" in get_text_parts(task.status.message.parts)[0]
    )
    assert get_data_parts(task.artifacts[-1].parts)[0]["state"] == "REJECTED"
    assert calls("plan_change") == []


def test_an_unknown_brain_is_refused_without_a_record(world):
    before = set((world["root"] / "run" / "changes").glob("*"))
    _, task = change(world, brain="gpt")
    assert task.status.state == TaskState.TASK_STATE_REJECTED
    assert "brain" in get_text_parts(task.status.message.parts)[0]
    assert set((world["root"] / "run" / "changes").glob("*")) == before


def test_the_status_skill_lists_changes_and_services(world):
    _, task = change(world)
    _, status = talk(world, [new_data_part({"kind": "status"})])
    assert status.status.state == TaskState.TASK_STATE_COMPLETED
    found = get_data_parts(status.artifacts[-1].parts)[0]
    mine = [c for c in found["changes"] if c["change_id"] == plan_of(task)["change_id"]]
    assert mine and mine[0]["state"] == "AWAITING_APPROVAL" and found["services"] == []


def left_behind(world, state: str, apply_state: str | None) -> str:
    """A change as a killed agent leaves it: the record in `state`, fabric-rw's in `apply_state`."""
    change_id = str(uuid.uuid7())
    plan_change(WEB_INTENT, change_id)
    record = records.new(
        world["root"],
        change_id=change_id,
        task_id="gone",
        context_id="gone",
        requester="operator-1",
        request=WEB,
        brain="scripted",
    )
    path = world["root"] / "run" / "changes" / change_id / "record.json"
    stored = plans.load(world["root"], change_id)
    path.write_text(
        json.dumps(
            record.model_dump(mode="json")
            | {
                "state": state,
                "changeset": stored.ops,
                "intent": WEB_INTENT,
                "plan_hash": stored.plan_hash,
            }
        )
    )
    if apply_state:
        write_state(change_id, apply_state)
    return change_id


WEB_INTENT = {
    "type": "l2_segment",
    "action": "create",
    "name": "web",
    "vlan": 100,
    "members": [
        {"device": "leaf1", "port": "ethernet-1/1"},
        {"device": "leaf2", "port": "ethernet-1/1"},
    ],
}


def restart(world):
    fresh_agent = ChangeExecutor(world["root"], urls=world["urls"], verifier_url=world["verifier"])
    asyncio.run(fresh_agent.startup())


def test_after_a_kill_the_devices_rollback_is_recorded_as_rolled_back_by_device(world):
    change_id = left_behind(world, "VERIFYING", "VERIFYING")
    restart(world)
    assert record_of(world, change_id)["state"] == "ROLLED_BACK_BY_DEVICE"
    assert ("cancel_change", change_id) in CALLS  # fabric-rw lets go of its lock


def test_after_a_kill_a_commit_still_pending_is_cancelled(world):
    change_id = left_behind(world, "VERIFYING", "VERIFYING")
    BEHAVIOR["pending"] = {"leaf1": change_id}
    restart(world)
    assert record_of(world, change_id)["state"] == "ROLLED_BACK"
    assert ("cancel_change", change_id) in CALLS


def test_after_a_kill_while_confirming_a_kept_change_is_confirmed(world):
    change_id = left_behind(world, "CONFIRMING", "CONFIRMED")
    restart(world)
    assert record_of(world, change_id)["state"] == "CONFIRMED"
    assert set(sot.load(world["root"]).services) == {"web"}


def test_after_a_kill_a_change_waiting_for_approval_expires(world):
    change_id = left_behind(world, "AWAITING_APPROVAL", None)
    restart(world)
    saved = record_of(world, change_id)
    assert saved["state"] == "EXPIRED" and "restarted" in saved["reason"]


def test_the_cli_plans_shows_and_approves_a_change_through_the_agent(world, monkeypatch):
    monkeypatch.chdir(world["root"])
    monkeypatch.setattr(vca, "CHANGE_AGENT_URL", world["url"])
    planned = CliRunner().invoke(vca.app, ["change", WEB, "--requester", "operator-2"])
    assert planned.exit_code == 0, planned.output
    change_id = re.search(r"vca approve (\S+) (\S+)", planned.output)
    assert change_id and "PRECHECK" in planned.output.splitlines()
    listed = CliRunner().invoke(vca.app, ["status"]).output
    assert f"{change_id[1]}  AWAITING_APPROVAL" in listed and "services: none" in listed
    approved = CliRunner().invoke(vca.app, ["approve", change_id[1], change_id[2]])
    assert approved.exit_code == 0, approved.output
    assert approved.output.splitlines()[-1] == f"change {change_id[1]} CONFIRMED"
    assert record_of(world, change_id[1])["approval"]["who"] == getpass.getuser()
    again = CliRunner().invoke(vca.app, ["approve", change_id[1], change_id[2]])
    assert again.exit_code == 1 and "is CONFIRMED, not waiting" in again.output


def test_the_cli_names_an_agent_that_is_down(world, monkeypatch):
    monkeypatch.chdir(world["root"])
    monkeypatch.setattr(vca, "CHANGE_AGENT_URL", f"http://127.0.0.1:{free_port()}/")
    result = CliRunner().invoke(vca.app, ["change", WEB])
    assert result.exit_code == 1 and "All connection attempts failed" in result.output


def test_a_request_from_a_browser_page_is_refused_before_any_record(world):
    before = set((world["root"] / "run" / "changes").glob("*"))
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "SendMessage",
        "params": {"message": {"role": "ROLE_USER", "messageId": "m1", "parts": [{"text": WEB}]}},
    }
    for kind in ("text/plain", "application/json"):
        got = httpx.post(
            world["url"],
            content=json.dumps(body),
            timeout=10,
            headers={"Origin": "https://evil.example", "Content-Type": kind, "A2A-Version": "1.0"},
        )
        assert got.status_code == 403
    assert set((world["root"] / "run" / "changes").glob("*")) == before


def test_a_request_over_1000_characters_is_refused_without_a_record(world):
    before = set((world["root"] / "run" / "changes").glob("*"))
    _, task = change(world, WEB + " " * 2 + "x" * 1000)
    assert task.status.state == TaskState.TASK_STATE_REJECTED
    assert "1000 characters" in get_text_parts(task.status.message.parts)[0]
    assert set((world["root"] / "run" / "changes").glob("*")) == before


def test_two_tasks_arriving_together_settle_a_left_behind_change_once(world):
    change_id = left_behind(world, "VERIFYING", "VERIFYING")
    agent = ChangeExecutor(world["root"], urls=world["urls"], verifier_url=world["verifier"])

    async def both():
        await asyncio.gather(agent._reconcile(), agent._reconcile())

    asyncio.run(both())
    assert record_of(world, change_id)["state"] == "ROLLED_BACK_BY_DEVICE"
    assert calls("cancel_change") == [("cancel_change", change_id)]
