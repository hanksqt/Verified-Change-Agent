"""vca-lab reset against the gNMI simulator: one commit-confirmed change back to the baseline."""

import shutil
from pathlib import Path

import pytest

from vca.cli import vca_lab
from vca.device import tx
from vca.device.gnmi import GnmiClient
from vca.device.lock import FabricLock
from vca.sim.gnmi_server import SimDevice, serve

REPO = Path(__file__).resolve().parents[2]
PASSWORD = "SimPassword1"
HOST_PORT = {"admin-state": "enable", "vlan-tagging": True}


def leaf(ports):
    return {
        "interface": [
            {"name": "irb0", "subinterface": [{"index": 100}]},
            *[
                {
                    "name": p,
                    **HOST_PORT,
                    "description": "set by hand",
                    "subinterface": [{"index": 100, "type": "bridged"}],
                }
                for p in ports
            ],
        ],
        "network-instance": [
            {"name": "default", "type": "default"},
            {"name": "mgmt", "type": "ip-vrf", "description": "never touched"},
            {"name": "mac-web", "type": "mac-vrf"},
        ],
        "tunnel-interface": [{"name": "vxlan1", "vxlan-interface": [{"index": 100}]}],
    }


def drained_spine():
    groups = [{"group-name": g, "admin-state": "disable"} for g in ("underlay", "overlay")]
    return {
        "network-instance": [
            {"name": "default", "type": "default", "protocols": {"bgp": {"group": groups}}},
            {"name": "mgmt", "type": "ip-vrf"},
        ]
    }


@pytest.fixture
def lab(tls, tmp_path):
    directory, ca = tls
    configs = {
        "spine1": drained_spine(),
        "leaf1": leaf(["ethernet-1/1", "ethernet-1/2"]),
        "leaf2": leaf(["ethernet-1/1"]),
    }
    devices = {n: SimDevice(n, {"vca-rw": PASSWORD}, c) for n, c in configs.items()}
    fabric = serve(devices, directory)
    root = tmp_path / "repo"
    shutil.copytree(REPO / "sot", root / "sot")
    shutil.copy(REPO / "tests/fixtures/intents/web-create.yaml", root / "sot/services/web.yaml")
    (root / "sot/drained.yaml").write_text("spines: [spine1]\n")

    def connect(name):
        return tx.GnmiDevice(GnmiClient(fabric.address[name], ca, "vca-rw", PASSWORD, timeout=5))

    yield root, devices, connect
    fabric.stop()


def names(device, kind):
    return [e["name"] for e in device.running.get(kind, [])]


def test_reset_undoes_services_drift_and_drains_in_one_confirmed_change(lab):
    root, devices, connect = lab
    counts = vca_lab.reset(root, connect, profile="mini")
    # leaf1: delete mac-web, vxlan-interface 100 and irb0, replace 2 host ports; leaf2 has 1 port.
    assert counts == {"spine1": 2, "leaf1": 5, "leaf2": 4}
    for name in ("leaf1", "leaf2"):
        running = devices[name].running
        assert names(devices[name], "network-instance") == ["default", "mgmt"]
        assert running["network-instance"][1]["description"] == "never touched"
        assert running["tunnel-interface"][0].get("vxlan-interface", []) == []
        assert "irb0" not in names(devices[name], "interface")
        for port in running["interface"]:
            assert {k: v for k, v in port.items() if k != "name"} == HOST_PORT
    groups = devices["spine1"].running["network-instance"][0]["protocols"]["bgp"]["group"]
    assert {g["admin-state"] for g in groups} == {"enable"}
    assert [[c["status"] for c in d.commits] for d in devices.values()] == [["complete"]] * 3
    assert sorted(p.name for p in (root / "sot/services").iterdir()) == [".gitkeep"]
    assert not (root / "sot/drained.yaml").exists()


def test_a_second_reset_finds_the_baseline_and_writes_nothing(lab):
    root, devices, connect = lab
    vca_lab.reset(root, connect, profile="mini")
    assert vca_lab.reset(root, connect, profile="mini") == {"spine1": 0, "leaf1": 0, "leaf2": 0}
    assert [len(d.commits) for d in devices.values()] == [1, 1, 1]


def test_reset_refuses_while_a_live_change_holds_the_fabric_lock(lab):
    root, devices, connect = lab
    lock = FabricLock(root / "run" / "locks" / "fabric.lock")
    lock.acquire("01a2906a-8aeb-712f-b474-947e8536cc83")
    try:
        with pytest.raises(vca_lab.LabError, match="01a2906a-8aeb-712f-b474-947e8536cc83"):
            vca_lab.reset(root, connect, profile="mini")
    finally:
        lock.release()
    assert [d.commits for d in devices.values()] == [[], [], []]
    assert (root / "sot/services/web.yaml").exists()


def test_an_unknown_profile_is_refused_before_any_device_is_read(lab):
    root, _, connect = lab
    with pytest.raises(vca_lab.LabError, match="no profile named huge"):
        vca_lab.reset(root, connect, profile="huge")
