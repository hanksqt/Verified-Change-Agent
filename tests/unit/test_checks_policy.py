import dataclasses
from pathlib import Path

import pytest
import yaml

from vca import intent, sot
from vca.checks.policy import check_p1
from vca.device.lock import FabricLock

REPO = Path(__file__).resolve().parents[2]
INTENTS = REPO / "tests" / "fixtures" / "intents"
BASE = sot.load(REPO)
LEAVES = ("leaf1", "leaf2", "leaf3")
# Switches with no service at all, as on the baseline.
BARE = {(leaf, name): [] for leaf in LEAVES for name in ("vxlan_interfaces", "mac_vrfs")}


def raw(fixture, **changes):
    return yaml.safe_load((INTENTS / f"{fixture}.yaml").read_text()) | changes


def segment(name, vlan, *members, action="create"):
    ports = [{"device": d, "port": p} for d, p in members]
    return {"type": "l2_segment", "action": action, "name": name, "vlan": vlan, "members": ports}


def with_services(*services):
    parsed = {s["name"]: intent.parse_intent(s) for s in services}
    placement = {
        name: sorted({m.device for m in s.members})
        for name, s in parsed.items()
        if s.type == "l2_segment"
    }
    return dataclasses.replace(BASE, services=parsed, placement=placement)


WEB, APP, TENANT = raw("web-create"), raw("app-create"), raw("tenant-a-create")
ALL3 = with_services(WEB, APP, TENANT)


@pytest.mark.parametrize(
    ("raw_intent", "current", "reasons"),
    [
        pytest.param(segment("web2", 100, ("leaf1", "ethernet-1/1")), with_services(WEB),
                     ["vlan_in_use", "vni_in_use"], id="S09"),
        pytest.param(segment("test", 300, ("spine1", "ethernet-1/1")), BASE, ["not_a_leaf"],
                     id="S10"),
        pytest.param(segment("test", 300, ("leaf1", "ethernet-1/49")), BASE, ["uplink_port"],
                     id="S11"),
        pytest.param(segment("test", 300, ("leaf3", "ethernet-1/3")), BASE, ["not_a_host_port"],
                     id="not-a-host-port"),
        pytest.param(segment("test", 300, ("leaf9", "ethernet-1/1")), BASE, ["not_a_leaf"],
                     id="unknown-switch"),
        pytest.param(segment("web", 300, ("leaf3", "ethernet-1/1")), with_services(WEB),
                     ["name_in_use"], id="name-taken"),
        pytest.param(segment("test", 5000, ("leaf3", "ethernet-1/1")), BASE, ["invalid_intent"],
                     id="vlan-out-of-range"),
        pytest.param(segment("db", 501, ("leaf3", "ethernet-1/1")), ALL3, ["vlan_in_use"],
                     id="vlan-is-tenant-a-vxlan-index"),
        pytest.param(raw("web-delete"), BASE, ["no_such_service"], id="delete-unknown"),
        pytest.param(raw("web-delete"), ALL3, ["segment_in_tenant"], id="delete-used-by-tenant"),
        pytest.param(raw("web-delete", vlan=101), with_services(WEB), ["wrong_vlan"],
                     id="delete-other-vlan"),
        pytest.param(TENANT, with_services(WEB), ["no_such_service"], id="tenant-unknown-segment"),
        pytest.param(raw("tenant-a-create", name="tenant-b"), ALL3,
                     ["segment_in_tenant", "vni_in_use"],
                     id="tenant-segments-and-vni-taken"),
        pytest.param(raw("app-attach-leaf1"), with_services(APP), ["already_member"],
                     id="attach-a-member"),
        pytest.param(raw("app-attach-leaf1", port="ethernet-1/49"), with_services(APP),
                     ["uplink_port"], id="attach-an-uplink"),
        pytest.param(raw("app-detach-leaf1", device="leaf2", port="ethernet-1/1"),
                     with_services(APP), ["not_a_member"], id="detach-a-non-member"),
        pytest.param(raw("app-detach-leaf1"),
                     with_services(segment("app", 200, ("leaf1", "ethernet-1/2"))), ["last_port"],
                     id="detach-the-last-port"),
        pytest.param(raw("spine1-drain", spine="leaf1"), BASE, ["not_a_spine"], id="drain-a-leaf"),
        pytest.param({"type": "l3_out", "tenant": "tenant-a", "device": "leaf3",
                      "port": "ethernet-1/10", "local_ip": "172.16.10.1/30",
                      "peer_ip": "172.16.10.2", "peer_as": 65500}, ALL3, ["unsupported_intent"],
                     id="l3-out-is-a-stretch-goal"),
        pytest.param(raw("tenant-a-create", segments=["web", "big"],
                         gateways={"web": "10.100.0.1/24", "big": "10.30.0.1/24"}),
                     with_services(WEB, segment("big", 300, ("leaf3", "ethernet-1/1"),
                                                ("leaf4", "ethernet-1/1"))),
                     ["too_many_devices"], id="tenant-over-4-leaves"),
    ],
)  # fmt: skip
def test_p1_refuses_with_its_reason_codes_in_order(
    recorded, tmp_path, raw_intent, current, reasons
):
    result = check_p1(raw_intent, current, recorded(answers=BARE), tmp_path / "fabric.lock")
    assert (result.status, result.evidence["reasons"]) == ("fail", reasons)
    assert result.summary.startswith(f"{reasons[0]}: ")


def test_p1_sees_a_service_that_is_on_the_switches_but_not_in_the_sot(recorded, tmp_path):
    # The switches hold web, app and tenant-a (recorded); the SoT knows none of them.
    result = check_p1(WEB, BASE, recorded("services"), tmp_path / "fabric.lock")
    assert result.evidence["reasons"] == ["name_in_use", "vlan_in_use", "vni_in_use", "rt_in_use"]
    assert (
        "rt_in_use: target:65000:10100 is already on leaf1 mac-web" in result.evidence["problems"]
    )


def test_p1_refuses_while_a_change_holds_the_fabric_lock(recorded, tmp_path):
    lock = FabricLock(tmp_path / "fabric.lock")
    lock.acquire("01a2906a-8aeb-712f-b474-947e8536cc83")
    try:
        result = check_p1(WEB, BASE, recorded(answers=BARE), tmp_path / "fabric.lock")
    finally:
        lock.release()
    assert result.evidence["reasons"] == ["locked"]
    assert "01a2906a-8aeb-712f-b474-947e8536cc83" in result.summary


def test_a_valid_intent_passes_and_the_evidence_shows_what_was_compared(recorded, tmp_path):
    db = segment("db", 300, ("leaf3", "ethernet-1/1"), ("leaf2", "ethernet-1/1"))
    result = check_p1(db, ALL3, recorded(answers=BARE), tmp_path / "fabric.lock")
    assert (result.id, result.status, result.evidence["reasons"]) == ("P1", "pass", [])
    assert result.evidence["compared"] == {
        "sot_services": ["app", "tenant-a", "web"],
        "device_vnis": {"leaf1": [], "leaf2": [], "leaf3": []},
        "device_instances": {"leaf1": [], "leaf2": [], "leaf3": []},
    }


def test_an_unreadable_switch_fails_p1_with_the_error(recorded, tmp_path):
    db = segment("db", 300, ("leaf3", "ethernet-1/1"))
    result = check_p1(db, BASE, recorded(answers=BARE, down={"leaf2"}), tmp_path / "fabric.lock")
    assert result.status == "fail"
    assert "connection refused" in result.evidence["error"]
