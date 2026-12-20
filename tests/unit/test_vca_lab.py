import copy
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vca import sot
from vca.cli import vca_lab

REPO = Path(__file__).resolve().parents[2]
SECRETS = ["srl_vca_rw", "srl_vca_ro", "approval_key", "mcp_tokens.json", "anthropic_api_key"]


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
    assert (root / ".secrets/anthropic_api_key").read_text() == ""  # the operator pastes a key


def test_an_anthropic_key_the_operator_pasted_is_kept(root):
    vca_lab.ensure_secrets(root)
    (root / ".secrets/anthropic_api_key").write_text("pasted-by-the-operator\n")
    assert vca_lab.ensure_secrets(root) == []
    assert (root / ".secrets/anthropic_api_key").read_text() == "pasted-by-the-operator\n"


def test_mcp_tokens_give_each_client_one_token_per_server_it_uses(root):
    vca_lab.ensure_secrets(root)
    tokens = json.loads((root / ".secrets/mcp_tokens.json").read_text())["tokens"]
    assert sorted((t["client_id"], t["server"], tuple(t["scopes"])) for t in tokens) == [
        ("change-agent", "fabric-ro", ("fabric:read",)),
        ("change-agent", "fabric-rw", ("fabric:write",)),
        ("claude-code", "fabric-ro", ("fabric:read",)),
        ("verifier", "fabric-ro", ("fabric:read",)),
        ("verifier", "probe", ("probe:run",)),
    ]
    assert all(re.fullmatch(r"[0-9a-f]{64}", t["token"]) for t in tokens)
    assert len({t["token"] for t in tokens}) == 5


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


class Spawned:
    """Stands in for Popen: records argv and options, hands out pids."""

    def __init__(self):
        self.calls, self.next_pid, self.listening = [], 4000, set()

    def __call__(self, argv, **kwargs):
        self.next_pid += 1
        self.calls.append((argv, kwargs))
        port = next(p for m, p in vca_lab.SERVICES.values() if argv[-1] == m)
        self.listening.add(port)  # it comes up on its own port
        return type("P", (), {"pid": self.next_pid, "poll": lambda self: None})()


def test_services_up_starts_each_server_once_with_its_log(root):
    vca_lab.ensure_secrets(root)
    spawn = Spawned()
    started = vca_lab.services_up(root, spawn=spawn, alive=lambda pid, module: False,
                                  ready=spawn.listening.__contains__)  # fmt: skip
    # the MCP servers first, then the verifier, then the change agent that needs all of them
    assert started == ["fabric-rw", "fabric-ro", "probe", "verifier", "change-agent"]
    assert spawn.calls[3][0] == [sys.executable, "-m", "vca.agents.verifier.app"]
    assert spawn.calls[4][0] == [sys.executable, "-m", "vca.agents.change.app"]
    argv, options = spawn.calls[1]
    assert argv == [sys.executable, "-m", "vca.mcp_servers.fabric_ro"]
    assert options["cwd"] == root and options["start_new_session"] is True
    assert (root / "run/pids/fabric-ro.pid").read_text() == "4002"
    assert (root / "run/logs").is_dir()


def test_services_up_leaves_a_running_server_alone(root):
    vca_lab.ensure_secrets(root)
    (root / "run/pids").mkdir(parents=True)
    (root / "run/pids/probe.pid").write_text("777")
    spawn = Spawned()
    started = vca_lab.services_up(root, spawn=spawn, ready=spawn.listening.__contains__,
                                  alive=lambda pid, module: pid == 777)  # fmt: skip
    assert started == ["fabric-rw", "fabric-ro", "verifier", "change-agent"]
    assert (root / "run/pids/probe.pid").read_text() == "777"


def test_services_up_refuses_a_port_another_process_holds(root):
    vca_lab.ensure_secrets(root)
    spawn = Spawned()
    with pytest.raises(
        vca_lab.LabError, match="fabric-ro was not started: 127.0.0.1:8202 is in use"
    ):
        vca_lab.services_up(root, spawn=spawn, alive=lambda pid, module: False,
                            ready=lambda port: port == 8202 or port in spawn.listening)  # fmt: skip
    assert [argv[-1] for argv, _ in spawn.calls] == ["vca.mcp_servers.fabric_rw"]


@pytest.mark.parametrize(("name", "port"), [("verifier", 8302), ("change-agent", 8301)])
def test_services_up_refuses_an_agent_port_when_another_process_holds_it(root, name, port):
    vca_lab.ensure_secrets(root)
    spawn = Spawned()
    refused = f"{name} was not started: 127.0.0.1:{port} is in use"
    with pytest.raises(vca_lab.LabError, match=refused):
        vca_lab.services_up(root, spawn=spawn, alive=lambda pid, module: False,
                            ready=lambda p: p == port or p in spawn.listening)  # fmt: skip


def test_services_up_needs_the_mcp_tokens(root):
    with pytest.raises(vca_lab.LabError, match="run make secrets first"):
        vca_lab.services_up(root, spawn=Spawned(), ready=lambda port: True)


def test_services_up_fails_when_a_server_never_listens(root):
    vca_lab.ensure_secrets(root)
    with pytest.raises(
        vca_lab.LabError, match="fabric-rw did not start: see run/logs/fabric-rw.log"
    ):
        vca_lab.services_up(root, spawn=Spawned(), alive=lambda pid, module: False,
                            ready=lambda port: False, wait=0.0)  # fmt: skip


def test_services_down_stops_live_servers_and_drops_stale_pid_files(root):
    (root / "run/pids").mkdir(parents=True)
    for name, pid in (("fabric-rw", "501"), ("fabric-ro", "502"), ("probe", "503")):
        (root / f"run/pids/{name}.pid").write_text(pid)
    live, signalled = {502}, []

    def kill(pid, sig):
        signalled.append((pid, sig))
        live.discard(pid)  # it exits on SIGTERM

    stopped = vca_lab.services_down(root, alive=lambda pid, module: pid in live, kill=kill)
    assert stopped == ["fabric-ro"] and signalled == [(502, signal.SIGTERM)]
    assert list((root / "run/pids").iterdir()) == []


def test_alive_needs_the_pid_to_run_that_module():
    assert vca_lab.process_runs(os.getpid(), "pytest") is True
    assert vca_lab.process_runs(os.getpid(), "vca.mcp_servers.fabric_ro") is False
    assert vca_lab.process_runs(2**22 + 1, "pytest") is False
