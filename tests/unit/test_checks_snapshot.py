import dataclasses
import json
from pathlib import Path

import pytest

from vca import intent, sot
from vca.checks import snapshot

REPO = Path(__file__).resolve().parents[2]
FABRIC = sot.load(REPO).fabric
NODES = ["spine1", "leaf1", "leaf2", "leaf3"]
WEB = {"type": "l2_segment", "action": "create", "name": "web", "vlan": 100,
       "members": [{"device": "leaf1", "port": "ethernet-1/1"},
                   {"device": "leaf2", "port": "ethernet-1/1"}]}  # fmt: skip


@pytest.fixture
def taken(recorded):
    # Expected numbers below were counted in the raw JSON of tests/fixtures/srl-26.7.2/services/.
    return snapshot.take(recorded("services"), FABRIC, NODES)


def test_imet_destinations_are_counted_per_vni(taken):
    imet = {n: d.get("imet") for n, d in taken["devices"].items()}
    assert imet == {
        "spine1": None,
        "leaf1": {"10100": 1, "10200": 1},
        "leaf2": {"10100": 1},
        "leaf3": {"10200": 1},
    }


def test_mac_tables_and_routes_are_sized_per_network_instance(taken):
    devices = taken["devices"]
    assert devices["leaf1"]["macs"] == {"mac-app": 5, "mac-web": 5}
    assert devices["leaf2"]["macs"] == {"mac-web": 5}
    assert devices["leaf1"]["routes"] == {"default": 11, "ipvrf-tenant-a": 11}
    assert devices["leaf3"]["routes"] == {"default": 11, "ipvrf-tenant-a": 8}
    assert devices["spine1"]["routes"] == {"default": 13}


def test_sessions_keep_state_last_established_and_transitions(taken):
    sessions = taken["devices"]["leaf1"]["sessions"]
    assert sorted(sessions) == ["10.0.1.1", "10.0.1.2", "192.168.11.2", "192.168.21.2"]
    assert sessions["10.0.1.2"] == {
        "state": "established",
        "last_established": "2026-12-19T17:52:34.900Z",
        "transitions": 1,
    }
    assert len(taken["devices"]["spine1"]["sessions"]) == 6


def test_the_last_commit_id_is_kept_per_switch(taken):
    assert taken["devices"]["leaf3"]["last_commit"] == 35


def test_each_network_instance_config_is_hashed_and_a_change_shows(recorded, taken):
    hashes = taken["devices"]["leaf1"]["config"]
    assert sorted(hashes) == ["default", "ipvrf-tenant-a", "mac-app", "mac-web", "mgmt"]
    assert all(len(h) == 64 for h in hashes.values())
    reader = recorded("services")
    changed = [e for e in reader.read("leaf1", "ni_config")]
    web = next(e for e in changed if e.keys["name"] == "mac-web")
    changed[changed.index(web)] = type(web)(web.keys, web.value | {"description": "edited"})
    again = snapshot.take(recorded("services", answers={("leaf1", "ni_config"): changed}), FABRIC,
                          ["leaf1"])  # fmt: skip
    diff = {n for n, h in again["devices"]["leaf1"]["config"].items() if hashes[n] != h}
    assert diff == {"mac-web"}


def test_save_then_load_gives_the_same_snapshot(taken, tmp_path):
    path = snapshot.save(taken, tmp_path)
    assert path == tmp_path / "snapshots" / f"{taken['id']}.json"
    assert snapshot.load(path, FABRIC) == taken


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (None, "no snapshot at"),
        ("not json", "not a snapshot"),
        (json.dumps({"id": "x"}), "not a snapshot"),
        (json.dumps({"id": "x", "lab": "other", "taken": "t", "devices": {}}), "lab other"),
        (json.dumps({"id": "x", "lab": "vca", "taken": "t", "devices": {"leaf9": {}}}), "leaf9"),
        (json.dumps({"id": "x", "lab": "vca", "taken": "t", "devices": []}), "not a snapshot"),
    ],
)
def test_a_missing_broken_or_foreign_snapshot_is_refused(tmp_path, content, message):
    path = tmp_path / "s.json"
    if content is not None:
        path.write_text(content)
    with pytest.raises(snapshot.SnapshotError, match=message):
        snapshot.load(path, FABRIC)


def test_the_sot_kept_in_a_snapshot_comes_back_as_it_was(taken, tmp_path):
    base = sot.load(REPO)
    web = intent.parse_intent(json.loads(json.dumps(WEB)))
    before = dataclasses.replace(
        base, services={"web": web}, placement={"web": ["leaf1", "leaf2", "leaf3"]},
        drained=frozenset({"spine1"}),
    )  # fmt: skip
    path = snapshot.save(snapshot.with_sot(taken, before), tmp_path)
    again = snapshot.sot_before(snapshot.load(path, FABRIC), base)
    assert again.services == {"web": web} and again.placement == {
        "web": ["leaf1", "leaf2", "leaf3"]
    }
    assert again.drained == {"spine1"}  # the undrain has rewritten sot/ by the post-check
    assert again.fabric is base.fabric


def test_a_snapshot_without_the_sot_cannot_give_it_back(taken):
    with pytest.raises(snapshot.SnapshotError, match="holds no SoT"):
        snapshot.sot_before(taken, sot.load(REPO))
    broken = taken | {"sot": {"services": {"web": {"type": "l2_segment"}}, "placement": {}}}
    with pytest.raises(snapshot.SnapshotError, match="holds no SoT"):
        snapshot.sot_before(broken, sot.load(REPO))
