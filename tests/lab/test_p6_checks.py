"""Phase 6 check: the pre- and post-checks on the lab.

Every write is commit confirmed as vca-rw (tx.py). Each check takes its own baseline (P5) right
before its change, because the cancelled commits of an earlier check are history C7 would see.
The module starts from an empty sot/services/ and ends with vca-lab reset. Tests run in file
order: checks 3 and 4 cancel what they apply, check 2 leaves web confirmed for S09 in check 5.
"""

import json
import subprocess
import uuid
from pathlib import Path

import pytest

from vca import sot
from vca.checks import policy, postcheck, snapshot
from vca.checks.probe import Prober
from vca.cli import vca, vca_dev, vca_lab
from vca.device import tx
from vca.render import services

REPO = Path(__file__).resolve().parents[2]
WEB = REPO / "tests" / "fixtures" / "intents" / "web-create.yaml"
H2 = "10.100.0.12"


def connect(node):
    return tx.GnmiDevice(vca_dev.gnmi_client(REPO, node, "vca-rw"))


def baseline() -> dict:
    """P5 on the full fabric, through the same code `vca verify pre` runs."""
    results = {r.id: r for r in vca.pre(REPO, WEB, "full")}
    assert results["P4"].status == "pass", results["P4"].summary
    return snapshot.load(results["P5"].evidence["path"], sot.load(REPO).fabric)


def post_in_window(fault=None, during=None) -> dict:
    """Apply web without confirming, run C1 to C7, then cancel: the fabric ends as it began."""
    base = baseline()
    current = sot.load(REPO)
    wanted = vca_dev.load_intent(WEB)
    changeset = services.render(wanted, current, fault)
    change = str(uuid.uuid7())
    web = tx.Transaction(change, changeset.as_dicts(), connect, REPO / "run")
    web.apply()
    try:
        if during:
            during()
        results = postcheck.run_post(
            wanted, changeset, current, vca.lab_reader(REPO), Prober(current.fabric), base,
            change, list(base["devices"]),
        )  # fmt: skip
    finally:
        web.cancel_all()
    return {r.id: r for r in results}


@pytest.fixture(scope="module", autouse=True)
def clean_fabric():
    assert sot.load(REPO).services == {}, "sot/services/ must be empty before this check"
    yield
    vca_lab.reset(REPO)


def test_1_on_the_clean_baseline_p4_passes_and_a_snapshot_is_written():
    results = {r.id: r for r in vca.pre(REPO, WEB, "full")}
    assert {k: r.status for k, r in results.items()} == dict.fromkeys(
        ("P1", "P3", "P4", "P5"), "pass"
    )
    path = Path(results["P5"].evidence["path"])
    assert path.parent == REPO / "run" / "snapshots"
    saved = snapshot.load(path, sot.load(REPO).fabric)
    assert sorted(saved["devices"]) == ["leaf1", "leaf2", "leaf3", "spine1", "spine2"]
    assert saved["sot"] == {"services": {}, "placement": {}, "drained": []}


def test_3_rt_mismatch_fails_c3_with_no_imet_on_leaf1_and_fails_c4():
    results = post_in_window(fault="rt_mismatch")
    c3, c4 = results["C3"], results["C4"]
    assert c3.status == "fail" and c3.evidence["imet"]["leaf1"] == 0, c3.evidence
    assert "leaf1 has 0 IMET destinations for VNI 10100" in c3.summary
    assert c4.status == "fail", c4.evidence
    assert results["C1"].status == "pass"  # the faulted ChangeSet is exactly what runs


def test_4_a_manual_change_on_leaf3_in_the_window_fails_c7_and_names_leaf3(tmp_path):
    manual = tx.Transaction(
        str(uuid.uuid7()),
        [{"device": "leaf3", "op": "update", "path": "/interface[name=ethernet-1/1]",
          "value": {"description": "manual change"}}],
        connect,
        tmp_path / "run",  # someone else's change: not under this change's fabric lock
    )  # fmt: skip
    try:
        results = post_in_window(during=manual.apply)
    finally:
        manual.cancel_all()
    c7 = results["C7"]
    assert c7.status == "fail", c7.evidence
    assert c7.evidence["problems"] and all(p.startswith("leaf3") for p in c7.evidence["problems"])
    assert {k: results[k].status for k in ("C1", "C2", "C3", "C4", "C5")} == dict.fromkeys(
        ("C1", "C2", "C3", "C4", "C5"), "pass"
    )


def _vca(*args) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603
        ["uv", "run", "vca", *map(str, args)],  # noqa: S607
        cwd=REPO, capture_output=True, text=True, timeout=600,
    )  # fmt: skip


def test_2_after_apply_raw_web_vca_verify_post_passes_c1_to_c5_and_c7():
    pre = _vca("verify", "pre", WEB, "--json")
    assert pre.returncode == 0, pre.stdout + pre.stderr
    path = json.loads(pre.stdout)[3]["evidence"]["path"]
    assert vca_dev.apply_raw(REPO, vca_dev.load_intent(WEB), [("h1", H2)]) == "CONFIRMED"
    post = _vca("verify", "post", WEB, "--baseline", path)
    assert post.returncode == 0, post.stdout + post.stderr
    assert [line[:8] for line in post.stdout.splitlines()] == [
        "C1  PASS", "C2  PASS", "C3  PASS", "C4  PASS", "C5  PASS", "C6  SKIP", "C7  PASS",
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("member", "vlan", "reason"),
    [
        (("leaf1", "ethernet-1/1"), 100, "vlan_in_use"),  # S09, with web from check 2
        (("spine1", "ethernet-1/1"), 300, "not_a_leaf"),  # S10
        (("leaf1", "ethernet-1/49"), 300, "uplink_port"),  # S11
    ],
    ids=["S09", "S10", "S11"],
)
def test_5_appendix_a_p1_cases_fail_with_their_reason_code(member, vlan, reason):
    raw = {"type": "l2_segment", "action": "create", "name": "web2" if vlan == 100 else "test",
           "vlan": vlan, "members": [{"device": member[0], "port": member[1]}]}  # fmt: skip
    p1 = policy.check_p1(raw, sot.load(REPO), vca.lab_reader(REPO),
                         REPO / "run" / "locks" / "fabric.lock")  # fmt: skip
    assert p1.status == "fail" and p1.evidence["reasons"][0] == reason, p1.evidence
