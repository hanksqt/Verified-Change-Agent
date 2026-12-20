"""The verifier over real HTTP: an a2a-sdk client on one side, fake fabric-ro and probe MCP servers
on the other. The fakes answer from recorded reads and record each request's headers, so the tests
see the verifier's token and the trace context it forwards. No device is reached."""

import asyncio
import json
import shutil
import uuid
from pathlib import Path

import httpx
import pytest
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_data_parts, get_text_parts, new_data_part
from a2a.types import Message, Role, SendMessageRequest, TaskState
from local_servers import free_port, recording, serve
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel

from vca import plans
from vca.agents.verifier import app as verifier_app
from vca.agents.verifier.executor import VerifierExecutor
from vca.device.values import entries
from vca.mcp_servers import fabric_common

REPO = Path(__file__).resolve().parents[2]
RECORDED = REPO / "tests" / "fixtures" / "srl-26.7.2" / "services"
CHANGE = "01a29095-8caf-72c0-8f67-0447bb1fac41"
RO, PROBE = "a" * 64, "b" * 64  # test tokens, never in .secrets/ of the repo
SPINE = {"type": "l2_segment", "action": "create", "name": "test", "vlan": 300,
         "members": [{"device": "spine1", "port": "ethernet-1/1"}]}  # fmt: skip
TRACE, PARENT = "0af7651916cd43dd8448eb211c80319c", "b7ad6b7169203331"


class Entry(BaseModel):
    keys: dict[str, str]
    value: object


class State(BaseModel):
    device: str
    pattern: str
    entries: list[Entry]


fake_ro = MCPServer(name="fake-fabric-ro")
TOOL_CALLS: list[tuple[str, dict]] = []


@fake_ro.tool(name="get_state")
def get_state(device: str, path: str) -> State:
    """Recorded reads; spine2 was not recorded, so it answers like a switch that is down."""
    TOOL_CALLS.append(("get_state", {"device": device, "path": path}))
    recorded = RECORDED / f"{device}-{path}.json"
    if not recorded.exists():
        raise ToolError(f"{device} is not reachable")
    data = json.loads(recorded.read_text())
    found = entries([tuple(u) for u in data["updates"]], data["pattern"])
    return State(device=device, pattern=data["pattern"],
                 entries=[Entry(keys=e.keys, value=e.value) for e in found])  # fmt: skip


class Finding(BaseModel):
    device: str
    path: str
    change: str
    expected: object = None
    running: object = None


class Drift(BaseModel):
    devices: list[str]
    findings: list[Finding]
    in_sync: bool


HAND = "/interface[name=ethernet-1/1]/description"


@fake_ro.tool(name="find_drift")
def find_drift(profile: str) -> Drift:
    """leaf2 holds a description nobody planned; every other switch matches the SoT."""
    TOOL_CALLS.append(("find_drift", {"profile": profile}))
    return Drift(devices=["spine1", "spine2", "leaf1", "leaf2", "leaf3"], in_sync=False,
                 findings=[Finding(device="leaf2", path=HAND, change="added",
                                   running="set by hand")])  # fmt: skip


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    """A repo root with the SoT, the verifier's tokens and a stored plan, the fakes and the
    verifier on free ports. probe points at a closed port: only a post-check opens it."""
    root = tmp_path_factory.mktemp("root")
    shutil.copytree(REPO / "sot", root / "sot")
    (root / ".secrets").mkdir()
    tokens = [{"client_id": "verifier", "server": "fabric-ro", "scopes": ["fabric:read"],
               "token": RO},
              {"client_id": "verifier", "server": "probe", "scopes": ["probe:run"],
               "token": PROBE}]  # fmt: skip
    (root / ".secrets" / "mcp_tokens.json").write_text(json.dumps({"tokens": tokens}))
    plans.save(root, plans.Plan(change_id=CHANGE, intent=SPINE, ops=[], plan_hash="", p1={},
                                p2={}, diffs={}))  # fmt: skip
    seen: list[dict] = []
    ro_port, port = free_port(), free_port()
    servers = [serve(recording(fabric_common.app(fake_ro), seen), ro_port)]
    urls = {"fabric-ro": f"http://127.0.0.1:{ro_port}/mcp", "probe": "http://127.0.0.1:9/mcp"}
    url = f"http://127.0.0.1:{port}/"
    executor = VerifierExecutor(root, urls=urls, profile="full")
    servers.append(serve(verifier_app.app(executor, url=url), port))
    yield {"url": url, "seen": seen}
    for server in servers:
        server.should_exit = True


def send(lab, data, headers=None):
    async def run():
        card = verifier_app.card(url=lab["url"])
        async with httpx.AsyncClient(headers=headers or {}, timeout=60) as http:
            client = await create_client(card, ClientConfig(httpx_client=http, streaming=False))
            message = Message(role=Role.ROLE_USER, message_id=str(uuid.uuid4()),
                              parts=[new_data_part(data)])  # fmt: skip
            async for response in client.send_message(SendMessageRequest(message=message)):
                task = response.task
            await client.close()
            return task

    return asyncio.run(run())


def precheck(**changes):
    return {"kind": "precheck", "change_id": CHANGE, "intent": SPINE, "plan_hash": "",
            "changeset_ref": f"run/changes/{CHANGE}/plan.json"} | changes  # fmt: skip


def test_the_card_names_the_verifier_its_skills_and_jsonrpc_1_0(lab):
    found = httpx.get(lab["url"] + ".well-known/agent-card.json", timeout=10).json()
    assert found["name"] == "VCA Verifier"
    assert found["supportedInterfaces"] == [
        {"url": lab["url"], "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
    ]
    assert [s["id"] for s in found["skills"]] == ["precheck", "postcheck", "drift"]
    assert verifier_app.card().supported_interfaces[0].url == "http://127.0.0.1:8302/"


def test_a_spine_member_precheck_completes_with_fail_and_p1_not_a_leaf(lab):
    lab["seen"].clear()
    task = send(lab, precheck())
    assert task.status.state == TaskState.TASK_STATE_COMPLETED
    (artifact,) = task.artifacts
    verdict = get_data_parts(artifact.parts)[0]
    found = {c["id"]: c for c in verdict["checks"]}
    assert verdict["verdict"] == "FAIL" and verdict["change_id"] == CHANGE
    assert found["P1"]["status"] == "fail" and "not_a_leaf" in found["P1"]["evidence"]["reasons"]
    assert found["P4"]["status"] == "fail" and "spine2 is not reachable" in found["P4"]["summary"]
    assert get_text_parts(artifact.parts)[0].startswith("FAIL: P1")
    assert {h.get("authorization") for h in lab["seen"]} == {f"Bearer {RO}"}


def test_the_callers_trace_continues_into_every_mcp_call(lab):
    lab["seen"].clear()
    task = send(lab, precheck(), headers={"traceparent": f"00-{TRACE}-{PARENT}-01"})
    verdict = get_data_parts(task.artifacts[0].parts)[0]
    forwarded = {h["traceparent"] for h in lab["seen"]}
    assert len(forwarded) == 1  # one span per request
    version, trace, span, flags = forwarded.pop().split("-")
    assert (trace, flags) == (TRACE, "01") and span != PARENT
    assert verdict["evidence"]["trace_id"] == TRACE


@pytest.mark.parametrize(
    ("data", "reason"),
    [({"kind": "audit"}, "kind"),
     ({"kind": "drift", "change_id": CHANGE}, "change_id"),
     (precheck(change_id="web"), "UUIDv7"),
     (precheck(plan_hash="0" * 64), "does not match the stored plan")],
)  # fmt: skip
def test_a_request_outside_the_contract_is_rejected_before_any_tool_call(lab, data, reason):
    TOOL_CALLS.clear()
    task = send(lab, data)
    assert task.status.state == TaskState.TASK_STATE_REJECTED
    assert reason in get_text_parts(task.status.message.parts)[0]
    assert TOOL_CALLS == []


def test_drift_completes_with_one_check_per_switch_and_names_the_leaf_set_by_hand(lab):
    TOOL_CALLS.clear()
    task = send(lab, {"kind": "drift"})
    assert task.status.state == TaskState.TASK_STATE_COMPLETED
    verdict = get_data_parts(task.artifacts[0].parts)[0]
    assert verdict["kind"] == "drift" and verdict["verdict"] == "FAIL"
    assert verdict["change_id"] is None
    status = {c["id"]: c["status"] for c in verdict["checks"]}
    assert status == {"spine1": "pass", "spine2": "pass", "leaf1": "pass", "leaf2": "fail",
                      "leaf3": "pass"}  # fmt: skip
    leaf2 = next(c for c in verdict["checks"] if c["id"] == "leaf2")
    assert leaf2["summary"] == f"1 leaf differs from the SoT: {HAND} added"
    assert leaf2["evidence"]["findings"] == [
        {"device": "leaf2", "path": HAND, "change": "added", "expected": None,
         "running": "set by hand"}]  # fmt: skip
    assert get_text_parts(task.artifacts[0].parts)[0].startswith("FAIL: leaf2 1 leaf differs")
    assert TOOL_CALLS == [("find_drift", {"profile": "full"})]


def test_a_postcheck_with_probe_down_fails_and_says_which_server(lab):
    data = {"kind": "postcheck", "change_id": CHANGE, "baseline_snapshot_id": CHANGE}
    task = send(lab, data)
    assert task.status.state == TaskState.TASK_STATE_FAILED
    assert "cannot reach probe" in get_text_parts(task.status.message.parts)[0]


def test_a_host_other_than_127_0_0_1_is_refused(lab):
    got = httpx.get(lab["url"] + ".well-known/agent-card.json", headers={"Host": "evil.example"},
                    timeout=10)  # fmt: skip
    assert got.status_code == 400


def test_a_request_from_a_browser_page_is_refused(lab):
    # The card has no security scheme; a page the operator has open must not reach the agent.
    body = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {}}
    headers = {"Origin": "https://evil.example", "A2A-Version": "1.0"}
    assert httpx.post(lab["url"], json=body, headers=headers, timeout=10).status_code == 403
    got = httpx.get(lab["url"] + ".well-known/agent-card.json", headers=headers, timeout=10)
    assert got.status_code == 403
