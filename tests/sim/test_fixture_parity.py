"""The simulator answers a Get the way the lab did: for every catalog path recorded on the lab at
the baseline (tests/fixtures/srl-26.7.2/gnmi), the same key names, every leaf the code reads that
the switch carried, and the same identities where the code relies on them. Ids the switch assigns
itself (route ids, next-hop-group indexes) and ports nobody configured are not compared."""

import json
from pathlib import Path

import pytest

from vca import sot
from vca.checks import drift
from vca.checks.core import GnmiReader
from vca.cli import vca_dev
from vca.device.values import entries
from vca.paths import by_name
from vca.sim import fabric as sim_fabric

REPO = Path(__file__).resolve().parents[2]
RECORDED = sorted((REPO / "tests/fixtures/srl-26.7.2/gnmi").glob("*.json"))


@pytest.fixture(scope="module")
def sim(tmp_path_factory):
    root = tmp_path_factory.mktemp("parity") / "repo"
    (root / ".secrets").mkdir(parents=True)
    (root / "sot").symlink_to(REPO / "sot")
    for name in ("srl_vca_ro", "srl_vca_rw"):
        (root / ".secrets" / name).write_text("test-only\n")
    running = sim_fabric.start(root, root / "run" / "sim")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VCA_SIM", str(running.target))
        yield root
    running.stop()


def recorded(path: Path):
    data = json.loads(path.read_text())
    return entries([tuple(u) for u in data["updates"]], data["pattern"])


@pytest.mark.parametrize("path", RECORDED, ids=lambda p: p.stem)
def test_the_simulator_answers_with_the_structure_the_lab_recorded(sim, path):
    node, name = path.stem.split("-", 1)
    spec = by_name(name)
    lab = recorded(path)
    with vca_dev.gnmi_client(sim, node, "vca-ro") as client:
        got = entries(client.get([spec.pattern], type="CONFIG" if spec.config else "ALL"),
                      spec.pattern)  # fmt: skip
    assert bool(got) == bool(lab), f"{node} {name}: lab {len(lab)} entries, simulator {len(got)}"
    assert {tuple(sorted(e.keys)) for e in got} <= {tuple(sorted(e.keys)) for e in lab}
    carried = {leaf for e in lab for leaf in spec.leaves if leaf in e.value}
    assert carried <= {leaf for e in got for leaf in spec.leaves if leaf in e.value}


@pytest.mark.parametrize(("node", "name", "key"),
                         [("leaf1", "bgp_neighbors", "peer-address"),
                          ("spine1", "bgp_neighbors", "peer-address")])  # fmt: skip
def test_the_simulator_has_the_lab_s_bgp_peers(sim, node, name, key):
    lab = {
        e.keys[key] for e in recorded(REPO / f"tests/fixtures/srl-26.7.2/gnmi/{node}-{name}.json")
    }
    with vca_dev.gnmi_client(sim, node, "vca-ro") as client:
        got = {e.keys[key] for e in entries(client.get([by_name(name).pattern]),
                                            by_name(name).pattern)}  # fmt: skip
    assert got == lab


@pytest.mark.parametrize("node", ["leaf1", "spine1"])
def test_configured_interfaces_and_loopback_routes_are_the_lab_s(sim, node):
    gnmi = REPO / "tests/fixtures/srl-26.7.2/gnmi"
    lab_ports = {e.keys["name"] for e in recorded(gnmi / f"{node}-interfaces.json")}
    lab_loops = {e.keys["ipv4-prefix"] for e in recorded(gnmi / f"{node}-default_routes.json")
                 if e.keys["ipv4-prefix"].startswith("10.0.")}  # fmt: skip
    with vca_dev.gnmi_client(sim, node, "vca-ro") as client:
        ports = entries(client.get([by_name("interfaces").pattern]), by_name("interfaces").pattern)
        routes = by_name("default_routes").pattern
        loops = {e.keys["ipv4-prefix"] for e in entries(client.get([routes]), routes)
                 if e.keys["ipv4-prefix"].startswith("10.0.")}  # fmt: skip
    assert {e.keys["name"] for e in ports} <= lab_ports
    assert loops == lab_loops


@pytest.mark.parametrize("node", ["spine1", "spine2", "leaf1", "leaf2", "leaf3"])
def test_drift_reads_the_simulator_s_baseline_as_it_read_the_lab_s(sim, node):
    lab = json.loads((REPO / f"tests/fixtures/srl-26.7.2/drift/baseline/{node}.json").read_text())
    reader = GnmiReader(lambda n: vca_dev.gnmi_client(sim, n, "vca-ro"))
    current = sot.load(REPO)
    names = {e.keys["name"] for e in entries(reader.config(node, [drift.NI_TYPES])[drift.NI_TYPES],
                                             drift.NI_TYPES)}  # fmt: skip
    reads = drift.reads(current.fabric, node, sorted(names - set(drift.KEEP)))
    found = drift.running(reader.config(node, reads))
    assert found == drift.running({p: [tuple(u) for u in lab[p]] for p in reads})
    assert drift.compare(node, drift.expected(current, node), found) == []
