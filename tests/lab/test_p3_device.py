"""Phase 3 check: the device layer against the running lab."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from vca import sot
from vca.cli import vca_dev
from vca.device import gnmi
from vca.device.jsonrpc import JsonRpcError
from vca.device.values import entries
from vca.paths import by_name

REPO = Path(__file__).resolve().parents[2]
PROFILE = os.environ.get("VCA_PROFILE", "full")
LEAF = "leaf1"


@pytest.fixture(scope="module")
def rows():
    return vca_dev.verify_paths(REPO, PROFILE)


def test_1_every_baseline_pattern_has_results_and_nothing_errors(rows):
    assert vca_dev.failures(rows) == []
    for name in ("bgp_neighbors", "default_routes", "interfaces"):
        assert all(r.count for r in rows if r.name == name)


def test_2_capabilities_with_a_wrong_ca_fails_with_a_tls_error():
    password = (REPO / ".secrets" / "srl_vca_ro").read_text().strip()
    target = f"clab-{sot.load(REPO).fabric['lab']}-{LEAF}:57400"
    # The system bundle is a real CA file that does not hold the lab CA.
    with gnmi.GnmiClient(
        target, Path("/etc/ssl/certs/ca-certificates.crt"), "vca-ro", password
    ) as c:
        with pytest.raises(gnmi.UnavailableError, match="(?i)handshake"):
            c.capabilities()


def _running_vxlan1():
    with vca_dev.jsonrpc_client(REPO, LEAF) as client:
        return client.get(["/tunnel-interface[name=vxlan1]"], datastore="running")


def test_3_validate_of_an_out_of_range_vni_fails_and_leaves_the_device_unchanged():
    before = _running_vxlan1()
    with vca_dev.gnmi_client(REPO, LEAF) as client:
        last_change = client.get(["/system/configuration/last-change"])
    method, params = vca_dev.JSONRPC_RECORDINGS["validate-bad-vni"]
    with vca_dev.jsonrpc_client(REPO, LEAF) as client:
        with pytest.raises(JsonRpcError, match=r"range 1\.\.16777215"):
            client.validate([(c["action"], c["path"], c["value"]) for c in params["commands"]])
    assert _running_vxlan1() == before
    with vca_dev.gnmi_client(REPO, LEAF) as client:
        assert client.get(["/system/configuration/last-change"]) == last_change


def test_4_diff_of_a_description_change_returns_exactly_that_change():
    with vca_dev.jsonrpc_client(REPO, LEAF) as client:
        text = client.diff(
            [("update", "/interface[name=ethernet-1/2]", {"description": "p3-probe"})]
        )
    changed = [line.strip() for line in text.splitlines() if line.startswith(("+", "-"))]
    assert changed == ["+         description p3-probe".strip()]


def test_5_subscribe_once_returns_one_notification_per_bgp_neighbor():
    pattern = by_name("bgp_neighbors").pattern
    with vca_dev.gnmi_client(REPO, LEAF) as client:
        neighbors = {e.keys["peer-address"] for e in entries(client.get([pattern]), pattern)}
        once = client.subscribe_once([pattern + "/session-state"])
    peers = [e.keys["peer-address"] for e in entries(once, pattern + "/session-state")]
    assert len(once) == len(neighbors)
    assert sorted(peers) == sorted(neighbors)


def _gnmic_count(node, pattern):
    password = (REPO / ".secrets" / "srl_vca_ro").read_text().strip()
    env = {**os.environ, "GNMIC_USERNAME": "vca-ro", "GNMIC_PASSWORD": password}
    lab = sot.load(REPO).fabric["lab"]
    result = subprocess.run(  # noqa: S603 - fixed argv, password only in env
        [  # noqa: S607
            "gnmic", "-a", f"clab-{lab}-{node}:57400", "--tls-ca", str(vca_dev.lab_ca(REPO)),
            "-e", "json_ietf", "--timeout", "10s", "get", "--path", pattern,
        ],
        capture_output=True, text=True, env=env, timeout=60, check=True,
    )  # fmt: skip
    updates = [
        ("/" + u["Path"], next(iter(u["values"].values())))
        for n in json.loads(result.stdout)
        for u in n.get("updates") or []
    ]
    return len(entries(updates, pattern))


def test_6_entry_counts_match_gnmic_for_the_same_paths(rows):
    for r in rows:
        assert _gnmic_count(r.node, r.pattern) == r.count, f"{r.node} {r.name}"
