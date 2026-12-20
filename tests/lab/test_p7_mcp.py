"""Phase 7 check: the three MCP servers on the lab, as `make services-up` runs them.

Tokens are looked up by client name inside helpers, so a failing assert never prints one. Nothing
is applied: plan_change only validates and diffs, and apply_change is refused. The module ends with
vca-lab reset.
"""

import asyncio
import threading
import time
from pathlib import Path

import httpx
import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from vca import sot
from vca.cli import vca_lab
from vca.mcp_servers import catalog, fabric_common, fabric_rw
from vca.mcp_servers.auth import TokenEntry, load_tokens

REPO = Path(__file__).resolve().parents[2]
WEB = {"type": "l2_segment", "action": "create", "name": "web", "vlan": 100,
       "members": [{"device": "leaf1", "port": "ethernet-1/1"},
                   {"device": "leaf2", "port": "ethernet-1/1"}]}  # fmt: skip
URL = {"fabric-rw": "http://127.0.0.1:8201/mcp", "fabric-ro": "http://127.0.0.1:8202/mcp",
       "probe": "http://127.0.0.1:8203/mcp"}  # fmt: skip
INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-11-25", "capabilities": {},
               "clientInfo": {"name": "p7", "version": "0"}},
}  # fmt: skip
READ_ONLY_RW = "4" * 64  # a test token: issued for fabric-rw, holding only fabric:read


def token(who: str) -> str:
    """'client:server' to its token; 'test:read-only-rw' is the fixture token. Read late: CI
    collects this module without .secrets/."""
    if who == "test:read-only-rw":
        return READ_ONLY_RW
    client, server = who.split(":")
    entries = load_tokens(REPO / ".secrets/mcp_tokens.json")
    return next(t.token for t in entries if (t.client_id, t.server) == (client, server))


def status(url: str, who: str | None) -> int:
    headers = {"Accept": "application/json, text/event-stream"}
    if who:
        headers["Authorization"] = f"Bearer {token(who)}"
    return httpx.post(url, json=INITIALIZE, headers=headers, timeout=30).status_code


def calls(server: str, who: str, *steps):
    """Run (tool, args) steps in one session; returns the results in order."""

    async def run():
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token(who)}"}, timeout=60)
        async with Client(streamable_http_client(URL[server], http_client=http),
                          read_timeout_seconds=60) as client:  # fmt: skip
            return [await client.call_tool(name, args) for name, args in steps]

    return asyncio.run(run())


def ok(result):
    assert not result.is_error, result.content[0].text
    return result.structured_content


@pytest.fixture(scope="module", autouse=True)
def servers():
    assert sot.load(REPO).services == {}, "sot/services/ must be empty before this check"
    started = vca_lab.services_up(REPO)
    yield
    if started:
        vca_lab.services_down(REPO)
    vca_lab.reset(REPO)


@pytest.fixture(scope="module")
def planned():
    (plan,) = calls("fabric-rw", "change-agent:fabric-rw", ("plan_change", {"intent": WEB}))
    return ok(plan)


def test_1_every_tool_returns_a_valid_result_on_the_lab(planned):
    assert planned["p1"]["status"] == "pass" and planned["p2"]["status"] == "pass"
    assert planned["devices"] == ["leaf1", "leaf2"] and len(planned["plan_hash"]) == 64
    ro = calls("fabric-ro", "change-agent:fabric-ro",
               ("snapshot", {}), ("bgp_summary", {"device": "leaf1"}), ("list_devices", {}),
               ("list_services", {}), ("get_state", {"device": "spine1", "path": "commits"}),
               ("pending_commits", {"device": "leaf3"}))  # fmt: skip
    taken, bgp, devices, listed, state, pending = map(ok, ro)
    assert Path(taken["path"]).exists() and len(taken["devices"]) == 5
    assert {s["state"] for s in bgp["sessions"]} == {"established"} and len(bgp["sessions"]) == 4
    assert len(devices["devices"]) == 10 and listed["services"] == []
    assert state["entries"] and pending["pending"] == []
    pinged, started = calls("probe", "verifier:probe",
                            ("ping", {"host": "h1", "target": "10.100.0.12"}),
                            ("continuous_ping", {"host": "h1", "target": "10.100.0.12",
                                                 "duration_s": 2}))  # fmt: skip
    assert ok(pinged)["sent"] == 3  # no service at baseline, so no reply is expected
    handle = ok(started)["handle"]
    time.sleep(3)
    (result,) = calls("probe", "verifier:probe", ("ping_result", {"handle": handle}))
    # no service yet: h1 cannot resolve h2, so ping sends only a few (6 by hand) and none answer
    final = ok(result)
    assert (final["running"], final["received"]) == (False, 0) and final["sent"] > 0


def test_2_no_token_another_servers_token_and_a_missing_scope_are_refused():
    assert status(URL["fabric-rw"], None) == 401
    assert status(URL["fabric-rw"], "change-agent:fabric-ro") == 401
    assert status(URL["probe"], "verifier:fabric-ro") == 401
    assert status(URL["fabric-rw"], "change-agent:fabric-rw") == 200
    # The fixture token cannot be in .secrets/, so this one fabric-rw runs in-process with it.
    fabric_rw.verifier.entries = [
        *load_tokens(REPO / ".secrets/mcp_tokens.json"),
        TokenEntry(client_id="tester", server="fabric-rw", scopes=["fabric:read"],
                   token=READ_ONLY_RW),
    ]  # fmt: skip
    fabric_rw.verifier.loaded = True
    server = uvicorn.Server(uvicorn.Config(fabric_common.app(fabric_rw.server), host="127.0.0.1",
                                           port=0, log_level="warning"))  # fmt: skip
    threading.Thread(target=server.run, daemon=True).start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        assert status(f"http://127.0.0.1:{port}/mcp", "test:read-only-rw") == 403
    finally:
        server.should_exit = True


def test_3_get_state_outside_paths_py_is_a_tool_error():
    (result,) = calls("fabric-ro", "verifier:fabric-ro",
                      ("get_state", {"device": "leaf1", "path": "/system/aaa"}))  # fmt: skip
    assert result.is_error and "not a path pattern in src/vca/paths.py" in result.content[0].text


def test_4_apply_with_a_wrong_or_missing_approval_token_is_refused_and_nothing_is_pending(planned):
    wrong, missing = calls("fabric-rw", "change-agent:fabric-rw",
                           ("apply_change", {"change_id": planned["change_id"],
                                             "approval_token": "0" * 64}),
                           ("apply_change", {"change_id": planned["change_id"],
                                             "approval_token": ""}))  # fmt: skip
    assert wrong.is_error and "does not match this plan" in wrong.content[0].text
    assert missing.is_error and "does not match this plan" in missing.content[0].text
    switches = list(sot.switch_roles(sot.load(REPO).fabric))
    pending = calls("fabric-ro", "verifier:fabric-ro",
                    *[("pending_commits", {"device": s}) for s in switches])  # fmt: skip
    assert {s: ok(p)["pending"] for s, p in zip(switches, pending, strict=True)} == {
        s: [] for s in switches
    }


@pytest.mark.parametrize(("server", "who"), [("fabric-rw", "change-agent:fabric-rw"),
                                             ("fabric-ro", "verifier:fabric-ro"),
                                             ("probe", "verifier:probe")])  # fmt: skip
def test_5_tools_list_over_http_is_the_catalog(server, who):
    async def listed():
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token(who)}"}, timeout=30)
        async with Client(streamable_http_client(URL[server], http_client=http),
                          read_timeout_seconds=30) as client:  # fmt: skip
            return (await client.list_tools()).tools

    tools = asyncio.run(listed())
    assert sorted(t.name for t in tools) == sorted(t.name for t in catalog.tools_of(server))
    for t in tools:
        hints = t.annotations.model_dump(by_alias=True, exclude_none=True)
        assert t.title and t.output_schema
        assert all(type(hints[k]) is bool for k in ("readOnlyHint", "destructiveHint",
                                                    "idempotentHint", "openWorldHint"))  # fmt: skip
        if server != "fabric-rw":
            assert hints["destructiveHint"] is False


def test_6_diff_changeset_runs_as_vca_ro_with_the_in_code_fallback(planned):
    (diff,) = calls("fabric-ro", "verifier:fabric-ro",
                    ("diff_changeset", {"change_id": planned["change_id"]}))  # fmt: skip
    found = ok(diff)
    assert found["in_sync"] is False and found["differences"]
    assert all(d.endswith("not in the running config") for d in found["differences"])
