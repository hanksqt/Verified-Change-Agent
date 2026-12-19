"""The simulator answers like SR Linux 26.7.2 did on leaf1 (specs/phase-4/plan.md, items 1 to 5)."""

import time

import pytest

from vca.device import gnmi
from vca.device.values import entries

DESC = "/interface[name=ethernet-1/2]/description"
UPDATE = [("update", "/interface[name=ethernet-1/2]", {"description": "probe"})]
BAD_VNI = [
    (
        "update",
        "/tunnel-interface[name=vxlan1]/vxlan-interface[index=999]",
        {"type": "bridged", "ingress": {"vni": 16777216}},
    )
]
COMMITS = "/system/configuration/commit[id=*]"


def description(client):
    return [value for _, value in client.get([DESC], type="CONFIG")]


def statuses(client):
    return {
        e.value.get("persist-id"): e.value["status"]
        for e in entries(client.get([COMMITS]), COMMITS)
    }


def wait_until(check, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.05)


def test_an_unconfirmed_commit_reverts_when_its_window_ends(sim):
    with sim.client("leaf1") as c:
        c.set(UPDATE, gnmi.commit_start("c1", 1))
        assert description(c) == ["probe"]
        assert statuses(c) == {"c1": "unconfirmed"}
        wait_until(lambda: description(c) == [])
        assert statuses(c) == {"c1": "failed"}


def test_confirm_keeps_the_change_and_cancel_reverts_it(sim):
    with sim.client("leaf1") as c:
        c.set(UPDATE, gnmi.commit_start("keep", 1))
        c.confirm("keep")
        time.sleep(1.2)
        assert description(c) == ["probe"]

        c.set([("delete", DESC, None)], gnmi.commit_start("drop", 30))
        assert description(c) == []
        c.cancel("drop")
        assert description(c) == ["probe"]
        assert statuses(c) == {"keep": "complete", "drop": "failed"}


def test_set_rollback_duration_restarts_the_timer_from_now(sim):
    with sim.client("leaf1") as c:
        c.set(UPDATE, gnmi.commit_start("ext", 1))
        c.set_rollback_duration("ext", 3)
        time.sleep(1.5)
        assert description(c) == ["probe"]
        wait_until(lambda: description(c) == [])


def test_while_a_commit_is_pending_other_writes_are_aborted_and_it_stays(sim):
    with sim.client("leaf1") as c:
        c.set(UPDATE, gnmi.commit_start("first", 30))
        other = [("update", "/interface[name=ethernet-1/2]", {"description": "other"})]
        for commit in (gnmi.commit_start("second", 30), None):
            with pytest.raises(gnmi.AbortedError, match="commit confirmed in progress"):
                c.set(other, commit)
        with pytest.raises(gnmi.AbortedError, match="cannot reject commit using persist-id 'x'"):
            c.cancel("x")
        with pytest.raises(gnmi.AbortedError, match="cannot accept commit using persist-id 'x'"):
            c.confirm("x")
        assert description(c) == ["probe"]
        assert statuses(c) == {"first": "unconfirmed"}
        c.cancel("first")


@pytest.mark.parametrize(("call", "word"), [("confirm", "confirm"), ("cancel", "reject")])
def test_confirm_or_cancel_with_nothing_pending_is_aborted(sim, call, word):
    with sim.client("leaf1") as c:
        with pytest.raises(gnmi.AbortedError, match=f"{word} command ignored"):
            getattr(c, call)("none")


def test_a_schema_error_is_invalid_argument_and_leaves_nothing_pending(sim):
    with sim.client("leaf2") as c:
        with pytest.raises(gnmi.InvalidError, match=r"range 1\.\.16777215"):
            c.set(BAD_VNI, gnmi.commit_start("bad", 30))
        assert c.get(["/tunnel-interface[name=vxlan1]"], type="CONFIG") == []
        c.set(UPDATE, gnmi.commit_start("good", 30))
        c.cancel("good")


def test_one_set_request_is_one_transaction(sim):
    with sim.client("leaf1") as c:
        c.set(UPDATE + [("update", "/interface[name=ethernet-1/3]", {"description": "three"})])
        with pytest.raises(gnmi.InvalidError):
            c.set([("delete", DESC, None)] + BAD_VNI)
        assert description(c) == ["probe"]
        c.set([("replace", "/interface[name=ethernet-1/3]", {"admin-state": "enable"})])
        got = c.get(["/interface[name=*]"], type="CONFIG")
        assert {e.keys["name"]: e.value for e in entries(got, "/interface[name=*]")} == {
            "ethernet-1/2": {"name": "ethernet-1/2", "description": "probe"},
            "ethernet-1/3": {"name": "ethernet-1/3", "admin-state": "enable"},
        }


def test_a_wrong_password_is_unauthenticated_and_devices_are_separate(sim):
    with sim.client("leaf1", password="wrong") as c:
        with pytest.raises(gnmi.AuthError):
            c.get([DESC])
    with sim.client("leaf1") as c1, sim.client("leaf2") as c2:
        c1.set(UPDATE)
        assert description(c2) == []


def test_deleting_a_vni_leaf_is_not_a_range_error(sim):
    vxlan = "/tunnel-interface[name=vxlan1]/vxlan-interface[index=100]"
    with sim.client("leaf1") as c:
        c.set([("update", vxlan, {"type": "bridged", "ingress": {"vni": 100}})])
        c.set([("delete", vxlan + "/ingress/vni", None)])
        assert c.get([vxlan + "/ingress/vni"], type="CONFIG") == []
