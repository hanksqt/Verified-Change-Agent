import asyncio
import json
import re
import shutil
import uuid
from pathlib import Path

import pytest
import yaml
from mcp import Client

from vca.device.gnmi import UnavailableError
from vca.device.jsonrpc import JsonRpcError
from vca.mcp_servers import auth, fabric_rw

REPO = Path(__file__).resolve().parents[2]
INTENTS = REPO / "tests" / "fixtures" / "intents"
KEY = "5" * 64
LEAVES = ("leaf1", "leaf2", "leaf3")


class Devices:
    """Every switch the fake fabric has; `log` keeps (device, step) for each call."""

    def __init__(self, fail_start=()):
        self.log, self.fail_start = [], set(fail_start)

    def connect(self, name):
        devices = self

        class Device:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return None

            def read(self, paths):
                return {p: [] for p in paths}

            def start(self, ops, change_id, seconds):
                devices.log.append((name, "start", seconds))
                if name in devices.fail_start:
                    raise UnavailableError(f"clab-vca-{name}:57400: connection refused")

            def confirm(self, change_id):
                devices.log.append((name, "confirm"))

            def cancel(self, change_id):
                devices.log.append((name, "cancel"))

            def extend(self, change_id, seconds):
                devices.log.append((name, "extend", seconds))

            def commit_status(self, change_id):
                return None

        return Device()

    def steps(self, step):
        return sorted(entry[0] for entry in self.log if entry[1] == step)


class JsonRpc:
    def __init__(self, name):
        self.name = name

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def validate(self, ops):
        return None

    def diff(self, ops):
        return f"+ {len(ops)} ops on {self.name}"


@pytest.fixture
def lab(tmp_path, monkeypatch, recorded):
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    (tmp_path / ".secrets").mkdir()
    (tmp_path / ".secrets" / "approval_key").write_text(KEY + "\n")
    monkeypatch.chdir(tmp_path)
    empty = {(leaf, n): [] for leaf in LEAVES for n in ("vxlan_interfaces", "mac_vrfs")}
    monkeypatch.setattr(fabric_rw, "_reader", lambda: recorded("services", answers=empty))
    monkeypatch.setattr(fabric_rw, "_jsonrpc", JsonRpc)
    devices = Devices()
    monkeypatch.setattr(fabric_rw, "_connect", devices.connect)
    monkeypatch.setattr(fabric_rw, "TRANSACTIONS", {})
    return devices


def call(name, **args):
    async def run():
        async with Client(fabric_rw.server, read_timeout_seconds=60) as client:
            return await client.call_tool(name, args)

    return asyncio.run(run())


def ok(name, **args):
    result = call(name, **args)
    assert not result.is_error, result.content[0].text
    return result.structured_content


def refused(name, **args) -> str:
    result = call(name, **args)
    assert result.is_error
    text = result.content[0].text
    assert KEY not in text
    return text


def intent(name):
    return yaml.safe_load((INTENTS / f"{name}.yaml").read_text())


def planned(name="web-create"):
    plan = ok("plan_change", intent=intent(name))
    return plan, auth.sign(KEY, plan["change_id"], plan["plan_hash"])


def test_plan_change_runs_p1_and_p2_stores_the_plan_and_writes_nothing(lab, tmp_path):
    plan, _ = planned()
    assert re.fullmatch(r"[0-9a-f]{64}", plan["plan_hash"])
    assert plan["p1"]["status"] == "pass" and plan["p2"]["status"] == "pass"
    assert sorted(plan["diffs"]) == ["leaf1", "leaf2"] and plan["devices"] == ["leaf1", "leaf2"]
    stored = json.loads((tmp_path / "run/changes" / plan["change_id"] / "plan.json").read_text())
    assert stored["plan_hash"] == plan["plan_hash"]
    assert lab.log == []


def test_a_plan_that_fails_p1_cannot_be_applied_even_with_its_token(lab):
    spine = {"type": "l2_segment", "action": "create", "name": "test", "vlan": 300,
             "members": [{"device": "spine1", "port": "ethernet-1/1"}]}  # fmt: skip
    plan = ok("plan_change", intent=spine)
    assert plan["p1"]["status"] == "fail" and plan["p1"]["reasons"] == ["not_a_leaf"]
    token = auth.sign(KEY, plan["change_id"], plan["plan_hash"])
    reason = refused("apply_change", change_id=plan["change_id"], approval_token=token)
    assert "did not pass P1 and P2" in reason and lab.log == []


def test_plan_change_takes_the_change_id_the_caller_minted(lab, tmp_path):
    change_id = str(uuid.uuid7())
    plan = ok("plan_change", intent=intent("web-create"), change_id=change_id)
    assert plan["change_id"] == change_id
    assert (tmp_path / "run/changes" / change_id / "plan.json").exists()


@pytest.mark.parametrize("change_id", ["not-a-uuid", str(uuid.uuid4())])
def test_plan_change_refuses_a_change_id_that_is_not_a_uuid7(lab, change_id):
    assert "UUIDv7" in refused("plan_change", intent=intent("web-create"), change_id=change_id)


def test_plan_change_never_replaces_a_stored_plan(lab, tmp_path):
    plan, _ = planned()
    path = tmp_path / "run/changes" / plan["change_id"] / "plan.json"
    before = path.read_text()
    reason = refused("plan_change", intent=intent("app-create"), change_id=plan["change_id"])
    assert f"change {plan['change_id']} already has a plan" in reason
    assert path.read_text() == before


@pytest.mark.parametrize("token", ["", "0" * 64, "not hex"])
def test_a_wrong_or_missing_approval_token_is_refused_before_any_device(lab, tmp_path, token):
    plan, _ = planned()
    reason = refused("apply_change", change_id=plan["change_id"], approval_token=token)
    assert "approval token does not match this plan" in reason
    assert lab.log == []
    assert not (tmp_path / "run/changes" / plan["change_id"] / "apply.json").exists()


def test_the_change_agents_record_is_left_alone(lab, tmp_path):
    plan, token = planned()
    folder = tmp_path / "run/changes" / plan["change_id"]
    (folder / "record.json").write_text('{"state": "APPROVED"}')
    assert (
        ok("apply_change", change_id=plan["change_id"], approval_token=token)["state"]
        == "VERIFYING"
    )
    assert (folder / "record.json").read_text() == '{"state": "APPROVED"}'
    assert json.loads((folder / "apply.json").read_text())["state"] == "VERIFYING"


def test_a_token_for_another_plan_is_refused(lab):
    first, token = planned()
    second, _ = planned("app-create")
    assert "does not match" in refused("apply_change", change_id=second["change_id"],
                                       approval_token=token)  # fmt: skip
    assert lab.log == []


def test_apply_starts_every_device_once_and_the_token_works_once(lab):
    plan, token = planned()
    record = ok("apply_change", change_id=plan["change_id"], approval_token=token)
    assert record["state"] == "VERIFYING" and record["devices"] == ["leaf1", "leaf2"]
    assert lab.log == [("leaf1", "start", 120), ("leaf2", "start", 120)]
    again = refused("apply_change", change_id=plan["change_id"], approval_token=token)
    assert "already applied" in again and len(lab.log) == 2


@pytest.mark.parametrize(
    ("env", "seconds"),
    [({}, 120), ({"VCA_ROLLBACK_SECONDS": "5"}, 120),
     ({"VCA_SIM": "run/sim/fabric.json", "VCA_ROLLBACK_SECONDS": "5"}, 5)],
)  # fmt: skip
def test_the_rollback_window_is_shortened_only_on_the_simulator(lab, monkeypatch, env, seconds):
    for name in ("VCA_SIM", "VCA_ROLLBACK_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    plan, token = planned()
    ok("apply_change", change_id=plan["change_id"], approval_token=token)
    assert lab.log[0] == ("leaf1", "start", seconds)


@pytest.mark.parametrize("value", ["0", "301", "five"])
def test_a_rollback_window_out_of_range_is_refused_before_any_write(lab, monkeypatch, value):
    monkeypatch.setenv("VCA_SIM", "run/sim/fabric.json")
    monkeypatch.setenv("VCA_ROLLBACK_SECONDS", value)
    plan, token = planned()
    reason = refused("apply_change", change_id=plan["change_id"], approval_token=token)
    assert "VCA_ROLLBACK_SECONDS" in reason and lab.log == []


def test_confirm_twice_sends_once_and_returns_the_same_record(lab):
    plan, token = planned()
    ok("apply_change", change_id=plan["change_id"], approval_token=token)
    first = ok("confirm_change", change_id=plan["change_id"])
    assert first["state"] == "CONFIRMED" and lab.steps("confirm") == ["leaf1", "leaf2"]
    assert ok("confirm_change", change_id=plan["change_id"]) == first
    assert ok("cancel_change", change_id=plan["change_id"]) == first  # confirmed stays confirmed
    assert lab.steps("confirm") == ["leaf1", "leaf2"] and lab.steps("cancel") == []


def test_cancel_twice_sends_once(lab):
    plan, token = planned()
    ok("apply_change", change_id=plan["change_id"], approval_token=token)
    first = ok("cancel_change", change_id=plan["change_id"])
    assert first["state"] == "ROLLED_BACK" and lab.steps("cancel") == ["leaf1", "leaf2"]
    assert ok("cancel_change", change_id=plan["change_id"]) == first
    assert ok("confirm_change", change_id=plan["change_id"]) == first
    assert lab.steps("cancel") == ["leaf1", "leaf2"] and lab.steps("confirm") == []


def test_extend_works_once_and_at_most_300_seconds(lab):
    plan, token = planned()
    ok("apply_change", change_id=plan["change_id"], approval_token=token)
    assert call("extend_change", change_id=plan["change_id"], seconds=301).is_error
    record = ok("extend_change", change_id=plan["change_id"], seconds=200)
    assert record["state"] == "VERIFYING" and lab.steps("extend") == ["leaf1", "leaf2"]
    assert "only once" in refused("extend_change", change_id=plan["change_id"], seconds=100)


def test_a_change_the_devices_rolled_back_is_returned_unchanged(lab, tmp_path):
    plan, token = planned()
    ok("apply_change", change_id=plan["change_id"], approval_token=token)
    path = tmp_path / "run/changes" / plan["change_id"] / "apply.json"
    record = json.loads(path.read_text()) | {"state": "ROLLED_BACK_BY_DEVICE"}
    path.write_text(json.dumps(record))
    fabric_rw.TRANSACTIONS.clear()  # as after a restart and reconcile
    assert ok("confirm_change", change_id=plan["change_id"])["state"] == "ROLLED_BACK_BY_DEVICE"
    assert ok("cancel_change", change_id=plan["change_id"])["state"] == "ROLLED_BACK_BY_DEVICE"
    assert lab.steps("confirm") == [] and lab.steps("cancel") == []


def test_a_change_in_flight_in_another_process_is_not_touched(lab):
    plan, token = planned()
    ok("apply_change", change_id=plan["change_id"], approval_token=token)
    fabric_rw.TRANSACTIONS.clear()
    assert "not in flight in this server" in refused("confirm_change", change_id=plan["change_id"])
    assert lab.steps("confirm") == []


def test_a_failed_apply_rolls_back_the_devices_already_started(lab, monkeypatch, tmp_path):
    devices = Devices(fail_start={"leaf2"})
    monkeypatch.setattr(fabric_rw, "_connect", devices.connect)
    plan, token = planned()
    reason = refused("apply_change", change_id=plan["change_id"], approval_token=token)
    # leaf2's Set may have landed though its reply was lost, so tx cancels it too
    assert "apply failed on leaf2" in reason and devices.steps("cancel") == ["leaf1", "leaf2"]
    assert ok("confirm_change", change_id=plan["change_id"])["state"] == "ROLLED_BACK"


@pytest.mark.parametrize("tool", ["confirm_change", "cancel_change"])
def test_a_change_never_applied_is_refused(lab, tool):
    plan, _ = planned()
    assert "was never applied" in refused(tool, change_id=plan["change_id"])
    assert "change id must be a UUIDv7" in refused(tool, change_id="../plan")


def test_a_plan_a_device_rejects_cannot_be_applied_even_with_its_token(lab, monkeypatch):
    class Rejecting(JsonRpc):
        def validate(self, ops):
            if self.name == "leaf2":
                raise JsonRpcError("clab-vca-leaf2 validate: invalid vni", 200)

    monkeypatch.setattr(fabric_rw, "_jsonrpc", Rejecting)
    plan, token = planned()
    assert plan["p1"]["status"] == "pass" and plan["p2"]["status"] == "fail"
    assert plan["p2"]["summary"] == "leaf2: clab-vca-leaf2 validate: invalid vni"
    assert plan["p2"]["reasons"] == ["device_validation"]  # Appendix A, S13
    reason = refused("apply_change", change_id=plan["change_id"], approval_token=token)
    assert "did not pass P1 and P2" in reason and lab.log == []


def test_the_extend_limit_is_published_in_the_input_schema():
    tools = {t.name: t for t in asyncio.run(fabric_rw.server.list_tools())}
    seconds = tools["extend_change"].input_schema["properties"]["seconds"]
    assert (seconds["minimum"], seconds["maximum"]) == (1, 300)


def test_a_plan_edited_after_approval_is_refused(lab, tmp_path):
    plan, token = planned()
    path = tmp_path / "run/changes" / plan["change_id"] / "plan.json"
    stored = json.loads(path.read_text())
    stored["ops"][0]["path"] = "/interface[name=ethernet-1/49]"  # an uplink, same hash kept
    path.write_text(json.dumps(stored))
    reason = refused("apply_change", change_id=plan["change_id"], approval_token=token)
    assert "the plan changed after it was hashed" in reason and lab.log == []
