import dataclasses
import json
from pathlib import Path

import pytest
import yaml

from vca import intent, sot
from vca.device.pathparse import elements
from vca.device.values import entries
from vca.paths import by_name
from vca.render import services
from vca.sim import fabric_model, tree
from vca.sim.gnmi_server import SimDevice

REPO = Path(__file__).resolve().parents[2]
BASE = sot.load(REPO)
SWITCHES = ["spine1", "spine2", "leaf1", "leaf2", "leaf3"]
H1, H2, H3 = "10.100.0.11", "10.100.0.12", "10.200.0.13"


class Clock:
    def __init__(self):
        self.t = 0

    def __call__(self) -> str:
        self.t += 1
        return f"2026-12-20T00:00:{self.t:02d}.000Z"


class Fabric:
    """The five recorded baseline configs, changed only through SimDevice.set as on a switch."""

    def __init__(self):
        self.devices = {n: SimDevice(n, {}, fabric_model.baseline(n)) for n in SWITCHES}
        self.current = BASE
        self.model = fabric_model.FabricModel(BASE.fabric, clock=Clock())

    def configs(self):
        return {n: d.running for n, d in self.devices.items()}

    def change(self, name: str, **edit):
        data = yaml.safe_load((REPO / "tests/fixtures/intents" / f"{name}.yaml").read_text())
        wanted = intent.parse_intent(data)
        for op in services.render(wanted, self.current).as_dicts():
            value = op.get("value")
            self.devices[op["device"]].set([(op["op"], elements(op["path"]), value)], None, "t")
        if wanted.type in ("l2_segment", "l3_tenant"):
            done = self.current.services | {wanted.name: wanted}
            self.current = dataclasses.replace(self.current, services=done)
        return self

    def drain(self, spine: str, state: str = "disable"):
        for group in ("underlay", "overlay"):
            path = f"/network-instance[name=default]/protocols/bgp/group[group-name={group}]"
            self.devices[spine].set([("update", elements(path), {"admin-state": state})], None, "t")
        return self

    def read(self, node: str, name: str):
        state = self.model.state(self.configs())[node]
        spec = by_name(name)
        merged = json.loads(json.dumps(self.devices[node].running))
        tree.merge(merged, state)
        return entries([("/", merged)], spec.pattern)

    def ping(self, host: str, ip: str) -> bool:
        return self.model.ping(self.configs(), host, ip)


def states(fabric, node):
    return {e.keys["peer-address"]: e.value["session-state"]
            for e in fabric.read(node, "bgp_neighbors")}  # fmt: skip


def test_on_the_baseline_every_session_is_established():
    fabric = Fabric()
    assert states(fabric, "leaf1") == dict.fromkeys(
        ("10.0.1.1", "10.0.1.2", "192.168.11.2", "192.168.21.2"), "established"
    )
    assert set(states(fabric, "spine1").values()) == {"established"}
    assert len(states(fabric, "spine1")) == 6
    prefixes = {e.keys["ipv4-prefix"] for e in fabric.read("leaf1", "default_routes")}
    assert {"10.0.0.1/32", "10.0.0.2/32", "10.0.0.3/32", "10.0.1.1/32"} <= prefixes


def test_a_drained_spine_takes_its_sessions_down_and_an_undrain_counts_a_new_transition():
    fabric = Fabric()
    before = {e.keys["peer-address"]: e.value for e in fabric.read("leaf1", "bgp_neighbors")}
    fabric.drain("spine1")
    down = states(fabric, "leaf1")
    assert down["192.168.11.2"] != "established" and down["10.0.1.1"] != "established"
    assert down["192.168.21.2"] == down["10.0.1.2"] == "established"
    assert "established" not in states(fabric, "spine1").values()  # its own groups are off
    fabric.drain("spine1", "enable")
    after = {e.keys["peer-address"]: e.value for e in fabric.read("leaf1", "bgp_neighbors")}
    assert after["10.0.1.1"]["session-state"] == "established"
    assert int(after["10.0.1.1"]["established-transitions"]) == (
        int(before["10.0.1.1"]["established-transitions"]) + 1
    )
    assert after["10.0.1.1"]["last-established"] > before["10.0.1.1"]["last-established"]
    assert after["10.0.1.2"] == before["10.0.1.2"]  # spine2 never moved


def test_a_segment_gets_one_imet_destination_per_other_leaf_holding_it():
    fabric = Fabric().change("web-create")
    imet = {(e.keys["vtep"], e.keys["vni"]) for e in fabric.read("leaf1", "imet")}
    assert imet == {("10.0.0.2", "10100")}
    assert {e.keys["vtep"] for e in fabric.read("leaf2", "imet")} == {"10.0.0.1"}
    assert fabric.read("leaf3", "imet") == []
    assert {e.keys["name"]: e.value["oper-state"] for e in fabric.read("leaf1", "mac_vrfs")} == {
        "mac-web": "up"
    }


def test_route_targets_that_do_not_match_give_no_imet_destination_and_no_ping():
    fabric = Fabric().change("web-create")
    rt = "/network-instance[name=mac-web]/protocols/bgp-vpn/bgp-instance[id=1]/route-target"
    wrong = {"export-rt": "target:65000:19999", "import-rt": "target:65000:19999"}
    fabric.devices["leaf1"].set([("update", elements(rt), wrong)], None, "t")
    assert fabric.read("leaf1", "imet") == [] and fabric.read("leaf2", "imet") == []
    assert not fabric.ping("h1", H2)
    assert [e.value["type"] for e in fabric.read("leaf1", "mac_table")] == ["learnt"]


def test_macs_appear_only_after_traffic_local_as_learnt_remote_as_evpn():
    fabric = Fabric().change("web-create")
    assert fabric.read("leaf1", "mac_table") == []
    assert fabric.ping("h1", H2)
    types = sorted(e.value["type"] for e in fabric.read("leaf1", "mac_table"))
    assert types == ["evpn", "learnt"]
    assert sorted(e.value["type"] for e in fabric.read("leaf2", "mac_table")) == types


def test_h1_reaches_h2_over_either_spine_but_not_with_both_drained_or_without_the_segment():
    assert not Fabric().ping("h1", H2)
    fabric = Fabric().change("web-create")
    assert fabric.ping("h1", H2)
    assert fabric.drain("spine1").ping("h1", H2)
    assert not fabric.drain("spine2").ping("h1", H2)


def test_a_tenant_routes_between_segments_and_answers_on_the_gateway():
    fabric = Fabric().change("web-create").change("app-create")
    assert not fabric.ping("h1", H3) and not fabric.ping("h1", "10.100.0.1")
    fabric.change("tenant-a-create")
    assert fabric.ping("h1", H3) and fabric.ping("h1", "10.100.0.1")
    prefixes = {e.keys["ipv4-prefix"] for e in fabric.read("leaf3", "ipvrf_routes")}
    assert {"10.100.0.0/24", "10.200.0.0/24"} <= prefixes


@pytest.mark.parametrize("ip", ["10.100.0.99", "8.8.8.8"])
def test_an_address_no_host_or_gateway_holds_does_not_answer(ip):
    assert not Fabric().change("web-create").ping("h1", ip)


def test_an_update_adds_a_list_entry_beside_the_others_and_changes_only_its_twin():
    device = SimDevice("leaf1", {}, fabric_model.baseline("leaf1"))
    path = elements("/network-instance[name=mac-x]")
    device.set([("update", path, {"interface": [{"name": "ethernet-1/1.100"}]})], None, "t")
    device.set([("update", path, {"interface": [{"name": "ethernet-1/2.100"}]})], None, "t")
    mac_x = next(n for n in device.running["network-instance"] if n["name"] == "mac-x")
    assert [i["name"] for i in mac_x["interface"]] == ["ethernet-1/1.100", "ethernet-1/2.100"]
    port = elements("/interface[name=ethernet-1/1]")
    device.set([("update", port, {"description": "x"})], None, "t")
    interfaces = {i["name"]: i for i in device.running["interface"]}
    assert interfaces["ethernet-1/1"]["description"] == "x"
    assert "description" not in interfaces["ethernet-1/2"] and len(interfaces) == 6
