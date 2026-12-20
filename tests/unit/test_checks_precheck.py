import dataclasses
import json
from pathlib import Path

import yaml

from vca import intent, sot
from vca.checks import health, precheck
from vca.checks.snapshot import load as load_snapshot

REPO = Path(__file__).resolve().parents[2]
FIX = REPO / "tests" / "fixtures"
BASE = sot.load(REPO)
DIFFS = json.loads((FIX / "srl-26.7.2" / "diffs.json").read_text())
NODES = ["spine1", "leaf1", "leaf2", "leaf3"]  # the switches recorded with services applied


def raw(name):
    return yaml.safe_load((FIX / "intents" / f"{name}.yaml").read_text())


def with_services(*names):
    parsed = {raw(f"{n}-create")["name"]: intent.parse_intent(raw(f"{n}-create")) for n in names}
    placement = {
        n: sorted({m.device for m in s.members})
        for n, s in parsed.items()
        if s.type == "l2_segment"
    }
    return dataclasses.replace(BASE, services=parsed, placement=placement)


ALL3 = with_services("web", "app", "tenant-a")
DB = {"type": "l2_segment", "action": "create", "name": "db", "vlan": 300,
      "members": [{"device": "leaf3", "port": "ethernet-1/1"}]}  # fmt: skip


def drained(recorded):
    return recorded("drained").read("leaf1", "bgp_neighbors")


def test_expected_sessions_come_from_the_underlay_links_and_the_loopbacks():
    assert health.expected_sessions(BASE.fabric, "leaf1") == {
        "192.168.11.2": "spine1", "192.168.21.2": "spine2", "10.0.1.1": "spine1",
        "10.0.1.2": "spine2",
    }  # fmt: skip
    mini = BASE.fabric["profiles"]["mini"]
    assert health.expected_sessions(BASE.fabric, "leaf1", mini) == {
        "192.168.11.2": "spine1", "10.0.1.1": "spine1",
    }  # fmt: skip
    assert len(health.expected_sessions(BASE.fabric, "spine1")) == 6


def test_p4_passes_on_the_recorded_fabric_with_its_three_services(recorded):
    result = precheck.check_p4(recorded("services"), ALL3, NODES)
    assert (result.id, result.status) == ("P4", "pass")
    assert result.evidence["imet"] == {
        "web": {"leaf1": 1, "leaf2": 1}, "app": {"leaf1": 1, "leaf3": 1},
    }  # fmt: skip


def test_p4_fails_and_names_each_session_that_is_not_established(recorded):
    reader = recorded("services", answers={("leaf1", "bgp_neighbors"): drained(recorded)})
    result = precheck.check_p4(reader, ALL3, NODES)
    assert result.status == "fail"
    assert result.evidence["reasons"] == ["unhealthy_baseline"]
    assert result.evidence["problems"] == [
        "leaf1 192.168.11.2 (spine1) is active, not established",  # underlay first
        "leaf1 10.0.1.1 (spine1) is opensent, not established",
    ]


def test_p4_fails_when_an_existing_service_has_lost_its_imet_routes(recorded):
    reader = recorded("services", answers={("leaf2", "imet"): []})
    result = precheck.check_p4(reader, ALL3, NODES)
    assert result.evidence["problems"] == [
        "web: leaf2 has 0 IMET destinations for VNI 10100, not 1"
    ]


def test_p3_passes_the_recorded_diff_and_refuses_touch_underlay():
    web = intent.parse_intent(raw("web-create"))
    assert precheck.check_p3(web, DIFFS["web-create"], BASE).status == "pass"
    bad = precheck.check_p3(web, DIFFS["web-create+touch_underlay"], BASE)
    assert (bad.status, bad.evidence["reasons"]) == ("fail", ["out_of_scope"])
    assert bad.summary.startswith("out_of_scope: leaf1: routing-policy / policy export-loopbacks")


def test_p5_writes_a_snapshot_and_points_to_it(recorded, tmp_path):
    result = precheck.check_p5(recorded("services"), ALL3, NODES, tmp_path)
    assert result.status == "pass"
    saved = load_snapshot(result.evidence["path"], BASE.fabric)
    assert saved["id"] == result.evidence["id"] and sorted(saved["devices"]) == sorted(NODES)
    assert sorted(saved["sot"]["services"]) == ["app", "tenant-a", "web"]


def test_p5_fails_when_a_switch_cannot_be_read(recorded, tmp_path):
    result = precheck.check_p5(recorded("services", down={"leaf2"}), BASE, NODES, tmp_path)
    assert result.status == "fail" and "connection refused" in result.evidence["error"]
    assert not (tmp_path / "snapshots").exists()


def test_run_pre_gives_p1_p3_p4_p5_in_order(recorded, tmp_path):
    results = precheck.run_pre(DB, ALL3, {"leaf3": ""}, recorded("services"), tmp_path, NODES)
    assert [(r.id, r.status) for r in results] == [
        ("P1", "pass"), ("P3", "pass"), ("P4", "pass"), ("P5", "pass"),
    ]  # fmt: skip


def test_an_invalid_intent_fails_p1_and_skips_p3(recorded, tmp_path):
    results = precheck.run_pre(DB | {"vlan": 1}, ALL3, {}, recorded("services"), tmp_path, NODES)
    assert [(r.id, r.status) for r in results][:2] == [("P1", "fail"), ("P3", "skip")]


def test_an_imet_destination_with_a_not_programmed_reason_is_a_problem(recorded):
    entries = recorded("services").read("leaf1", "imet")
    web = next(e for e in entries if e.keys["vni"] == "10100")
    broken = type(web)(web.keys, {"not-programmed-reason": "no-destination-index"})
    reader = recorded("services", answers={("leaf1", "imet"): [broken]})
    problems, counts = health.imet_problems(reader, "web", 10100, ["leaf1", "leaf2"])
    assert problems == ["web: leaf1 to 10.0.0.2 is not programmed: no-destination-index"]
    assert counts == {"leaf1": 1, "leaf2": 1}


def test_p3_is_skipped_when_there_are_no_device_diffs(recorded, tmp_path):
    results = precheck.run_pre(DB, ALL3, None, recorded("services"), tmp_path, NODES)
    p3 = results[1]
    assert (p3.id, p3.status, p3.summary) == ("P3", "skip", "no device diffs to check")


def test_p4_expects_the_sessions_of_a_drained_spine_down(recorded):
    reader = recorded("drained")
    nodes = ["spine1", "leaf1"]
    assert precheck.check_p4(reader, BASE, nodes).status == "fail"
    while_drained = dataclasses.replace(BASE, drained=frozenset({"spine1"}))
    assert precheck.check_p4(reader, while_drained, nodes).status == "pass"
    up = precheck.check_p4(recorded("services"), while_drained, nodes)
    assert up.status == "fail"
    assert "leaf1 10.0.1.1 (spine1) is established but should be down" in up.evidence["problems"]
