"""Parsing gNMI answers recorded from SR Linux 26.7.2 leaf1 and spine1 on the baseline lab."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from vca.device.values import entries, parse_date_and_time, strip_modules

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "srl-26.7.2" / "gnmi"


def recorded(name):
    data = json.loads((FIXTURES / f"{name}.json").read_text())
    return [tuple(u) for u in data["updates"]], data["pattern"]


def test_leaf1_has_four_established_neighbors_keyed_by_peer_address():
    updates, pattern = recorded("leaf1-bgp_neighbors")
    found = entries(updates, pattern)
    assert sorted(e.keys["peer-address"] for e in found) == [
        "10.0.1.1",
        "10.0.1.2",
        "192.168.11.2",
        "192.168.21.2",
    ]
    assert {e.value["session-state"] for e in found} == {"established"}
    assert all(e.keys["name"] == "default" for e in found)


def test_spine1_has_six_neighbors():
    updates, pattern = recorded("spine1-bgp_neighbors")
    assert len(entries(updates, pattern)) == 6


def test_an_answer_rooted_at_slash_is_walked_from_the_top():
    updates, pattern = recorded("leaf1-interfaces")
    found = {e.keys["name"]: e.value for e in entries(updates, pattern)}
    assert found["ethernet-1/49"] == "up"
    assert found["ethernet-1/3"] == "down"
    assert len(found) == 60


def test_a_glob_key_filters_entries():
    updates, _ = recorded("leaf1-interfaces")
    found = entries(updates, "/interface[name=ethernet-1/5*]/oper-state")
    assert sorted(e.keys["name"] for e in found) == [
        "ethernet-1/5",
        "ethernet-1/50",
        "ethernet-1/51",
        "ethernet-1/52",
        "ethernet-1/53",
        "ethernet-1/54",
        "ethernet-1/55",
        "ethernet-1/56",
        "ethernet-1/57",
        "ethernet-1/58",
    ]


def test_a_five_key_route_pattern_filters_on_prefix_and_module_qualified_type():
    updates, _ = recorded("leaf1-default_routes")
    pattern = (
        "/network-instance[name=default]/route-table/ipv4-unicast"
        "/route[ipv4-prefix=10.0.0.*][route-type=bgp][route-owner=*][id=*][origin-network-instance=*]"
    )
    found = entries(updates, pattern)
    assert sorted(e.keys["ipv4-prefix"] for e in found) == ["10.0.0.2/32", "10.0.0.3/32"]
    assert found[0].keys["route-type"] == "srl_nokia-common:bgp"


def test_commit_history_entries_carry_status_and_times():
    updates, pattern = recorded("leaf1-commits")
    found = entries(updates, pattern)
    assert [(e.keys["id"], e.value["status"], e.value["username"]) for e in found] == [
        ("1", "complete", "__internal__"),
        ("2", "complete", "root"),
    ]


def test_a_leaf_answer_is_one_entry_with_no_keys():
    updates, pattern = recorded("leaf1-last_change")
    (found,) = entries(updates, pattern)
    assert found.keys == {} and found.value == "2026-12-19T05:22:16.089Z"


def test_no_mac_vrf_yet_gives_no_entries():
    updates, pattern = recorded("leaf1-mac_vrfs")
    assert entries(updates, pattern) == []


def test_subscribe_style_updates_one_per_neighbor_are_entries_too():
    pattern = "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=*]/session-state"
    updates = [
        (
            f"/srl_nokia-network-instance:network-instance[name=default]/protocols/srl_nokia-bgp:bgp"
            f"/neighbor[peer-address={peer}]",
            {"session-state": "established"},
        )
        for peer in ("10.0.1.1", "10.0.1.2")
    ]
    assert [(e.keys["peer-address"], e.value) for e in entries(updates, pattern)] == [
        ("10.0.1.1", "established"),
        ("10.0.1.2", "established"),
    ]


def test_an_update_for_another_path_is_rejected():
    with pytest.raises(ValueError, match="does not match"):
        entries([("/system/name", {})], "/interface[name=*]")


def test_strip_modules_removes_member_name_prefixes_but_keeps_values():
    raw = {"srl_nokia-interfaces:interface": [{"name": "x", "afi": "srl_nokia-common:evpn"}]}
    assert strip_modules(raw) == {"interface": [{"name": "x", "afi": "srl_nokia-common:evpn"}]}


def test_date_and_time_is_parsed_as_aware_utc():
    assert parse_date_and_time("2026-12-19T05:22:16.089Z") == datetime(
        2026, 12, 19, 5, 22, 16, 89000, tzinfo=UTC
    )
    with pytest.raises(ValueError):
        parse_date_and_time("0000:00:01:02 ago")
