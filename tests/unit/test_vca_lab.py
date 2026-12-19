import copy
import json
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vca import sot
from vca.cli import vca_lab

REPO = Path(__file__).resolve().parents[2]
SECRETS = ["srl_vca_rw", "srl_vca_ro", "approval_key"]


@pytest.fixture
def root(tmp_path):
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    return tmp_path


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_secrets_are_created_private_with_random_values(root):
    assert sorted(vca_lab.ensure_secrets(root)) == sorted(SECRETS)

    assert mode(root / ".secrets") == 0o700
    for name in SECRETS:
        assert mode(root / ".secrets" / name) == 0o600
    assert re.fullmatch(r"[A-Za-z0-9]{24}", (root / ".secrets/srl_vca_rw").read_text())
    assert re.fullmatch(r"[0-9a-f]{64}", (root / ".secrets/approval_key").read_text())
    assert (root / ".secrets/srl_vca_rw").read_text() != (root / ".secrets/srl_vca_ro").read_text()


def test_a_second_secrets_run_creates_nothing_and_keeps_every_value(root):
    vca_lab.ensure_secrets(root)
    before = {n: (root / ".secrets" / n).read_text() for n in SECRETS}

    assert vca_lab.ensure_secrets(root) == []
    assert {n: (root / ".secrets" / n).read_text() for n in SECRETS} == before


def test_startup_without_secrets_fails_and_writes_nothing(root):
    with pytest.raises(vca_lab.LabError, match="run make secrets first"):
        vca_lab.write_startup(root)
    assert not (root / "run").exists()


def test_startup_files_hold_the_secret_passwords_and_only_those_files_are_private(root):
    vca_lab.ensure_secrets(root)
    rw = (root / ".secrets/srl_vca_rw").read_text()

    written = vca_lab.write_startup(root)

    assert sorted(p.name for p in written) == [
        "leaf1.cli",
        "leaf2.cli",
        "leaf3.cli",
        "spine1.cli",
        "spine2.cli",
        "wan1.conf",
    ]
    leaf1 = root / "run/startup/leaf1.cli"
    assert f"user vca-rw password {rw} role [vca-change]" in leaf1.read_text()
    assert mode(leaf1) == 0o600
    assert mode(root / "run/startup/wan1.conf") == 0o644


def test_the_cli_names_what_it_created_and_never_prints_a_value(root, monkeypatch):
    monkeypatch.chdir(root)
    result = CliRunner().invoke(vca_lab.app, ["secrets"])

    assert result.exit_code == 0
    assert "created .secrets/srl_vca_rw" in result.output
    assert (root / ".secrets/srl_vca_rw").read_text() not in result.output


def test_the_cli_startup_error_is_one_line_and_exit_code_1(root, monkeypatch):
    monkeypatch.chdir(root)
    result = CliRunner().invoke(vca_lab.app, ["startup"])

    assert result.exit_code == 1
    assert "run make secrets first" in result.output


# Recorded from leaf1 and spine1 on 26.7.2 after Phase 5 checks 1 to 5. leaf1 still had the empty
# `interface irb0 {}` that deleting tenant-a leaves behind.
READS = json.loads((REPO / "tests/fixtures/srl-26.7.2/reset-reads.json").read_text())
NI = "/network-instance[name=*]/type"
VXLAN = "/tunnel-interface[name=vxlan1]/vxlan-interface[index=*]"
GROUPS = "/network-instance[name=default]/protocols/bgp/group[group-name=*]/admin-state"
PORT1, PORT2 = "/interface[name=ethernet-1/1]", "/interface[name=ethernet-1/2]"
HOST_PORT = {"admin-state": "enable", "vlan-tagging": True}


def reset_ops(node, snapshot):
    ops = vca_lab.reset_ops(sot.load(REPO).fabric, node, snapshot)
    return sorted((o.op, o.path, o.value) for o in ops)


def test_reset_reads_name_every_host_port_of_the_switch():
    fabric = sot.load(REPO).fabric
    assert sorted(vca_lab.reset_reads(fabric, "leaf1")) == sorted(READS["leaf1"])
    assert sorted(vca_lab.reset_reads(fabric, "spine1")) == sorted(READS["spine1"])


def test_a_spine_at_baseline_needs_no_change():
    assert reset_ops("spine1", READS["spine1"]) == []


def test_the_empty_irb0_left_by_a_tenant_delete_is_removed():
    assert reset_ops("leaf1", READS["leaf1"]) == [("delete", "/interface[name=irb0]", None)]


def test_services_drift_and_a_drain_are_undone_but_default_and_mgmt_stay():
    snap = copy.deepcopy(READS["leaf1"])
    snap[NI][0][1]["srl_nokia-network-instance:network-instance"] += [
        {"name": "mac-web", "type": "srl_nokia-network-instance:mac-vrf"},
        {"name": "ipvrf-tenant-a", "type": "srl_nokia-network-instance:ip-vrf"},
    ]
    snap[VXLAN][0][1]["vxlan-interface"] = [{"index": 100}, {"index": 501}]
    port = snap[PORT1][0][1]
    port["description"] = "set by hand"  # S16 drift
    port["subinterface"] = [{"index": 100, "type": "srl_nokia-interfaces:bridged"}]
    snap[PORT2] = []  # the port's config is gone altogether
    snap[GROUPS][0][1]["group"][1]["admin-state"] = "disable"
    assert reset_ops("leaf1", snap) == [
        ("delete", "/interface[name=irb0]", None),
        ("delete", "/network-instance[name=ipvrf-tenant-a]", None),
        ("delete", "/network-instance[name=mac-web]", None),
        ("delete", "/tunnel-interface[name=vxlan1]/vxlan-interface[index=100]", None),
        ("delete", "/tunnel-interface[name=vxlan1]/vxlan-interface[index=501]", None),
        ("replace", PORT1, HOST_PORT),
        ("replace", PORT2, HOST_PORT),
        (
            "update",
            "/network-instance[name=default]/protocols/bgp/group[group-name=underlay]/admin-state",
            "enable",
        ),
    ]


def test_vca_lab_loads_without_the_generated_grpc_stubs():
    # make lab-up runs vca-lab secrets and startup, which must work before make protos.
    code = "import sys; sys.modules['vca.device._gen'] = None; import vca.cli.vca_lab"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert done.returncode == 0, done.stderr[-400:]
