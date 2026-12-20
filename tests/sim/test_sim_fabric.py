"""The simulated fabric as the code sees it: five switches over gNMI and JSON-RPC on 127.0.0.1 with
a throwaway CA, the fabric model behind them, and the ping helper. VCA_SIM points the real clients
at it; nothing here reaches Docker or the lab."""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from vca import intent, sot
from vca.checks.probe import COUNTS
from vca.cli import vca_dev
from vca.device.jsonrpc import JsonRpcError
from vca.device.pathparse import elements
from vca.device.values import entries
from vca.paths import PATHS
from vca.render import scope, services
from vca.sim import fabric as sim_fabric

REPO = Path(__file__).resolve().parents[2]
DIFFS = json.loads((REPO / "tests/fixtures/srl-26.7.2/diffs.json").read_text())
# What was configured on the lab when each recorded diff was taken.
BEFORE = {
    "app-create": [],
    "app-detach-leaf1": ["app-create"],
    "spine1-drain": [],
    "spine1-undrain": ["spine1-drain"],
    "tenant-a-create": ["web-create", "app-create"],
    "web-create": [],
    "web-create+touch_underlay": [],
    "web-delete": ["web-create"],
}


def repo_copy(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".secrets").mkdir(parents=True)
    (root / "sot").symlink_to(REPO / "sot")
    for name in ("srl_vca_ro", "srl_vca_rw"):
        (root / ".secrets" / name).write_text(f"test-only-{name}\n")
    return root


@pytest.fixture
def sim(tmp_path, monkeypatch):
    root = repo_copy(tmp_path)
    running = sim_fabric.start(root, root / "run" / "sim")
    monkeypatch.setenv("VCA_SIM", str(root / "run" / "sim" / "fabric.json"))
    yield root, running
    running.stop()


def load(name: str):
    return intent.parse_intent(
        yaml.safe_load((REPO / "tests/fixtures/intents" / f"{name}.yaml").read_text())
    )


def configure(running, *names: str):
    """Apply intents the way a confirmed change would leave them: straight into running config."""
    current = sot.load(REPO)
    for name in names:
        wanted = load(name)
        for op in services.render(wanted, current).as_dicts():
            device = running.devices[op["device"]]
            device.set([(op["op"], elements(op["path"]), op.get("value"))], None, "vca-rw")
        if wanted.type in ("l2_segment", "l3_tenant"):
            done = current.services | {wanted.name: wanted}
            current = sot.Sot(current.fabric, current.baseline, done, current.placement)
    return current


def test_every_catalog_path_reads_over_gnmi_on_every_switch_it_applies_to(sim):
    root, _ = sim
    roles = sot.switch_roles(sot.load(REPO).fabric)
    for node, role in roles.items():
        with vca_dev.gnmi_client(root, node, "vca-ro") as client:
            for spec in (s for s in PATHS if role in s.roles):
                kind = "CONFIG" if spec.config else "ALL"
                found = entries(client.get([spec.pattern], type=kind), spec.pattern)
                if spec.baseline:
                    assert found, f"{node} {spec.name} is empty on the baseline"


def test_validate_refuses_an_out_of_range_vni_with_the_message_the_switch_gives(sim):
    root, _ = sim
    path = "/tunnel-interface[name=vxlan1]/vxlan-interface[index=999]"
    with vca_dev.jsonrpc_client(root, "leaf1") as client:
        client.validate([("update", path, {"type": "bridged", "ingress": {"vni": 10999}})])
        with pytest.raises(JsonRpcError) as caught:
            client.validate([("update", path, {"type": "bridged", "ingress": {"vni": 16777216}})])
    recorded = json.loads(
        (REPO / "tests/fixtures/srl-26.7.2/jsonrpc/leaf1-validate-bad-vni.json").read_text()
    )["response"]["error"]["message"]
    assert recorded.startswith(str(caught.value).split("validate: ", 1)[1])


@pytest.mark.parametrize("name", sorted(DIFFS))
def test_the_diff_names_the_same_paths_as_the_switch_did(sim, name):
    root, running = sim
    current = configure(running, *BEFORE[name])
    wanted, _, fault = name.partition("+")
    changeset = services.render(load(wanted), current, fault or None)
    for device, recorded in DIFFS[name].items():
        with vca_dev.jsonrpc_client(root, device) as client:
            text = client.diff(changeset.ops_for(device))
        assert sorted(set(scope.diff_changes(text))) == sorted(set(scope.diff_changes(recorded)))


def test_bad_credentials_are_refused_on_both_protocols(sim):
    root, _ = sim
    (root / ".secrets" / "srl_vca_rw").write_text("wrong\n")
    with pytest.raises(JsonRpcError, match="401"), vca_dev.jsonrpc_client(root, "leaf1") as client:
        client.validate([])
    with pytest.raises(vca_dev.DeviceError), vca_dev.gnmi_client(root, "leaf1", "vca-rw") as c:
        c.get(["/interface[name=*]/oper-state"])


def ping(*args: str) -> str:
    argv = [sys.executable, "-m", "vca.sim.ping", *args]
    return subprocess.run(argv, capture_output=True, text=True, timeout=30).stdout  # noqa: S603


def test_the_ping_helper_prints_what_ping_prints_and_answers_from_the_model(sim):
    _, running = sim
    assert COUNTS.search(ping("h1", "-c", "3", "-W", "1", "10.100.0.12")).groups() == ("3", "0")
    configure(running, "web-create")
    assert COUNTS.search(ping("h1", "-c", "3", "-W", "1", "10.100.0.12")).groups() == ("3", "3")
    out = ping("h1", "-i", "0.1", "-O", "-W", "1", "-w", "1", "10.100.0.12")
    assert "64 bytes from 10.100.0.12: icmp_seq=1 " in out
    sent, received = map(int, COUNTS.search(out).groups())
    assert 8 <= sent <= 11 and received == sent


def test_vca_sim_up_serves_until_down_and_leaves_no_process(tmp_path):
    root = repo_copy(tmp_path)
    up = subprocess.run([sys.executable, "-m", "vca.sim", "up"], cwd=root,  # noqa: S603
                        capture_output=True, text=True, timeout=60)  # fmt: skip
    assert up.returncode == 0, up.stdout + up.stderr
    pid = int((root / "run" / "pids" / "sim.pid").read_text())
    target = json.loads((root / "run" / "sim" / "fabric.json").read_text())
    assert sorted(target["gnmi"]) == ["leaf1", "leaf2", "leaf3", "spine1", "spine2"]
    again = subprocess.run([sys.executable, "-m", "vca.sim", "up"], cwd=root,  # noqa: S603
                           capture_output=True, text=True, timeout=60)  # fmt: skip
    assert again.returncode == 0 and "already running" in again.stdout
    down = subprocess.run([sys.executable, "-m", "vca.sim", "down"], cwd=root,  # noqa: S603
                          capture_output=True, text=True, timeout=60)  # fmt: skip
    assert down.returncode == 0, down.stderr
    deadline = time.monotonic() + 10
    while Path(f"/proc/{pid}").exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not Path(f"/proc/{pid}").exists()
    assert not (root / "run" / "pids" / "sim.pid").exists()
    assert not (root / "run" / "sim" / "fabric.json").exists()
