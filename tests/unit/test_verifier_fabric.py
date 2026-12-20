import asyncio
import json
import time

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel

from vca.agents import mcp_client
from vca.agents.verifier import fabric
from vca.checks.probe import PingResult, ProbeError
from vca.device.gnmi import DeviceError


def fixture_call(reader):
    """fabric-ro get_state as the real tool answers it, over recorded reads."""

    def call(server, tool, args):
        assert (server, tool) == ("fabric-ro", "get_state")
        found = reader.read(args["device"], args["path"])
        return {"device": args["device"], "pattern": "?",
                "entries": [{"keys": e.keys, "value": e.value} for e in found]}  # fmt: skip

    return call


@pytest.mark.parametrize(("node", "name"), [("leaf1", "imet"), ("spine1", "bgp_neighbors"),
                                            ("leaf2", "commits")])  # fmt: skip
def test_the_reader_gives_the_checks_what_a_gnmi_read_gives(recorded, node, name):
    assert fabric.McpReader(fixture_call(recorded("services"))).read(node, name) == recorded(
        "services"
    ).read(node, name)


def test_a_refused_read_is_a_device_error_with_the_reason():
    def call(server, tool, args):
        raise mcp_client.ToolRefused("fabric-ro get_state: leaf9 is not a switch of the fabric")

    with pytest.raises(DeviceError, match="leaf9 is not a switch"):
        fabric.McpReader(call).read("leaf9", "imet")


def test_the_reader_has_no_raw_config_read():
    with pytest.raises(mcp_client.McpError, match="diff_changeset"):
        fabric.McpReader(lambda *a: {}).config("leaf1", ["/interface[name=ethernet-1/1]"])


def test_the_prober_maps_pings_and_asks_for_the_large_one():
    calls = []

    def call(server, tool, args):
        calls.append((server, tool, args))
        return {"host": "h1", "target": "10.100.0.12", "sent": 1 if args["large"] else 3,
                "received": 1 if args["large"] else 2, "ok": True}  # fmt: skip

    prober = fabric.McpProber(call)
    assert prober.ping("h1", "10.100.0.12") == PingResult("h1", "10.100.0.12", 3, 2)
    assert prober.ping_large("h1", "10.100.0.12") == PingResult("h1", "10.100.0.12", 1, 1)
    assert [c[2]["large"] for c in calls] == [False, True] and calls[0][:2] == ("probe", "ping")


def test_a_refused_probe_is_a_probe_error_and_a_lost_one_a_device_error():
    def refused(server, tool, args):
        raise mcp_client.ToolRefused("probe ping: 10.0.0.1 is not in the probe allow-list")

    def lost(server, tool, args):
        raise mcp_client.McpError("probe ping: ConnectError")

    with pytest.raises(ProbeError, match="allow-list"):
        fabric.McpProber(refused).ping("h1", "10.0.0.1")
    with pytest.raises(DeviceError, match="ConnectError") as raised:
        fabric.McpProber(lost).ping("h1", "10.100.0.12")
    assert not isinstance(raised.value, ProbeError)


class Answer(BaseModel):
    device: str


fake = MCPServer(name="fake-fabric-ro")


@fake.tool(name="get_state")
def get_state(device: str, path: str) -> Answer:
    """Echo."""
    if device == "leaf9":
        raise ToolError("leaf9 is not a switch of the fabric")
    if device == "slow":
        time.sleep(2)
    return Answer(device=device)


def run_in_thread(fn, timeout=30.0):
    """Sync check code calls the bridge from a worker thread while the session loop runs."""

    async def main():
        async with mcp_client.Fabric({"fabric-ro": Client(fake)}, timeout=timeout) as open_fabric:
            return await asyncio.to_thread(fn, open_fabric.call)

    return asyncio.run(main())


def test_the_bridge_runs_a_tool_from_a_worker_thread_and_returns_its_structured_content():
    got = run_in_thread(
        lambda call: call("fabric-ro", "get_state", {"device": "leaf1", "path": "x"})
    )
    assert got == {"device": "leaf1"}


def test_the_bridge_turns_a_tool_error_into_tool_refused_with_the_reason():
    def go(call):
        with pytest.raises(
            mcp_client.ToolRefused, match="fabric-ro get_state: .*leaf9 is not a switch"
        ):
            call("fabric-ro", "get_state", {"device": "leaf9", "path": "x"})
        return "ok"

    assert run_in_thread(go) == "ok"


def test_the_bridge_gives_up_after_its_timeout():
    def go(call):
        with pytest.raises(mcp_client.McpError, match="no answer in"):
            call("fabric-ro", "get_state", {"device": "slow", "path": "x"})
        return "ok"

    assert run_in_thread(go, timeout=0.2) == "ok"


def test_a_server_that_cannot_be_reached_fails_on_open():
    async def main():
        dead = mcp_client.http_client("http://127.0.0.1:9/mcp", "0" * 64, {}, timeout=2)
        async with mcp_client.Fabric({"fabric-ro": dead}, timeout=2):
            pass

    with pytest.raises(mcp_client.McpError, match="cannot reach fabric-ro"):
        asyncio.run(main())


def test_missing_tokens_say_to_run_make_secrets(tmp_path):
    with pytest.raises(mcp_client.McpError, match="run make secrets first"):
        mcp_client.clients(tmp_path, "verifier", ["fabric-ro"], {})


def test_a_token_file_without_the_verifiers_token_names_the_server(tmp_path):
    (tmp_path / ".secrets").mkdir()
    token = {"client_id": "claude-code", "server": "fabric-ro", "scopes": ["fabric:read"],
             "token": "c" * 64}  # fmt: skip
    (tmp_path / ".secrets" / "mcp_tokens.json").write_text(json.dumps({"tokens": [token]}))
    with pytest.raises(mcp_client.McpError, match="no verifier token for fabric-ro"):
        mcp_client.clients(tmp_path, "verifier", ["fabric-ro"], {})
