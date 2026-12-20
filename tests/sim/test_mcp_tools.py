"""The three MCP servers over real HTTP on 127.0.0.1: bearer auth, Host checks, tools/list and tool
errors as a client session sees them (Phase 7 watch out 5). No device is reached."""

import asyncio
import threading
import time

import httpx
import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from vca.mcp_servers import catalog, fabric_common, fabric_ro, fabric_rw, probe
from vca.mcp_servers.auth import TokenEntry

# Test tokens only: they never go into .secrets/.
RO, RW, PROBE, RW_READ_ONLY = "1" * 64, "2" * 64, "3" * 64, "4" * 64
TOKENS = [
    TokenEntry(client_id="verifier", server="fabric-ro", scopes=["fabric:read"], token=RO),
    TokenEntry(client_id="change-agent", server="fabric-rw", scopes=["fabric:write"], token=RW),
    TokenEntry(client_id="verifier", server="probe", scopes=["probe:run"], token=PROBE),
    TokenEntry(client_id="tester", server="fabric-rw", scopes=["fabric:read"], token=RW_READ_ONLY),
]
MODULES = {"fabric-ro": fabric_ro, "fabric-rw": fabric_rw, "probe": probe}
INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-11-25", "capabilities": {},
               "clientInfo": {"name": "test", "version": "0"}},
}  # fmt: skip
CHANGE = "01a29095-8caf-72c0-8f67-0447bb1fac41"


@pytest.fixture(scope="module")
def urls():
    """Each server on its own free port, in a thread, with the test tokens."""
    running, found = [], {}
    for name, module in MODULES.items():
        module.verifier.entries, module.verifier.loaded = list(TOKENS), True
        config = uvicorn.Config(fabric_common.app(module.server), host="127.0.0.1", port=0,
                                log_level="warning", lifespan="on")  # fmt: skip
        server = uvicorn.Server(config)
        threading.Thread(target=server.run, daemon=True).start()
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline, f"{name} did not start"
            time.sleep(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        found[name] = f"http://127.0.0.1:{port}/mcp"
        running.append(server)
    yield found
    for server in running:
        server.should_exit = True


def post(url, token=None, host=None):
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if host:
        headers["Host"] = host
    return httpx.post(url, json=INITIALIZE, headers=headers, timeout=30)


def session(url, token):
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30)
    return Client(streamable_http_client(url, http_client=http), read_timeout_seconds=30)


@pytest.mark.parametrize("server", sorted(MODULES))
def test_no_token_or_an_unknown_one_is_401(urls, server):
    assert post(urls[server]).status_code == 401
    assert post(urls[server], "9" * 64).status_code == 401


def test_a_token_for_another_server_is_401(urls):
    assert post(urls["fabric-rw"], RO).status_code == 401
    assert post(urls["fabric-ro"], RW).status_code == 401
    assert post(urls["probe"], RO).status_code == 401


def test_a_fabric_rw_token_without_the_write_scope_is_403(urls):
    assert post(urls["fabric-rw"], RW_READ_ONLY).status_code == 403


def test_the_right_token_is_accepted(urls):
    for server, token in (("fabric-ro", RO), ("fabric-rw", RW), ("probe", PROBE)):
        assert post(urls[server], token).status_code == 200


def test_a_host_other_than_127_0_0_1_is_421(urls):
    assert post(urls["fabric-ro"], RO, host="evil.example:8202").status_code == 421
    assert post(urls["fabric-ro"], RO, host="localhost").status_code == 421


@pytest.mark.parametrize(("server", "token"), [("fabric-ro", RO), ("fabric-rw", RW),
                                               ("probe", PROBE)])  # fmt: skip
def test_tools_list_over_http_is_the_catalog(urls, server, token):
    async def listed():
        async with session(urls[server], token) as client:
            return (await client.list_tools()).tools

    tools = asyncio.run(listed())
    assert sorted(t.name for t in tools) == sorted(t.name for t in catalog.tools_of(server))
    for t in tools:
        hints = t.annotations.model_dump(by_alias=True, exclude_none=True)
        assert all(type(hints[k]) is bool for k in ("readOnlyHint", "destructiveHint",
                                                    "idempotentHint", "openWorldHint"))  # fmt: skip
        assert t.title == catalog.spec(t.name).title and t.output_schema


def test_tool_errors_come_back_as_error_results_with_a_short_reason(urls):
    async def calls():
        async with session(urls["fabric-ro"], RO) as client:
            bad_path = await client.call_tool("get_state", {"device": "leaf1", "path": "/system"})
        async with session(urls["fabric-rw"], RW) as client:
            bad_token = await client.call_tool(
                "apply_change", {"change_id": CHANGE, "approval_token": "0" * 64}
            )
        return bad_path, bad_token

    bad_path, bad_token = asyncio.run(calls())
    assert (
        bad_path.is_error and "not a path pattern in src/vca/paths.py" in bad_path.content[0].text
    )
    # no plan is stored for this id, so apply stops before the token or any device
    assert bad_token.is_error and f"no plan for change {CHANGE}" in bad_token.content[0].text
