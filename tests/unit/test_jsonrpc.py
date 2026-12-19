"""JSON-RPC client against responses recorded from SR Linux 26.7.2 leaf1."""

import json
from pathlib import Path

import httpx
import pytest

from vca.device.jsonrpc import JsonRpcClient, JsonRpcError

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "srl-26.7.2" / "jsonrpc"
DESCRIPTION = [("update", "/interface[name=ethernet-1/2]", {"description": "p3-probe"})]
BAD_VNI = [
    (
        "update",
        "/tunnel-interface[name=vxlan1]/vxlan-interface[index=999]",
        {"type": "bridged", "ingress": {"vni": 16777216}},
    )
]


def replay(name, seen=None, status=200):
    recorded = json.loads((FIXTURES / f"leaf1-{name}.json").read_text())

    def handler(request):
        if seen is not None:
            seen.append(json.loads(request.content))
        body = dict(recorded["response"], id=json.loads(request.content)["id"])
        return httpx.Response(status, json=body)

    return JsonRpcClient("leaf1", None, "vca-rw", "Pw123", transport=httpx.MockTransport(handler))


def test_diff_sends_the_recorded_request_and_returns_the_device_text():
    seen = []
    text = replay("diff-description", seen).diff(DESCRIPTION)

    sent = seen[0]
    recorded = json.loads((FIXTURES / "leaf1-diff-description.json").read_text())["request"]
    assert (sent["method"], sent["params"]) == (recorded["method"], recorded["params"])
    assert [line for line in text.splitlines() if line.startswith(("+", "-"))] == [
        "+         description p3-probe"
    ]


def test_validate_of_an_out_of_range_vni_raises_with_the_device_message():
    with pytest.raises(JsonRpcError, match=r"Must be an integer in range 1\.\.16777215"):
        replay("validate-bad-vni").validate(BAD_VNI)


def test_validate_of_a_good_change_returns_quietly():
    assert replay("validate-ok").validate(DESCRIPTION) is None


def test_get_returns_the_results_in_order():
    assert replay("get-version").get(["/system/information/version"]) == [
        "v26.7.2-519-g94fbd638fa8"
    ]


def test_set_sends_confirm_timeout_and_cli_sends_commands():
    seen = []
    client = replay("validate-ok", seen)
    client.set(DESCRIPTION, confirm_timeout=120)
    client.cli(["info from running /interface ethernet-1/2"])

    assert seen[0]["params"]["confirm-timeout"] == 120
    assert seen[0]["params"]["commands"] == [
        {
            "action": "update",
            "path": "/interface[name=ethernet-1/2]",
            "value": {"description": "p3-probe"},
        }
    ]
    assert seen[1]["params"] == {
        "commands": ["info from running /interface ethernet-1/2"],
        "output-format": "text",
    }


def test_bad_credentials_raise_without_the_password():
    with pytest.raises(JsonRpcError) as caught:
        replay("validate-ok", status=401).validate(DESCRIPTION)
    assert caught.value.status == 401
    assert "Pw123" not in str(caught.value)


def test_a_reply_that_is_not_json_rpc_raises():
    client = JsonRpcClient(
        "leaf1",
        None,
        "u",
        "p",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>")),
    )
    with pytest.raises(JsonRpcError, match="not a JSON-RPC reply"):
        client.get(["/system"])


def recorded_request(name):
    return json.loads((FIXTURES / f"leaf1-{name}.json").read_text())["request"]


def test_the_fallback_starts_with_confirm_timeout_and_rejects_through_tools():
    from vca.device.tx import JsonRpcDevice

    seen = []
    device = JsonRpcDevice(replay("set-confirm-timeout", seen))
    device.start(
        [("update", "/interface[name=ethernet-1/2]", {"description": "p4-rpc"})], "ignored", 60
    )
    device.confirm("ignored")
    device.cancel("ignored")

    assert seen[0]["params"] == recorded_request("set-confirm-timeout")["params"]
    assert seen[1]["params"]["datastore"] == "tools"
    assert seen[1]["params"]["commands"] == [
        {"action": "update", "path": "/system/configuration/confirmed-accept"}
    ]
    assert seen[2]["params"] == recorded_request("reject")["params"]


def test_the_fallback_maps_device_refusals_to_aborted():
    from vca.device.gnmi import AbortedError
    from vca.device.tx import JsonRpcDevice

    with pytest.raises(AbortedError, match="no commit confirmed in progress"):
        JsonRpcDevice(replay("reject-nothing-pending")).cancel("x")
    with pytest.raises(AbortedError, match="commit confirmed in progress"):
        JsonRpcDevice(replay("set-while-pending")).start([], "x", 60)


def test_the_fallback_reads_pending_state_and_refuses_extend():
    from vca.device.gnmi import DeviceError
    from vca.device.tx import JsonRpcDevice

    assert JsonRpcDevice(replay("get-commits-pending")).commit_status("x") == "unconfirmed"
    assert JsonRpcDevice(replay("set-confirm-timeout")).read(["/a"]) == {"/a": [["/a", {}]]}
    with pytest.raises(DeviceError, match="JSON-RPC"):
        JsonRpcDevice(replay("set-confirm-timeout")).extend("x", 60)
