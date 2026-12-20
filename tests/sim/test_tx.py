"""Multi-device confirmed transactions against the gNMI simulator."""

import json
import time
import uuid

import pytest

from vca.device import tx
from vca.device.lock import FabricLock, LockedError

DESC = "/interface[name=ethernet-1/2]/description"
BAD_VNI = {
    "device": "leaf2",
    "op": "update",
    "path": "/tunnel-interface[name=vxlan1]/vxlan-interface[index=999]",
    "value": {"type": "bridged", "ingress": {"vni": 16777216}},
}


def describe(**names):
    return [
        {
            "device": d,
            "op": "update",
            "path": "/interface[name=ethernet-1/2]",
            "value": {"description": t},
        }
        for d, t in names.items()
    ]


def description(sim, name):
    with sim.client(name) as c:
        return [v for _, v in c.get([DESC], type="CONFIG")]


def connector(sim):
    return lambda name: tx.GnmiDevice(sim.client(name))


def new_tx(sim, tmp_path, ops, seconds=30, change_id=None):
    return tx.Transaction(change_id or str(uuid.uuid7()), ops, connector(sim), tmp_path, seconds)


def log_steps(tmp_path, change_id):
    lines = (tmp_path / "changes" / change_id / "tx.log").read_text().splitlines()
    return [(e["step"], e.get("device"), e["ok"]) for e in map(json.loads, lines)]


def lock_file(tmp_path):
    return tmp_path / "locks" / "fabric.lock"


def test_apply_then_confirm_keeps_the_change_on_both_devices(sim, tmp_path):
    t = new_tx(sim, tmp_path, describe(leaf2="two", leaf1="one"))
    t.apply()
    assert t.status() == {"leaf1": True, "leaf2": True}
    assert lock_file(tmp_path).exists()

    t.confirm_all()
    assert (description(sim, "leaf1"), description(sim, "leaf2")) == (["one"], ["two"])
    assert t.status() == {"leaf1": False, "leaf2": False}
    assert not lock_file(tmp_path).exists()
    steps = [s for s in log_steps(tmp_path, t.change_id) if s[0] in ("set", "confirm")]
    assert steps == [
        ("set", "leaf1", True),
        ("set", "leaf2", True),
        ("confirm", "leaf1", True),
        ("confirm", "leaf2", True),
    ]
    saved = json.loads((tmp_path / "changes" / t.change_id / "devices.json").read_text())
    assert saved["leaf1"]["before"] == {"/interface[name=ethernet-1/2]": []}
    assert saved["leaf1"]["after"] == {
        "/interface[name=ethernet-1/2]": [
            ["/interface[name=ethernet-1/2]", {"name": "ethernet-1/2", "description": "one"}]
        ]
    }


def test_an_invalid_update_on_leaf2_cancels_leaf1_and_leaves_nothing(sim, tmp_path):
    t = new_tx(sim, tmp_path, describe(leaf1="one") + [BAD_VNI])
    with pytest.raises(tx.TxError, match=r"leaf2.*range 1\.\.16777215") as caught:
        t.apply()
    assert caught.value.state == "ROLLED_BACK"
    assert description(sim, "leaf1") == []
    with sim.client("leaf2") as c:
        assert c.get(["/tunnel-interface[name=vxlan1]"], type="CONFIG") == []
    assert not lock_file(tmp_path).exists()
    assert ("cancel", "leaf1", True) in log_steps(tmp_path, t.change_id)


def test_cancel_all_reverts_every_device_and_frees_the_lock(sim, tmp_path):
    t = new_tx(sim, tmp_path, describe(leaf1="one", leaf2="two"))
    t.apply()
    t.cancel_all()
    assert (description(sim, "leaf1"), description(sim, "leaf2")) == ([], [])
    assert not lock_file(tmp_path).exists()


def test_extend_moves_the_window_once_and_at_most_300_seconds(sim, tmp_path):
    t = new_tx(sim, tmp_path, describe(leaf1="one"), seconds=1)
    t.apply()
    with pytest.raises(ValueError, match="300"):
        t.extend_all(301)
    t.extend_all(30)
    time.sleep(1.5)
    assert description(sim, "leaf1") == ["one"]
    with pytest.raises(tx.TxError, match="once"):
        t.extend_all(30)
    t.cancel_all()


def test_the_lock_refuses_a_second_transaction_until_the_first_ends(sim, tmp_path):
    first = new_tx(sim, tmp_path, describe(leaf1="one"))
    first.apply()
    second = new_tx(sim, tmp_path, describe(leaf2="two"))
    with pytest.raises(LockedError, match=first.change_id):
        second.apply()
    assert description(sim, "leaf2") == []
    first.cancel_all()
    second.apply()
    second.cancel_all()


@pytest.mark.parametrize("change_id", ["abc", str(uuid.uuid4()), "../" + str(uuid.uuid7())])
def test_a_change_id_must_be_a_uuid7(sim, tmp_path, change_id):
    with pytest.raises(ValueError, match="UUIDv7"):
        new_tx(sim, tmp_path, describe(leaf1="one"), change_id=change_id)


def test_an_op_must_name_a_device_and_a_known_action(sim, tmp_path):
    with pytest.raises(ValueError, match="op"):
        new_tx(sim, tmp_path, [dict(describe(leaf1="x")[0], op="merge")])
    with pytest.raises(ValueError, match="device"):
        new_tx(sim, tmp_path, [dict(describe(leaf1="x")[0], device="")])
    with pytest.raises(ValueError, match="no ops"):
        new_tx(sim, tmp_path, [])


def test_a_failed_confirm_after_another_device_confirmed_needs_attention(sim, tmp_path):
    t = new_tx(sim, tmp_path, describe(leaf1="one", leaf2="two"))
    t.apply()
    with sim.client("leaf2") as c:
        c.cancel(t.change_id)  # someone else reverts leaf2 behind our back
    with pytest.raises(tx.TxError, match="leaf2") as caught:
        t.confirm_all()
    assert caught.value.state == "NEEDS_ATTENTION"
    assert (description(sim, "leaf1"), description(sim, "leaf2")) == (["one"], [])
    confirms = [s for s in log_steps(tmp_path, t.change_id) if s[:2] == ("confirm", "leaf2")]
    assert confirms == [("confirm", "leaf2", False)]
    assert not lock_file(tmp_path).exists()


def test_a_failed_first_confirm_cancels_the_rest_and_rolls_back(sim, tmp_path):
    t = new_tx(sim, tmp_path, describe(leaf1="one", leaf2="two"))
    t.apply()
    with sim.client("leaf1") as c:
        c.cancel(t.change_id)
    with pytest.raises(tx.TxError, match="leaf1") as caught:
        t.confirm_all()
    assert caught.value.state == "ROLLED_BACK"
    assert (description(sim, "leaf1"), description(sim, "leaf2")) == ([], [])


def test_the_lock_names_its_holder_and_only_the_holder_releases_it(tmp_path):
    lock = FabricLock(lock_file(tmp_path))
    lock.acquire("change-a")
    with pytest.raises(LockedError, match="change-a"):
        FabricLock(lock_file(tmp_path)).acquire("change-b")
    FabricLock(lock_file(tmp_path)).release()  # not the holder: no effect
    assert lock_file(tmp_path).exists()
    lock.release()
    assert not lock_file(tmp_path).exists()


def test_a_dead_holder_is_stale_and_a_live_one_is_not(tmp_path):
    path = lock_file(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"pid": 2**22 + 1, "change_id": "gone"}))
    assert FabricLock(path).clear_stale() is True
    assert not path.exists()
    live = FabricLock(path)
    live.acquire("here")
    assert FabricLock(path).clear_stale() is False
    assert path.exists()
    live.release()


DEAD_PID = 2**22 + 1  # above the kernel's pid_max, so never a live process


def wait_until(check, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.05)


def write_record(tmp_path, change_id, state):
    path = tmp_path / "changes" / change_id / "record.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"change_id": change_id, "state": state}))
    return path


def crash(tmp_path, t, state):
    """What a kill -9 leaves behind: the record in flight and a lock held by a dead process."""
    lock_file(tmp_path).write_text(json.dumps({"pid": DEAD_PID, "change_id": t.change_id}))
    return write_record(tmp_path, t.change_id, state)


def test_after_a_crash_the_device_timer_rolls_back_and_reconcile_says_so(sim, tmp_path):
    t = new_tx(sim, tmp_path, describe(leaf1="one", leaf2="two"), seconds=1)
    t.apply()
    record = crash(tmp_path, t, "VERIFYING")
    wait_until(lambda: description(sim, "leaf1") == description(sim, "leaf2") == [])

    assert tx.reconcile(tmp_path, connector(sim)) == {t.change_id: "ROLLED_BACK_BY_DEVICE"}
    saved = json.loads(record.read_text())
    assert saved["state"] == "ROLLED_BACK_BY_DEVICE"
    assert saved["reconciled"]["devices"] == {"leaf1": "reverted", "leaf2": "reverted"}
    assert not lock_file(tmp_path).exists()


def test_final_records_are_left_alone(sim, tmp_path):
    done = write_record(tmp_path, str(uuid.uuid7()), "CONFIRMED")
    before = done.read_text()
    assert tx.reconcile(tmp_path, connector(sim)) == {}
    assert done.read_text() == before


def test_a_crash_after_confirm_is_confirmed(sim, tmp_path):
    t = new_tx(sim, tmp_path, describe(leaf1="one"))
    t.apply()
    t.confirm_all()
    write_record(tmp_path, t.change_id, "CONFIRMING")
    assert tx.reconcile(tmp_path, connector(sim)) == {t.change_id: "CONFIRMED"}


def test_a_restart_inside_the_window_cancels_the_pending_commit(sim, tmp_path):
    t = new_tx(sim, tmp_path, describe(leaf1="one", leaf2="two"))
    t.apply()
    record = crash(tmp_path, t, "APPLYING")
    assert tx.reconcile(tmp_path, connector(sim)) == {t.change_id: "ROLLED_BACK"}
    assert (description(sim, "leaf1"), description(sim, "leaf2")) == ([], [])
    assert "cancelled" in json.loads(record.read_text())["reconciled"]["reason"]


def test_config_changed_by_someone_else_needs_attention(sim, tmp_path):
    t = new_tx(sim, tmp_path, describe(leaf1="one"))
    t.apply()
    t.confirm_all()
    with sim.client("leaf1") as c:
        c.set([("update", "/interface[name=ethernet-1/2]", {"description": "other"})])
    write_record(tmp_path, t.change_id, "CONFIRMING")
    assert tx.reconcile(tmp_path, connector(sim)) == {t.change_id: "NEEDS_ATTENTION"}


@pytest.mark.parametrize(
    ("confirm", "expected"), [(False, "ROLLED_BACK_BY_DEVICE"), (True, "CONFIRMED")]
)
def test_when_the_change_matches_running_the_commit_status_decides(
    sim, tmp_path, confirm, expected
):
    with sim.client("leaf1") as c:
        c.set([("update", "/interface[name=ethernet-1/2]", {"description": "same"})])
    t = new_tx(sim, tmp_path, describe(leaf1="same"), seconds=1)
    t.apply()
    if confirm:
        t.confirm_all()
    crash(tmp_path, t, "VERIFYING")
    wait_until(lambda: t.status() == {"leaf1": False})
    assert tx.reconcile(tmp_path, connector(sim)) == {t.change_id: expected}


def test_nothing_written_before_the_crash_is_rolled_back(sim, tmp_path):
    change_id = str(uuid.uuid7())
    write_record(tmp_path, change_id, "APPLYING")
    assert tx.reconcile(tmp_path, connector(sim)) == {change_id: "ROLLED_BACK"}


def test_nothing_is_reconciled_while_a_live_process_holds_the_lock(sim, tmp_path):
    older = write_record(tmp_path, str(uuid.uuid7()), "VERIFYING")
    before = older.read_text()
    t = new_tx(sim, tmp_path, describe(leaf1="one"))
    t.apply()
    write_record(tmp_path, t.change_id, "VERIFYING")

    assert tx.reconcile(tmp_path, connector(sim)) == {}
    assert older.read_text() == before
    assert lock_file(tmp_path).exists()
    assert t.status() == {"leaf1": True}
    t.cancel_all()


def test_an_unreachable_device_needs_attention(sim, tmp_path):
    t = new_tx(sim, tmp_path, describe(leaf1="one"))
    t.apply()
    t.confirm_all()
    write_record(tmp_path, t.change_id, "CONFIRMING")
    sim.fabric.servers["leaf1"].stop(None)
    assert tx.reconcile(tmp_path, connector(sim)) == {t.change_id: "NEEDS_ATTENTION"}


def test_a_record_under_a_name_that_is_not_a_change_id_is_flagged_without_device_calls(tmp_path):
    write_record(tmp_path, "not-an-id", "VERIFYING")

    def connect(name):
        raise AssertionError("no device may be asked about a stray name")

    assert tx.reconcile(tmp_path, connect) == {"not-an-id": "NEEDS_ATTENTION"}
