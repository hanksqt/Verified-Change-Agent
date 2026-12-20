import asyncio
import json
import shutil
from pathlib import Path

import pytest
import yaml
from mcp import Client

from vca import intent, plans, sot
from vca.device.values import Entry
from vca.mcp_servers import fabric_common, fabric_ro
from vca.render import services

REPO = Path(__file__).resolve().parents[2]
INTENTS = REPO / "tests" / "fixtures" / "intents"
CHANGE = "01a29095-8caf-72c0-8f67-0447bb1fac41"


@pytest.fixture
def lab(tmp_path, monkeypatch, recorded):
    """The recorded fabric holds web, app and tenant-a; the SoT here knows only web."""
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    web = (INTENTS / "web-create.yaml").read_text() + "placement: [leaf1, leaf2]\n"
    (tmp_path / "sot" / "services" / "web.yaml").write_text(web)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(fabric_ro, "_reader", lambda: recorded("services"))
    return tmp_path


def call(name, **args):
    async def run():
        async with Client(fabric_ro.server, read_timeout_seconds=30) as client:
            return await client.call_tool(name, args)

    return asyncio.run(run())


def ok(name, **args):
    result = call(name, **args)
    assert not result.is_error, result.content[0].text
    return result.structured_content


def refused(name, **args) -> str:
    result = call(name, **args)
    assert result.is_error
    return result.content[0].text


def test_list_devices_gives_every_device_with_its_role(lab):
    devices = {d["name"]: d for d in ok("list_devices")["devices"]}
    assert sorted(devices) == ["h1", "h2", "h3", "h4", "leaf1", "leaf2", "leaf3", "spine1",
                               "spine2", "wan1"]  # fmt: skip
    assert (devices["spine1"]["role"], devices["leaf1"]["loopback"]) == ("spine", "10.0.0.1/32")
    assert devices["h1"]["role"] == "host"


def test_list_services_joins_the_sot_and_what_the_leaves_hold(lab):
    found = {s["name"]: s for s in ok("list_services")["services"]}
    assert found["web"] == {"name": "web", "type": "l2_segment", "in_sot": True,
                            "leaves": ["leaf1", "leaf2"]}  # fmt: skip
    assert found["app"] == {"name": "app", "type": "l2_segment", "in_sot": False,
                            "leaves": ["leaf1", "leaf3"]}  # fmt: skip
    assert found["tenant-a"]["type"] == "l3_tenant" and found["tenant-a"]["in_sot"] is False


def test_get_state_reads_a_catalog_path(lab):
    state = ok("get_state", device="leaf1", path="bgp_neighbors")
    assert (
        state["pattern"] == "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=*]"
    )
    assert sorted(e["keys"]["peer-address"] for e in state["entries"]) == [
        "10.0.1.1", "10.0.1.2", "192.168.11.2", "192.168.21.2",
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        ({"device": "leaf1", "path": "/system/aaa"}, "is not a path pattern in src/vca/paths.py"),
        ({"device": "spine1", "path": "imet"}, "imet is not read on a spine"),
        ({"device": "h1", "path": "bgp_neighbors"}, "is not a switch of the fabric"),
    ],
)
def test_get_state_refuses_anything_outside_the_catalog(lab, args, reason):
    assert reason in refused("get_state", **args)


def test_bgp_summary_lists_each_session(lab):
    sessions = {s["peer"]: s for s in ok("bgp_summary", device="leaf1")["sessions"]}
    assert set(sessions) == {"10.0.1.1", "10.0.1.2", "192.168.11.2", "192.168.21.2"}
    assert sessions["10.0.1.2"]["state"] == "established"
    assert sessions["10.0.1.2"]["last_established"] == "2026-12-19T17:52:34.900Z"


def test_evpn_service_status_gives_c3_and_c5_inputs(lab):
    status = ok("evpn_service_status", service="web")
    assert status["vni"] == 10100 and status["problems"] == []
    assert {x["leaf"]: (x["imet"], x["want_imet"], x["evpn_macs"]) for x in status["leaves"]} == {
        "leaf1": (1, 1, 1), "leaf2": (1, 1, 1),
    }  # fmt: skip
    assert "no segment named db in the SoT" in refused("evpn_service_status", service="db")


def _save_plan(base, name="web-create"):
    wanted = intent.parse_intent(yaml.safe_load((INTENTS / f"{name}.yaml").read_text()))
    cs = services.render(wanted, sot.load(base))
    plan = plans.Plan(
        change_id=CHANGE, intent=wanted.model_dump(mode="json"), ops=cs.as_dicts(),
        plan_hash="9f2c", p1={}, p2={}, diffs={},
    )  # fmt: skip
    fabric_common.save_plan(base, plan)
    return cs


def test_diff_changeset_is_empty_once_the_plan_runs_and_lists_each_op_before(lab, monkeypatch,
                                                                             recorded):  # fmt: skip
    shutil.rmtree(lab / "sot" / "services")
    (lab / "sot" / "services").mkdir()
    cs = _save_plan(lab)
    assert ok("diff_changeset", change_id=CHANGE) == {"change_id": CHANGE, "differences": [],
                                                       "in_sync": True}  # fmt: skip
    monkeypatch.setattr(fabric_ro, "_reader", lambda: recorded("services", config_folder="gnmi"))
    before = ok("diff_changeset", change_id=CHANGE)
    assert before["in_sync"] is False and len(before["differences"]) == len(cs.ops)
    assert all(d.endswith("not in the running config") for d in before["differences"])


@pytest.mark.parametrize(
    ("change_id", "reason"),
    [(CHANGE, "no plan for change"), ("../../etc", "change id must be a UUIDv7")],
)
def test_diff_changeset_refuses_an_unknown_or_bad_change_id(lab, change_id, reason):
    assert reason in refused("diff_changeset", change_id=change_id)


def test_pending_commits_lists_only_unconfirmed_ones(lab, monkeypatch, recorded):
    assert ok("pending_commits", device="leaf1")["pending"] == []
    commits = recorded("services").read("leaf1", "commits")
    pending = Entry({"id": "166"}, {
        "status": "unconfirmed", "username": "vca-rw", "persist-id": CHANGE,
        "started": "2026-12-19T23:59:00.000Z",
    })  # fmt: skip
    reader = recorded("services", answers={("leaf1", "commits"): [*commits, pending]})
    monkeypatch.setattr(fabric_ro, "_reader", lambda: reader)
    assert ok("pending_commits", device="leaf1")["pending"] == [
        {"id": 166, "status": "unconfirmed", "persist_id": CHANGE, "username": "vca-rw",
         "started": "2026-12-19T23:59:00.000Z"},
    ]  # fmt: skip


def test_snapshot_writes_a_file_under_run_and_returns_its_id(lab):
    taken = ok("snapshot", profile="mini")
    path = Path(taken["path"])
    assert path.parent == lab / "run" / "snapshots" and path.stem == taken["id"]
    assert taken["devices"] == ["spine1", "leaf1", "leaf2"]
    assert json.loads(path.read_text())["sot"]["services"]["web"]["vlan"] == 100
    assert "no profile named big" in refused("snapshot", profile="big")


def test_an_unreachable_switch_is_a_tool_error_with_the_reason(lab, monkeypatch, recorded):
    monkeypatch.setattr(fabric_ro, "_reader", lambda: recorded("services", down={"leaf2"}))
    assert "connection refused" in refused("bgp_summary", device="leaf2")


DRIFT = REPO / "tests" / "fixtures" / "srl-26.7.2" / "drift"
SWITCHES = ["spine1", "spine2", "leaf1", "leaf2", "leaf3"]


def drift_reads(recorded, edit=None, down=()):
    """The drift reads recorded with web, app and tenant-a applied; `edit` changes them first."""
    configs = {}
    for node in SWITCHES:
        reads = json.loads((DRIFT / "services" / f"{node}.json").read_text())
        if edit:
            edit(node, reads)
        configs |= {(node, path): updates for path, updates in reads.items()}
    return recorded("services", configs=configs, down=down)


@pytest.fixture
def drift_lab(tmp_path, monkeypatch, recorded):
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    for path in (DRIFT / "sot-services").glob("*.yaml"):
        shutil.copy(path, tmp_path / "sot" / "services" / path.name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(fabric_ro, "_reader", lambda: drift_reads(recorded))
    return tmp_path


def test_find_drift_finds_nothing_on_a_fabric_built_from_the_sot(drift_lab):
    assert ok("find_drift") == {"devices": SWITCHES, "findings": [], "in_sync": True}
    assert ok("find_drift", profile="mini")["devices"] == ["spine1", "leaf1", "leaf2"]


def test_find_drift_names_the_switch_and_the_leaf_set_by_hand(drift_lab, monkeypatch, recorded):
    def describe(node, reads):
        if node == "leaf2":
            reads["/interface[name=ethernet-1/1]"][0][1]["description"] = "set by hand"

    monkeypatch.setattr(fabric_ro, "_reader", lambda: drift_reads(recorded, describe))
    assert ok("find_drift") == {
        "devices": SWITCHES, "in_sync": False,
        "findings": [{"device": "leaf2", "path": "/interface[name=ethernet-1/1]/description",
                      "change": "added", "expected": None, "running": "set by hand"}],
    }  # fmt: skip


def test_find_drift_refuses_an_unknown_profile_and_names_a_switch_that_is_down(
    drift_lab, monkeypatch, recorded
):
    assert "no profile named big" in refused("find_drift", profile="big")
    monkeypatch.setattr(fabric_ro, "_reader", lambda: drift_reads(recorded, down={"leaf3"}))
    assert "connection refused" in refused("find_drift")
