"""Phase 4 check: confirmed transactions on the lab, against leaf1 and leaf2.

Every write here is a commit-confirmed change to the description of ethernet-1/2 (absent on the
baseline), except check 7's plain Set, which the device must refuse; it deletes that absent leaf, so
it could not change the fabric even if it were accepted.
"""

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import grpc
import pytest

from vca.cli import vca_dev
from vca.device import gnmi, tx
from vca.device.values import entries

REPO = Path(__file__).resolve().parents[2]
PORT = "/interface[name=ethernet-1/2]"
DESC = PORT + "/description"
MEASURED = REPO / "run" / "p4-measurements.json"
BAD_VNI = {
    "device": "leaf2",
    "op": "update",
    "path": "/tunnel-interface[name=vxlan1]/vxlan-interface[index=999]",
    "value": {"type": "bridged", "ingress": {"vni": 16777216}},
}


def connect(name):
    return tx.GnmiDevice(vca_dev.gnmi_client(REPO, name, "vca-rw"))


def reader(name):
    return tx.GnmiDevice(vca_dev.gnmi_client(REPO, name, "vca-ro"))


def describe(**names):
    return [
        {"device": d, "op": "update", "path": PORT, "value": {"description": t}}
        for d, t in names.items()
    ]


def description(name):
    with vca_dev.gnmi_client(REPO, name) as c:
        return [v for _, v in c.get([DESC], type="CONFIG")]


def status(name, change_id):
    with reader(name) as device:
        return device.commit_status(change_id)


def new_tx(run, ops, seconds=30, connect=connect):
    return tx.Transaction(str(uuid.uuid7()), ops, connect, run, seconds)


def poll(check, seconds):
    """Seconds until check() is true; fails after `seconds`."""
    start = time.monotonic()
    while not check():
        assert time.monotonic() - start < seconds, "condition not met in time"
        time.sleep(0.5)
    return time.monotonic() - start


def record(name, value):
    MEASURED.parent.mkdir(exist_ok=True)
    data = json.loads(MEASURED.read_text()) if MEASURED.exists() else {}
    MEASURED.write_text(json.dumps(data | {name: value}, indent=1, sort_keys=True) + "\n")


def remove_descriptions(run, *names):
    ops = [{"device": n, "op": "delete", "path": DESC} for n in names if description(n)]
    if ops:
        t = new_tx(run, ops)
        t.apply()
        t.confirm_all()
    assert all(description(n) == [] for n in names)


@pytest.fixture(autouse=True)
def baseline(tmp_path):
    """Start each check with no pending commit and no description on either leaf."""
    for name in ("leaf1", "leaf2"):
        with reader(name) as device:
            poll(lambda d=device: not _pending(d), 130)
    remove_descriptions(tmp_path, "leaf1", "leaf2")
    yield tmp_path / "run"


def _pending(device):
    commits = entries(device.client.get([tx.COMMITS]), tx.COMMITS)
    return any(e.value.get("status") == "unconfirmed" for e in commits)


def test_1_an_unconfirmed_change_is_gone_within_its_window_plus_10s(baseline):
    t = new_tx(baseline, describe(leaf1="p4-check1"), seconds=30)
    t.apply()
    assert description("leaf1") == ["p4-check1"]
    elapsed = poll(lambda: description("leaf1") == [], 40)
    record("check1_revert_seconds_after_apply", round(elapsed, 1))
    assert elapsed >= 25, "reverted long before its 30 s window"
    assert status("leaf1", t.change_id) == "failed"


def test_2_a_confirmed_change_is_still_there_40s_later(baseline):
    t = new_tx(baseline, describe(leaf1="p4-check2"), seconds=30)
    t.apply()
    t.confirm_all()
    time.sleep(40)
    assert description("leaf1") == ["p4-check2"]
    assert status("leaf1", t.change_id) == "complete"
    remove_descriptions(baseline, "leaf1")


def test_3_a_cancelled_change_is_gone_within_5s(baseline):
    t = new_tx(baseline, describe(leaf1="p4-check3"), seconds=30)
    t.apply()
    t.cancel_all()
    elapsed = poll(lambda: description("leaf1") == [], 5)
    record("check3_gone_seconds_after_cancel", round(elapsed, 1))
    assert status("leaf1", t.change_id) == "failed"


def test_4_an_invalid_update_on_leaf2_cancels_leaf1_and_leaves_nothing(baseline):
    t = new_tx(baseline, describe(leaf1="p4-check4") + [BAD_VNI])
    with pytest.raises(tx.TxError, match=r"leaf2.*range 1\.\.16777215") as caught:
        t.apply()
    assert caught.value.state == "ROLLED_BACK"
    assert description("leaf1") == []
    with vca_dev.gnmi_client(REPO, "leaf2") as c:
        assert c.get([BAD_VNI["path"]], type="CONFIG") == []
    assert status("leaf1", t.change_id) == "failed"
    assert status("leaf2", t.change_id) is None


CRASHER = """
import json, sys, time
from pathlib import Path
from vca.cli import vca_dev
from vca.device import tx
repo, run, change_id = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
ops = json.loads(sys.argv[4])
rec = run / "changes" / change_id / "record.json"
rec.parent.mkdir(parents=True)
rec.write_text(json.dumps({"change_id": change_id, "state": "APPLYING"}))
connect = lambda n: tx.GnmiDevice(vca_dev.gnmi_client(repo, n, "vca-rw"))
tx.Transaction(change_id, ops, connect, run, 30).apply()
rec.write_text(json.dumps({"change_id": change_id, "state": "VERIFYING"}))
print("applied", flush=True)
time.sleep(600)
"""


def test_5_after_kill_9_the_devices_roll_back_and_reconcile_says_so(baseline):
    change_id = str(uuid.uuid7())
    ops = describe(leaf1="p4-check5", leaf2="p4-check5")
    proc = subprocess.Popen(  # noqa: S603 - our own interpreter and script
        [sys.executable, "-c", CRASHER, str(REPO), str(baseline), change_id, json.dumps(ops)],
        stdout=subprocess.PIPE,
        text=True,
        cwd=REPO,
    )
    try:
        assert proc.stdout.readline().strip() == "applied"
        applied = time.monotonic()
        proc.kill()  # SIGKILL: no cleanup runs
        proc.wait(10)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert description("leaf1") == description("leaf2") == ["p4-check5"]
    poll(lambda: description("leaf1") == description("leaf2") == [], 40)
    record("check5_revert_seconds_after_kill", round(time.monotonic() - applied, 1))

    assert tx.reconcile(baseline, connect) == {change_id: "ROLLED_BACK_BY_DEVICE"}
    saved = json.loads((baseline / "changes" / change_id / "record.json").read_text())
    assert saved["state"] == "ROLLED_BACK_BY_DEVICE"
    assert not (baseline / "locks" / "fabric.lock").exists()


def gnmic(*args):
    password = (REPO / ".secrets" / "srl_vca_rw").read_text().strip()
    env = {**os.environ, "GNMIC_USERNAME": "vca-rw", "GNMIC_PASSWORD": password}
    subprocess.run(  # noqa: S603 - fixed argv, password only in env
        ["gnmic", "-a", "clab-vca-leaf1:57400", "--tls-ca", str(vca_dev.lab_ca(REPO)),  # noqa: S607
         "-e", "json_ietf", "--timeout", "10s", "set", *args],
        env=env, capture_output=True, text=True, timeout=60, check=True,
    )  # fmt: skip


def test_6_gnmic_commit_confirmed_behaves_like_the_python_client(baseline):
    kept, dropped = str(uuid.uuid7()), str(uuid.uuid7())
    start = ["--commit-request", "--rollback-duration", "30s"]
    gnmic("--update-path", DESC, "--update-value", '"p4-check6"', "--commit-id", kept, *start)
    assert status("leaf1", kept) == "unconfirmed"
    gnmic("--commit-id", kept, "--commit-confirm")
    assert (status("leaf1", kept), description("leaf1")) == ("complete", ["p4-check6"])

    gnmic("--delete", DESC, "--commit-id", dropped, *start)
    assert description("leaf1") == []
    gnmic("--commit-id", dropped, "--commit-cancel")
    poll(lambda: description("leaf1") == ["p4-check6"], 5)
    assert status("leaf1", dropped) == "failed"
    remove_descriptions(baseline, "leaf1")


def test_7_writes_while_a_commit_is_pending_are_refused_and_it_stays(baseline):
    t = new_tx(baseline, describe(leaf1="p4-check7"), seconds=120)
    t.apply()
    codes = {}
    with vca_dev.gnmi_client(REPO, "leaf1", "vca-rw") as c:
        assert status("leaf1", t.change_id) == "unconfirmed"
        other = [("update", PORT, {"description": "p4-other"})]
        for kind, ops, commit in (
            ("second_commit", other, gnmi.commit_start(str(uuid.uuid7()), 30)),
            ("plain_set", [("delete", DESC, None)], None),
        ):
            with pytest.raises(gnmi.AbortedError) as caught:
                c.set(ops, commit)
            codes[kind] = f"{caught.value.code.name}: {str(caught.value).split(': ', 2)[-1]}"
            assert caught.value.code in (
                grpc.StatusCode.ABORTED,
                grpc.StatusCode.FAILED_PRECONDITION,
            )
    record("check7_codes", codes)
    assert description("leaf1") == ["p4-check7"]
    assert status("leaf1", t.change_id) == "unconfirmed"
    t.cancel_all()


def test_jsonrpc_fallback_cancels_and_confirms(baseline):
    def fallback(name):
        return tx.JsonRpcDevice(vca_dev.jsonrpc_client(REPO, name))

    t = new_tx(baseline, describe(leaf1="p4-rpc-cancel"), connect=fallback)
    t.apply()
    assert t.status() == {"leaf1": True}
    t.cancel_all()
    poll(lambda: description("leaf1") == [], 5)

    t = new_tx(baseline, describe(leaf1="p4-rpc-confirm"), connect=fallback)
    t.apply()
    t.confirm_all()
    time.sleep(2)
    assert t.status() == {"leaf1": False}
    assert description("leaf1") == ["p4-rpc-confirm"]
    remove_descriptions(baseline, "leaf1")
