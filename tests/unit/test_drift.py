"""Drift on recorded lab reads (vca-ro, SR Linux 26.7.2): `services/` was read with web, app and
tenant-a applied and `sot-services/` is the source of truth that went with it; `baseline/` was read
after vca-lab reset."""

import copy
import dataclasses
import json
import shutil
from pathlib import Path

import pytest
import yaml

from vca import sot
from vca.checks import drift
from vca.checks.drift import Finding

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests" / "fixtures" / "srl-26.7.2" / "drift"
SWITCHES = ["spine1", "spine2", "leaf1", "leaf2", "leaf3"]
PORT = "/interface[name=ethernet-1/1]"


def reads(folder: str, node: str) -> dict:
    return json.loads((FIXTURES / folder / f"{node}.json").read_text())


@pytest.fixture
def with_services(tmp_path):
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    for path in (FIXTURES / "sot-services").glob("*.yaml"):
        shutil.copy(path, tmp_path / "sot" / "services" / path.name)
    return sot.load(tmp_path)


@pytest.fixture
def baseline(tmp_path):
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    for path in (tmp_path / "sot" / "services").glob("*.yaml"):
        path.unlink()
    return sot.load(tmp_path)


def detached(tmp_path, placement=("leaf1", "leaf3")):
    """The SoT after `detach leaf1 ethernet-1/2 from segment app`."""
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    for path in (FIXTURES / "sot-services").glob("*.yaml"):
        shutil.copy(path, tmp_path / "sot" / "services" / path.name)
    app = tmp_path / "sot" / "services" / "app.yaml"
    data = yaml.safe_load(app.read_text())
    data["members"] = [m for m in data["members"] if m["device"] != "leaf1"]
    data["placement"] = list(placement)
    app.write_text(yaml.safe_dump(data))
    return sot.load(tmp_path)


def findings(current, node: str, snapshot: dict) -> list[Finding]:
    return drift.compare(node, drift.expected(current, node), drift.running(snapshot))


@pytest.mark.parametrize("node", SWITCHES)
def test_a_fabric_built_from_the_source_of_truth_has_no_drift(with_services, node):
    assert findings(with_services, node, reads("services", node)) == []


@pytest.mark.parametrize("node", SWITCHES)
def test_the_baseline_fabric_has_no_drift(baseline, node):
    assert findings(baseline, node, reads("baseline", node)) == []


def test_a_leaf_left_hosting_a_segment_after_a_detach_has_no_drift(tmp_path):
    """S08 detaches leaf1 ethernet-1/2 from app; leaf1 keeps the MAC-VRF (placement) and no port."""
    current = detached(tmp_path)
    snapshot = reads("services", "leaf1")
    del snapshot["/interface[name=ethernet-1/2]"][0][1]["subinterface"]
    mac_app = snapshot["/network-instance[name=mac-app]"][0][1]
    mac_app["interface"] = [i for i in mac_app["interface"] if i["name"] != "ethernet-1/2.200"]
    assert findings(current, "leaf1", snapshot) == []
    assert findings(current, "leaf3", reads("services", "leaf3")) == []


def test_a_mac_vrf_left_on_a_leaf_the_sot_does_not_place_it_on_is_drift(tmp_path):
    current = detached(tmp_path, placement=["leaf3"])
    snapshot = reads("services", "leaf1")
    del snapshot["/interface[name=ethernet-1/2]"][0][1]["subinterface"]
    found = findings(current, "leaf1", snapshot)
    assert "/tunnel-interface[name=vxlan1]/vxlan-interface[index=200]/ingress/vni" in {
        f.path for f in found if f.change == "added"}  # fmt: skip


def test_a_description_set_by_hand_is_one_added_leaf_on_that_switch(with_services):
    snapshot = reads("services", "leaf2")
    snapshot[PORT][0][1]["description"] = "set by hand"
    assert findings(with_services, "leaf2", snapshot) == [
        Finding(
            device="leaf2",
            path=f"{PORT}/description",
            change="added",
            expected=None,
            running="set by hand",
        )
    ]


def test_a_vlan_changed_by_hand_is_a_changed_leaf(with_services):
    snapshot = reads("services", "leaf2")
    snapshot[PORT][0][1]["subinterface"][0]["srl_nokia-interfaces-vlans:vlan"] = {
        "encap": {"single-tagged": {"vlan-id": 101}}
    }
    assert findings(with_services, "leaf2", snapshot) == [
        Finding(
            device="leaf2",
            path=f"{PORT}/subinterface[index=100]/vlan/encap/single-tagged/vlan-id",
            change="changed",
            expected=100,
            running=101,
        )
    ]


def test_a_subinterface_deleted_by_hand_is_reported_removed(with_services):
    snapshot = reads("services", "leaf2")
    del snapshot[PORT][0][1]["subinterface"]
    found = findings(with_services, "leaf2", snapshot)
    assert found and {f.change for f in found} == {"removed"}
    assert all(f.path.startswith(f"{PORT}/subinterface[index=100]/") for f in found)
    assert f"{PORT}/subinterface[index=100]/admin-state" in {f.path for f in found}


def test_an_interface_added_by_hand_to_a_mac_vrf_is_drift(with_services):
    snapshot = reads("services", "leaf2")
    snapshot["/network-instance[name=mac-web]"][0][1]["interface"].append(
        {"name": "ethernet-1/2.100"}
    )
    assert findings(with_services, "leaf2", snapshot) == [
        Finding(
            device="leaf2",
            path="/network-instance[name=mac-web]/interface[name=ethernet-1/2.100]",
            change="added",
            expected=None,
            running={},
        )
    ]


def test_a_network_instance_nobody_planned_is_drift(with_services):
    snapshot = reads("services", "leaf3")
    extra = copy.deepcopy(snapshot["/network-instance[name=mac-app]"])
    extra[0][0] = extra[0][0].replace("mac-app", "mac-extra")
    extra[0][1]["vxlan-interface"] = [{"name": "vxlan1.999"}]
    snapshot["/network-instance[name=mac-extra]"] = extra
    found = findings(with_services, "leaf3", snapshot)
    assert found and {(f.change, f.path.split("]")[0]) for f in found} == {
        ("added", "/network-instance[name=mac-extra")
    }


def test_a_spine_left_drained_is_drift(baseline):
    snapshot = reads("baseline", "spine1")
    groups = next(v for k, v in snapshot.items() if "group" in k)
    groups[0][1]["group"][0]["admin-state"] = "disable"
    assert findings(baseline, "spine1", snapshot) == [
        Finding(
            device="spine1",
            path="/network-instance[name=default]/protocols/bgp/group[group-name=overlay]/admin-state",
            change="changed",
            expected="enable",
            running="disable",
        )
    ]


def test_the_reads_cover_the_managed_config_and_never_mgmt(with_services):
    fabric = with_services.fabric
    paths = drift.reads(fabric, "leaf1", ["default", "mgmt", "mac-web", "ipvrf-tenant-a"])
    assert sorted(paths) == sorted(
        [
            "/interface[name=ethernet-1/1]",
            "/interface[name=ethernet-1/2]",
            "/interface[name=irb0]",
            "/tunnel-interface[name=vxlan1]",
            drift.GROUPS,
            "/network-instance[name=mac-web]",
            "/network-instance[name=ipvrf-tenant-a]",
        ]
    )
    assert not [p for p in paths if "mgmt" in p or p.startswith("/system")]
    assert drift.reads(fabric, "spine1", ["default", "mgmt"]) == [
        "/interface[name=irb0]",
        "/tunnel-interface[name=vxlan1]",
        drift.GROUPS,
    ]


def test_a_drain_the_sot_records_is_not_drift_and_undraining_by_hand_is(baseline):
    while_drained = dataclasses.replace(baseline, drained=frozenset({"spine1"}))
    snapshot = reads("baseline", "spine1")
    groups = next(v for k, v in snapshot.items() if "group" in k)
    for group in groups[0][1]["group"]:
        group["admin-state"] = "disable"
    assert findings(while_drained, "spine1", snapshot) == []
    found = findings(while_drained, "spine1", reads("baseline", "spine1"))
    assert {(f.change, f.expected, f.running) for f in found} == {("changed", "disable", "enable")}
    assert len(found) == 2
