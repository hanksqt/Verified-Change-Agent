import asyncio
import json
import shutil
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from vca.device.gnmi import UnavailableError
from vca.device.jsonrpc import JsonRpcError
from vca.mcp_servers import fabric_common
from vca.mcp_servers.auth import AuthError

REPO = Path(__file__).resolve().parents[2]
TOKEN = "c" * 64


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (UnavailableError("clab-vca-leaf1:57400: connection refused"),
         "read leaf1: clab-vca-leaf1:57400: connection refused"),
        (JsonRpcError("clab-vca-leaf1 diff: HTTP 401", 401),
         "read leaf1: clab-vca-leaf1 diff: HTTP 401"),
        (FileNotFoundError(2, "No such file or directory"),
         "read leaf1: [Errno 2] No such file or directory"),
    ],
)  # fmt: skip
def test_a_device_error_becomes_a_tool_error_with_a_short_reason(error, reason):
    with pytest.raises(ToolError) as e, fabric_common.device_errors("read leaf1"):
        raise error
    assert str(e.value) == reason


def test_a_long_device_reason_is_cut_and_other_errors_pass_through():
    with pytest.raises(ToolError) as e, fabric_common.device_errors("read leaf1"):
        raise UnavailableError("x" * 1000)
    assert len(str(e.value)) <= 220
    with pytest.raises(KeyError), fabric_common.device_errors("read leaf1"):
        raise KeyError("a bug, not a device error")


@pytest.mark.parametrize(
    "given",
    ["bgp_neighbors", "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=*]"],
)
def test_a_catalog_name_or_its_exact_pattern_is_accepted(given):
    assert fabric_common.pattern(given).name == "bgp_neighbors"


@pytest.mark.parametrize("given", [
    "/system/aaa",
    "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=*]/extra",
    "/network-instance[name=*]/protocols/bgp/neighbor[peer-address=*]",
    "/network-instance[name=mgmt]/protocols/bgp/neighbor[peer-address=*]",
    "BGP_NEIGHBORS",
    "x" * 500,
])  # fmt: skip
def test_any_other_pattern_is_a_tool_error(given):
    with pytest.raises(ToolError, match="not a path pattern in src/vca/paths.py") as e:
        fabric_common.pattern(given)
    assert len(str(e.value)) <= 160


@pytest.mark.parametrize("name", ["leaf9", "h1", "wan1", ""])
def test_only_a_fabric_switch_is_a_device(name):
    with pytest.raises(ToolError, match="is not a switch of the fabric"):
        fabric_common.switch(REPO, name)


def test_a_switch_name_comes_back_with_its_role():
    assert fabric_common.switch(REPO, "spine1") == "spine"


def test_the_server_is_named_versioned_and_bound_to_its_own_url():
    server, _ = fabric_common.make_server(
        "fabric-ro", "Fabric (read-only)", "Reads the lab fabric."
    )
    assert (server.name, server.title, server.instructions) == (
        "vca-fabric-ro", "Fabric (read-only)", "Reads the lab fabric.",
    )  # fmt: skip
    assert server.version and server.version[0].isdigit()
    assert str(server.settings.auth.resource_server_url) == "http://127.0.0.1:8202/mcp"


def test_the_verifier_reads_the_token_file_late_and_refuses_when_it_is_missing(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    _, verifier = fabric_common.make_server("probe", "Probe", "Pings.")
    assert asyncio.run(verifier.verify_token(TOKEN)) is None  # no file: every request is 401
    with pytest.raises(AuthError, match="run make secrets first"):
        verifier.load()
    (tmp_path / ".secrets").mkdir()
    entry = {"client_id": "verifier", "server": "probe", "scopes": ["probe:run"], "token": TOKEN}
    (tmp_path / ".secrets" / "mcp_tokens.json").write_text(json.dumps({"tokens": [entry]}))
    verifier.load()
    assert asyncio.run(verifier.verify_token(TOKEN)).client_id == "verifier"


def test_the_root_is_the_working_folder(tmp_path, monkeypatch):
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    monkeypatch.chdir(tmp_path)
    assert fabric_common.root() == tmp_path
