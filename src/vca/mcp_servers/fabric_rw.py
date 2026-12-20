"""fabric-rw (127.0.0.1:8201, scope fabric:write): plans and applies changes as vca-rw.

Every write is a gNMI commit-confirmed Set through tx.py, and `apply_change` needs the approval
token for the plan's hash (Section 3.12 rule 6). The write-side state of each change is kept in
run/changes/<change_id>/apply.json, where `tx.reconcile` reads it at startup; record.json
next to it is the change agent's.
"""

import json
import os
import threading
import uuid
from datetime import UTC, datetime
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field, ValidationError

from vca import changeset as plans
from vca import intent as intents
from vca import sot
from vca.checks.core import GnmiReader
from vca.checks.policy import check_p1
from vca.cli import vca_dev
from vca.device import lock, tx
from vca.device.jsonrpc import JsonRpcClient, JsonRpcError
from vca.mcp_servers import auth, catalog, fabric_common
from vca.mcp_servers.fabric_common import device_errors, root
from vca.plans import Plan
from vca.render import services

server, verifier = fabric_common.make_server(
    "fabric-rw",
    "Fabric (read-write)",
    "Plans changes and applies them to the lab fabric as vca-rw, always as commit confirmed. "
    "apply_change needs the approval token for the plan hash.",
)

ROLLBACK_SECONDS = 120  # Section 3.16
SIM_ROLLBACK = "VCA_ROLLBACK_SECONDS"  # S02 on the simulator lets the timer run out in 5 s


def rollback_seconds() -> int:
    """120 s, unless the simulator (VCA_SIM) runs with VCA_ROLLBACK_SECONDS; the lab never does."""
    value = os.environ.get(SIM_ROLLBACK)
    if not value or not os.environ.get("VCA_SIM"):
        return ROLLBACK_SECONDS
    if not value.isdigit() or not 1 <= int(value) <= 300:
        raise ToolError(f"{SIM_ROLLBACK} must be 1 to 300 seconds, not {value!r}")
    return int(value)


FINAL = ("CONFIRMED", "ROLLED_BACK", "ROLLED_BACK_BY_DEVICE")
TRANSACTIONS: dict[str, tx.Transaction] = {}  # changes this process holds open
_LOCK = threading.Lock()

ChangeId = Annotated[str, Field(description="The change id plan_change returned.")]


def _reader() -> GnmiReader:
    return fabric_common.reader("vca-rw")


def _jsonrpc(node: str) -> JsonRpcClient:
    return vca_dev.jsonrpc_client(root(), node, "vca-rw")


def _connect(node: str) -> tx.GnmiDevice:
    return tx.GnmiDevice(vca_dev.gnmi_client(root(), node, "vca-rw"))


def _tool(name: str) -> dict:
    return {
        "name": name,
        "title": catalog.spec(name).title,
        "annotations": catalog.annotations(name),
    }


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Check(BaseModel):
    status: str
    summary: str
    reasons: list[str] = []


class PlanResult(BaseModel):
    change_id: str
    plan_hash: str
    devices: list[str]
    p1: Check
    p2: Check
    diffs: dict[str, str]


def _p2(changeset) -> tuple[Check, dict[str, str]]:
    """Each device validates its ops and diffs them in a private candidate (no config change)."""
    errors, diffs = [], {}
    for device in changeset.devices():
        ops = changeset.ops_for(device)
        try:
            with _jsonrpc(device) as client:
                client.validate(ops)
                diffs[device] = client.diff(ops)
        except (JsonRpcError, OSError) as e:
            errors.append(f"{device}: {e}"[: fabric_common.REASON_LIMIT])
    if errors:
        return Check(status="fail", summary=errors[0], reasons=["device_validation"]), diffs
    return Check(status="pass", summary=f"{len(diffs)} devices accept the change"), diffs


@server.tool(**_tool("plan_change"))
def plan_change(
    intent: Annotated[dict, Field(description="The intent, per schemas/intent.schema.json.")],
    change_id: Annotated[
        str | None,
        Field(description="A new UUIDv7 for this change; one is made when it is left out."),
    ] = None,
) -> PlanResult:
    """Render an intent, run P1 and P2, diff it on each device and store the plan under run/."""
    base = root()
    if change_id is None:
        change_id = str(uuid.uuid7())
    elif (fabric_common.change_dir(base, change_id) / "plan.json").exists():
        # a stored plan may already be approved; it is never replaced, only planned anew
        raise ToolError(f"change {change_id} already has a plan")
    current = sot.load(base)
    with device_errors("P1"):
        p1_result = check_p1(intent, current, _reader(), base / "run" / "locks" / "fabric.lock")
    p1 = Check(status=p1_result.status, summary=p1_result.summary,
               reasons=p1_result.evidence.get("reasons", []))  # fmt: skip
    ops, diffs, p2 = [], {}, Check(status="skip", summary="P1 failed")
    plan_hash = ""
    if p1.status == "pass":
        wanted = intents.parse_intent(intent)
        try:
            changeset = services.render(wanted, current, services.fault_from_env(os.environ))
        except services.RenderError as e:
            raise ToolError(f"render failed: {e}"[: fabric_common.REASON_LIMIT]) from None
        p2, diffs = _p2(changeset)
        ops = changeset.as_dicts()
        plan_hash = plans.plan_hash(wanted, changeset, diffs)
    plan = Plan(change_id=change_id, intent=intent, ops=ops, plan_hash=plan_hash,
                p1=p1.model_dump(), p2=p2.model_dump(), diffs=diffs)  # fmt: skip
    fabric_common.save_plan(base, plan)
    devices = sorted({o["device"] for o in ops})
    return PlanResult(change_id=change_id, plan_hash=plan_hash, devices=devices, p1=p1, p2=p2,
                      diffs=diffs)  # fmt: skip


class ChangeRecord(BaseModel):
    change_id: str
    state: str
    plan_hash: str
    devices: list[str]
    timestamps: dict[str, str]
    extended: int | None = None
    detail: str = ""


def _path(change_id: str):
    return fabric_common.change_dir(root(), change_id) / "apply.json"


def _read(change_id: str) -> dict:
    path = _path(change_id)
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        raise ToolError(f"change {change_id} was never applied") from None
    except ValueError:
        raise ToolError(f"the record of change {change_id} is unreadable") from None


def _write(record: dict) -> None:
    path = _path(record["change_id"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
    tmp.replace(path)


def _move(record: dict, state: str, detail: str = "") -> dict:
    record["state"] = state
    record.setdefault("timestamps", {})[state] = _now()
    if detail:
        record["detail"] = detail[: fabric_common.REASON_LIMIT]
    _write(record)
    return record


def _answer(record: dict) -> ChangeRecord:
    try:
        return ChangeRecord.model_validate({k: record.get(k) for k in ChangeRecord.model_fields
                                            if k in record})  # fmt: skip
    except ValidationError:
        raise ToolError(f"the record of change {record.get('change_id')} is unreadable") from None


def _approval_key() -> str:
    try:
        return (root() / ".secrets" / "approval_key").read_text().strip()
    except OSError:
        raise ToolError("no approval key: run make secrets") from None


@server.tool(**_tool("apply_change"))
def apply_change(
    change_id: ChangeId,
    approval_token: Annotated[str, Field(description="The approval token for this plan's hash.")],
) -> ChangeRecord:
    """Start a commit-confirmed change on every device of an approved plan."""
    plan = fabric_common.load_plan(root(), change_id)
    if not auth.verify(_approval_key(), change_id, plan.plan_hash, approval_token):
        raise ToolError("the approval token does not match this plan")
    if plan.p1.get("status") != "pass" or plan.p2.get("status") != "pass" or not plan.ops:
        raise ToolError(f"change {change_id} did not pass P1 and P2")
    try:  # the token binds the hash; recomputing it binds the ops actually sent
        same = plan.plan_hash == plans.plan_hash(
            intents.parse_intent(plan.intent), plan.changeset(), plan.diffs
        )
    except ValidationError, ValueError:
        same = False
    if not same:
        raise ToolError(f"the plan changed after it was hashed; plan change {change_id} again")
    seconds = rollback_seconds()
    devices = sorted({o["device"] for o in plan.ops})
    record = {"change_id": change_id, "state": "APPLYING", "plan_hash": plan.plan_hash,
              "devices": devices, "timestamps": {"APPLYING": _now()}}  # fmt: skip
    with _LOCK:
        try:  # creating the record is what spends the token: a second call finds it
            fd = os.open(_path(change_id), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            raise ToolError(f"change {change_id} was already applied; a token works once") from None
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(record, indent=1, sort_keys=True) + "\n")
        transaction = tx.Transaction(change_id, plan.ops, _connect, root() / "run", seconds)
        try:
            transaction.apply()
        except lock.LockedError as e:
            _move(record, "ROLLED_BACK", str(e))
            raise ToolError(f"nothing applied: {e}"[: fabric_common.REASON_LIMIT]) from None
        except tx.TxError as e:
            _move(record, e.state or "NEEDS_ATTENTION", str(e))
            raise ToolError(str(e)[: fabric_common.REASON_LIMIT]) from None
        TRANSACTIONS[change_id] = transaction
        return _answer(_move(record, "VERIFYING"))


def _open(change_id: str) -> tuple[dict, tx.Transaction | None]:
    """The record, and the transaction when the change is still open in this process."""
    record = _read(change_id)
    if record.get("state") in FINAL:
        return record, None
    if record.get("state") != "VERIFYING" or change_id not in TRANSACTIONS:
        raise ToolError(
            f"change {change_id} is {record.get('state')} and not in flight in this server"
        )
    return record, TRANSACTIONS[change_id]


@server.tool(**_tool("confirm_change"))
def confirm_change(change_id: ChangeId) -> ChangeRecord:
    """Confirm every device of an applied change; a finished change comes back unchanged."""
    with _LOCK:
        record, transaction = _open(change_id)
        if transaction is None:
            return _answer(record)
        try:
            transaction.confirm_all()
        except tx.TxError as e:
            TRANSACTIONS.pop(change_id, None)
            _move(record, e.state or "NEEDS_ATTENTION", str(e))
            raise ToolError(str(e)[: fabric_common.REASON_LIMIT]) from None
        TRANSACTIONS.pop(change_id, None)
        return _answer(_move(record, "CONFIRMED"))


@server.tool(**_tool("cancel_change"))
def cancel_change(change_id: ChangeId) -> ChangeRecord:
    """Cancel every device of an applied change; a finished change comes back unchanged."""
    with _LOCK:
        record, transaction = _open(change_id)
        if transaction is None:
            return _answer(record)
        try:
            transaction.cancel_all()
        except tx.TxError as e:
            TRANSACTIONS.pop(change_id, None)
            _move(record, e.state or "NEEDS_ATTENTION", str(e))
            raise ToolError(str(e)[: fabric_common.REASON_LIMIT]) from None
        TRANSACTIONS.pop(change_id, None)
        return _answer(_move(record, "ROLLED_BACK", "cancelled"))


@server.tool(**_tool("extend_change"))
def extend_change(
    change_id: ChangeId,
    seconds: Annotated[int, Field(ge=1, le=300, description="New rollback window, 1 to 300 s.")],
) -> ChangeRecord:
    """Set a new rollback window once for an applied change; config is not touched."""
    with _LOCK:
        record, transaction = _open(change_id)
        if transaction is None:
            raise ToolError(f"change {change_id} is {record['state']}; there is no window")
        try:
            transaction.extend_all(seconds)
        except (tx.TxError, ValueError) as e:
            raise ToolError(str(e)[: fabric_common.REASON_LIMIT]) from None
        record["extended"] = seconds
        _write(record)
        return _answer(record)


def main() -> None:
    tx.reconcile(root() / "run", _connect)  # settle what a crash left before taking new work
    fabric_common.serve(server, verifier, "fabric-rw")


if __name__ == "__main__":
    main()
