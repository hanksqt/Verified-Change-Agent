import json
import sys
from pathlib import Path

import pytest

from vca.checks.probe import Prober
from vca.cli import vca_dev
from vca.device.gnmi import DeviceError
from vca.sim import target
from vca.sim.gnmi_server import make_tls

REPO = Path(__file__).resolve().parents[2]
NODES = ("spine1", "spine2", "leaf1", "leaf2", "leaf3")


@pytest.fixture
def sim(tmp_path, monkeypatch):
    """A repo whose .secrets/ holds test passwords, and a VCA_SIM file for five switches."""
    root = tmp_path / "repo"
    (root / ".secrets").mkdir(parents=True)
    (root / "sot").symlink_to(REPO / "sot")
    for name in ("srl_vca_ro", "srl_vca_rw"):
        (root / ".secrets" / name).write_text("test-only\n")
    make_tls(tmp_path / "tls")
    data = {
        "gnmi": {n: f"127.0.0.1:{50100 + i}" for i, n in enumerate(NODES)},
        "jsonrpc": {n: f"127.0.0.1:{50200 + i}" for i, n in enumerate(NODES)},
        "ca": str(tmp_path / "tls" / "ca.pem"),
        "control": "http://127.0.0.1:50300",
    }
    path = tmp_path / "fabric.json"
    path.write_text(json.dumps(data))
    monkeypatch.setenv("VCA_SIM", str(path))
    return root, path, data


def test_without_vca_sim_every_client_goes_to_the_lab_with_the_lab_ca(monkeypatch):
    monkeypatch.delenv("VCA_SIM", raising=False)
    assert target.load() is None
    assert vca_dev.lab_ca(REPO) == REPO / "lab/clab-vca/.tls/ca/ca.pem"
    fabric = vca_dev.sot.load(REPO).fabric
    argv = Prober(fabric)._argv("h1", "10.100.0.12", ["-c", "3"])
    assert argv == ["docker", "exec", "clab-vca-h1", "ping", "-c", "3", "10.100.0.12"]


def test_vca_sim_sends_gnmi_json_rpc_and_ping_to_the_simulator(sim):
    root, _, data = sim
    assert vca_dev.lab_ca(root) == Path(data["ca"])
    with vca_dev.gnmi_client(root, "leaf2", "vca-ro") as client:
        assert client.target == "127.0.0.1:50103"
    with vca_dev.jsonrpc_client(root, "leaf3") as client:
        assert client.host == "127.0.0.1:50204"
    fabric = vca_dev.sot.load(REPO).fabric
    argv = Prober(fabric)._argv("h1", "10.100.0.12", ["-c", "3"])
    assert argv == [sys.executable, "-m", "vca.sim.ping", "h1", "-c", "3", "10.100.0.12"]


@pytest.mark.parametrize(
    ("change", "message"),
    [(None, "not JSON"),
     ({"gnmi": {"leaf1": "clab-vca-leaf1:57400"}}, "127.0.0.1"),
     ({"jsonrpc": {"leaf1": "10.0.0.1:443"}}, "127.0.0.1"),
     ({"control": "http://example.com"}, "127.0.0.1"),
     ({"ca": "/nonexistent/ca.pem"}, "no CA"),
     ({"extra": 1}, "extra")],
)  # fmt: skip
def test_a_bad_vca_sim_file_is_an_error_never_the_lab(sim, change, message):
    root, path, data = sim
    path.write_text("{not json" if change is None else json.dumps(data | change))
    with pytest.raises(DeviceError, match=message):
        vca_dev.gnmi_client(root, "leaf1")
    with pytest.raises(DeviceError, match=message):
        vca_dev.lab_ca(root)


def test_a_switch_the_simulator_does_not_serve_is_an_error(sim):
    root, _, _ = sim
    with pytest.raises(DeviceError, match="wan1"):
        vca_dev.gnmi_client(root, "wan1")
