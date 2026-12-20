"""Phase 8 check: the verifier on the lab, as `make services-up` runs it, sent A2A messages
directly with an a2a-sdk client.

Plans come from fabric-rw plan_change (validate and diff only). "Raw-applied" means applied as
vca-rw with commit confirmed through tx.py and never confirmed: each one is cancelled in a finally.
Tokens are looked up by name inside helpers, so a failing assert never prints one. The module starts
from an empty sot/services/ and ends with vca-lab reset.
"""

import asyncio
import uuid
from pathlib import Path

import httpx
import httpx2
import pytest
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_data_parts, get_text_parts, new_data_part
from a2a.types import Message, Role, SendMessageRequest, TaskState
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from vca import intent, plans, sot
from vca.changeset import plan_hash
from vca.cli import vca_dev, vca_lab
from vca.device import tx
from vca.mcp_servers.auth import load_tokens
from vca.render import services

REPO = Path(__file__).resolve().parents[2]
VERIFIER = "http://127.0.0.1:8302/"
WEB = {"type": "l2_segment", "action": "create", "name": "web", "vlan": 100,
       "members": [{"device": "leaf1", "port": "ethernet-1/1"},
                   {"device": "leaf2", "port": "ethernet-1/1"}]}  # fmt: skip
SPINE = {"type": "l2_segment", "action": "create", "name": "test", "vlan": 300,
         "members": [{"device": "spine1", "port": "ethernet-1/1"}]}  # S10  # fmt: skip


def plan_change(raw: dict) -> dict:
    """fabric-rw plan_change as the change agent calls it."""
    entries = load_tokens(REPO / ".secrets/mcp_tokens.json")
    token = next(
        t.token for t in entries if (t.client_id, t.server) == ("change-agent", "fabric-rw")
    )

    async def run():
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60)
        async with Client(streamable_http_client("http://127.0.0.1:8201/mcp", http_client=http),
                          read_timeout_seconds=60) as client:  # fmt: skip
            return await client.call_tool("plan_change", {"intent": raw})

    result = asyncio.run(run())
    assert not result.is_error, result.content[0].text
    return result.structured_content


def ask(data: dict):
    """One A2A message to the verifier; returns the finished task."""

    async def run():
        async with httpx.AsyncClient(timeout=180) as http:
            client = await create_client(VERIFIER, ClientConfig(httpx_client=http, streaming=False))
            message = Message(role=Role.ROLE_USER, message_id=str(uuid.uuid4()),
                              parts=[new_data_part(data)])  # fmt: skip
            async for response in client.send_message(SendMessageRequest(message=message)):
                task = response.task
            await client.close()
            return task

    return asyncio.run(run())


def verdict_of(task) -> dict:
    assert task.status.state == TaskState.TASK_STATE_COMPLETED, get_text_parts(
        task.status.message.parts
    )
    return get_data_parts(task.artifacts[0].parts)[0]


def precheck(change_id: str, raw: dict, hashed: str) -> dict:
    return verdict_of(ask({"kind": "precheck", "change_id": change_id, "intent": raw,
                           "changeset_ref": f"run/changes/{change_id}/plan.json",
                           "plan_hash": hashed}))  # fmt: skip


def postcheck(change_id: str, baseline: str) -> dict:
    return verdict_of(ask({"kind": "postcheck", "change_id": change_id,
                           "baseline_snapshot_id": baseline,
                           "expectations": "l2_segment:create"}))  # fmt: skip


def statuses(verdict: dict) -> dict[str, str]:
    return {c["id"]: c["status"] for c in verdict["checks"]}


def connect(node):
    return tx.GnmiDevice(vca_dev.gnmi_client(REPO, node, "vca-rw"))


def raw_applied(change_id: str, ops: list[dict], check):
    """Apply as commit confirmed, run `check`, then cancel: the fabric ends as it began."""
    change = tx.Transaction(change_id, ops, connect, REPO / "run")
    change.apply()
    try:
        return check()
    finally:
        change.cancel_all()


@pytest.fixture(scope="module", autouse=True)
def lab():
    assert sot.load(REPO).services == {}, "sot/services/ must be empty before this check"
    started = vca_lab.services_up(REPO)
    yield
    if started:
        vca_lab.services_down(REPO)
    vca_lab.reset(REPO)


@pytest.fixture(scope="module")
def web():
    """S03's plan and its pre-check, whose P5 snapshot is the web post-check's baseline."""
    plan = plan_change(WEB)
    return plan, precheck(plan["change_id"], WEB, plan["plan_hash"])


def test_1_the_card_is_served_with_protocol_version_1_0():
    card = httpx.get(VERIFIER + ".well-known/agent-card.json", timeout=10).json()
    assert card["name"] == "VCA Verifier"
    assert [i["protocolVersion"] for i in card["supportedInterfaces"]] == ["1.0"]


def test_2_the_precheck_for_s03_passes_and_names_a_snapshot(web):
    plan, found = web
    assert found["verdict"] == "PASS", found["checks"]
    assert statuses(found) == {"P1": "pass", "P3": "pass", "P4": "pass", "P5": "pass"}
    assert (REPO / "run" / "snapshots" / f"{found['baseline_snapshot_id']}.json").exists()
    assert found["evidence"]["plan_hash"] == plan["plan_hash"]


def test_3_the_precheck_for_s10_fails_p1_not_a_leaf():
    plan = plan_change(SPINE)
    found = precheck(plan["change_id"], SPINE, plan["plan_hash"])
    p1 = next(c for c in found["checks"] if c["id"] == "P1")
    assert found["verdict"] == "FAIL" and p1["status"] == "fail"
    assert "not_a_leaf" in p1["evidence"]["reasons"]


def test_4a_the_postcheck_after_a_raw_applied_web_passes(web):
    plan, pre = web
    stored = plans.load(REPO, plan["change_id"])
    change_id, baseline = plan["change_id"], pre["baseline_snapshot_id"]
    found = raw_applied(change_id, stored.ops, lambda: postcheck(change_id, baseline))
    assert found["verdict"] == "PASS", [c for c in found["checks"] if c["status"] == "fail"]
    assert statuses(found)["C1"] == "pass" and statuses(found)["C4"] == "pass"


def test_4b_the_postcheck_after_a_raw_applied_rt_mismatch_fails_c3_and_c4():
    current = sot.load(REPO)
    wanted = intent.parse_intent(WEB)
    faulted = services.render(wanted, current, "rt_mismatch")
    change_id = str(uuid.uuid7())
    hashed = plan_hash(wanted, faulted, {})
    plans.save(REPO, plans.Plan(change_id=change_id, intent=WEB, ops=faulted.as_dicts(),
                                plan_hash=hashed, p1={}, p2={}, diffs={}))  # fmt: skip
    pre = precheck(change_id, WEB, hashed)  # a fresh baseline: web's cancel is history now
    assert pre["verdict"] == "PASS", pre["checks"]
    found = raw_applied(change_id, faulted.as_dicts(),
                        lambda: postcheck(change_id, pre["baseline_snapshot_id"]))  # fmt: skip
    failed = {c["id"] for c in found["checks"] if c["status"] == "fail"}
    assert found["verdict"] == "FAIL" and {"C3", "C4"} <= failed
    assert statuses(found)["C1"] == "pass"  # the faulted ChangeSet is exactly what runs
