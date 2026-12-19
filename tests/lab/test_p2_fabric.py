"""Phase 2 check: the baseline fabric on the running lab (VCA_PROFILE=mini for the mini lab).

gnmic gets credentials through GNMIC_USERNAME and GNMIC_PASSWORD, never argv, and TLS is verified
with the lab CA. Every check that waits on the network polls with a deadline.
"""

import ipaddress
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from vca import sot

REPO = Path(__file__).resolve().parents[2]
SOT = sot.load(REPO)
FABRIC = SOT.fabric
LAB = FABRIC["lab"]
CA = REPO / "lab" / f"clab-{LAB}" / ".tls" / "ca" / "ca.pem"
PROFILE = FABRIC["profiles"][os.environ.get("VCA_PROFILE", "full")]
DEVICES = {name: FABRIC["devices"][name] for name in PROFILE}
UNDERLAY = [
    link
    for link in FABRIC["links"]
    if link["purpose"] == "underlay"
    and {link["a"].split(":")[0], link["b"].split(":")[0]} <= set(PROFILE)
]
ROLES = sot.switch_roles(FABRIC, PROFILE)
SPINES = [name for name, role in ROLES.items() if role == "spine"]
LEAVES = [name for name, role in ROLES.items() if role == "leaf"]
SWITCHES = SPINES + LEAVES
HOSTS = [name for name, d in DEVICES.items() if d["kind"] == "linux"]
USERS = {name: spec["secret"] for name, spec in SOT.baseline["users"].items()}


def run(cmd, env=None, timeout=60):
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)  # noqa: S603


def gnmic(node, user, *args):
    secret = (REPO / ".secrets" / USERS[user]).read_text().strip()
    env = {**os.environ, "GNMIC_USERNAME": user, "GNMIC_PASSWORD": secret}
    target = ["-a", f"clab-{LAB}-{node}:57400", "--tls-ca", str(CA), "--timeout", "10s"]
    return run(["gnmic", *target, "-e", "json_ietf", *args], env=env)


def get(node, path, user="vca-ro"):
    """The value objects of a gNMI Get, as gnmic prints them."""
    result = gnmic(node, user, "get", "--path", path)
    assert result.returncode == 0, f"{node} get {path}: {result.stderr.strip()}"
    return [
        v for n in json.loads(result.stdout) for u in n["updates"] for v in u["values"].values()
    ]


def poll(check, timeout=60, interval=2):
    """Call check() until it returns without AssertionError or the deadline passes."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return check()
        except AssertionError:
            if time.monotonic() >= deadline:
                raise
        time.sleep(interval)


def docker_exec(node, *cmd):
    return run(["docker", "exec", f"clab-{LAB}-{node}", *cmd])


def addr(prefix):
    return str(ipaddress.IPv4Interface(prefix).ip)


def test_1_every_lab_container_is_running():
    # Containerlab 0.83 also starts a "<node>-netns" helper per SR Linux node; those are not nodes.
    result = run(
        ["docker", "ps", "--format", "{{.Names}}", "--filter", f"label=containerlab={LAB}"]
    )
    nodes = [n for n in result.stdout.split() if not n.endswith("-netns")]
    assert sorted(nodes) == sorted(f"clab-{LAB}-{name}" for name in PROFILE)


@pytest.mark.parametrize("node", SWITCHES)
def test_2_switch_answers_gnmi_capabilities_over_verified_tls_as_vca_ro(node):
    result = gnmic(node, "vca-ro", "capabilities")
    assert result.returncode == 0, result.stderr
    assert "gNMI version" in result.stdout


def expected_sessions(node):
    """(underlay, overlay) session counts for a switch, from the links in this profile."""
    if node in SPINES:
        return sum(link["a"].startswith(f"{node}:") for link in UNDERLAY), len(LEAVES)
    return sum(link["b"].startswith(f"{node}:") for link in UNDERLAY), len(SPINES)


@pytest.mark.parametrize("node", SWITCHES)
def test_3_switch_has_every_underlay_and_overlay_session_established(node):
    def check():
        (bgp,) = get(node, "/network-instance[name=default]/protocols/bgp/neighbor")
        up = [n["peer-group"] for n in bgp["neighbor"] if n["session-state"] == "established"]
        assert (up.count("underlay"), up.count("overlay")) == expected_sessions(node)

    poll(check)


def next_hop_count(node, prefix):
    (table,) = get(
        node,
        f"/network-instance[name=default]/route-table/ipv4-unicast/route[ipv4-prefix={prefix}]",
    )
    (route,) = table["route"]
    nhg = route["next-hop-group"]
    (group,) = get(node, f"/network-instance[name=default]/route-table/next-hop-group[index={nhg}]")
    # A Get with every key given returns the list entry itself.
    return len(group["next-hop"])


@pytest.mark.parametrize("node", LEAVES)
def test_4_leaf_reaches_every_other_leaf_loopback_over_every_spine(node):
    for other in LEAVES:
        if other != node:
            prefix = DEVICES[other]["loopback"]
            poll(lambda prefix=prefix: _assert_ecmp(node, prefix))


def _assert_ecmp(node, prefix):
    assert next_hop_count(node, prefix) == len(SPINES), f"{node} {prefix}"


def test_5_leaf1_pings_the_last_leaf_from_system0():
    src, dst = addr(DEVICES[LEAVES[0]]["loopback"]), addr(DEVICES[LEAVES[-1]]["loopback"])

    def check():
        result = docker_exec(
            LEAVES[0], "sr_cli", f"ping {dst} network-instance default -c 3 -I {src}"
        )
        assert result.returncode == 0 and " 0% packet loss" in result.stdout, result.stdout

    poll(check)


@pytest.mark.parametrize("host", HOSTS)
def test_6_host_has_its_vlan_address(host):
    link = next(link for link in FABRIC["links"] if link["b"] == f"{host}:eth1")
    vif = f"eth1.{link['vlan']}"
    result = docker_exec(host, "ip", "-4", "-o", "addr", "show", "dev", vif)
    assert f"inet {link['b_ip']} " in result.stdout, result.stdout + result.stderr


def test_6_h1_cannot_reach_h2_because_no_service_exists():
    h2 = next(link for link in FABRIC["links"] if link["b"] == "h2:eth1")
    result = docker_exec("h1", "ping", "-c", "2", "-W", "1", addr(h2["b_ip"]))
    assert result.returncode != 0, result.stdout


def test_7_a_set_as_vca_ro_is_refused_for_permission():
    result = gnmic(
        LEAVES[0], "vca-ro", "set",
        "--update-path", "/interface[name=ethernet-1/3]/description", "--update-value", "p2-probe",
    )  # fmt: skip
    assert result.returncode != 0
    assert "PermissionDenied" in result.stderr + result.stdout


def test_8_a_confirmed_set_as_vca_rw_on_system_is_refused_for_permission():
    # Commit confirmed with a 30 s rollback: if RBAC were wrong, the device reverts it on its own.
    result = gnmic(
        LEAVES[0], "vca-rw", "set",
        "--update-path", "/system/information/location", "--update-value", "p2-probe",
        "--commit-request", "--commit-id", f"p2-rbac-{int(time.time())}",
        "--rollback-duration", "30s",
    )  # fmt: skip
    assert result.returncode != 0
    assert "PermissionDenied" in result.stderr + result.stdout


@pytest.mark.parametrize("node", SWITCHES)
def test_9_checkpoint_clab_initial_exists(node):
    (config,) = get(node, "/system/configuration/checkpoint")
    assert "clab-initial" in [c["name"] for c in config["checkpoint"]]
