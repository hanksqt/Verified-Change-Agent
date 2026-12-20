"""Change records (Section 3.11): run/changes/<change_id>/record.json, the change agent's own file.

A record is rewritten whole after every move (temp file, then rename), and only through `move`,
which checks the state table and refuses a copy that is older than the file.
"""

import json
import logging
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from vca import plans
from vca.agents.change.statemachine import State, TransitionError, check
from vca.device.lock import _now

log = logging.getLogger(__name__)


class RecordError(ValueError):
    """A change with no record, an unreadable record, or a record that already exists."""


class ChangeRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    change_id: str
    task_id: str
    context_id: str
    requester: str
    request: str  # the operator's text, or the JSON of an intent sent as data
    brain: str
    state: State
    timestamps: dict[str, str]
    trace_id: str = ""
    intent: dict | None = None
    changeset: list[dict] = []
    p1: dict | None = None
    p2: dict | None = None
    diffs: dict[str, str] = {}
    plan_hash: str = ""
    summary: str = ""
    precheck: dict | None = None
    approval: dict | None = None  # who, when, plan hash
    apply: dict | None = None  # fabric-rw's answers, per device
    postcheck: dict | None = None
    reason: str = ""  # why it was rejected, rolled back or needs attention
    explanation: str = ""  # the brain's words on a rollback


def _path(root: Path, change_id: str) -> Path:
    try:
        return plans.change_dir(root, change_id) / "record.json"
    except plans.PlanError as e:
        raise RecordError(str(e)) from None


def _write(root: Path, record: ChangeRecord) -> None:
    path = _path(root, record.change_id)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record.model_dump(mode="json"), indent=1, sort_keys=True) + "\n")
    tmp.replace(path)


def new(root: Path, *, change_id: str, task_id: str, context_id: str, requester: str,
        request: str, brain: str, trace_id: str = "") -> ChangeRecord:  # fmt: skip
    record = ChangeRecord(change_id=change_id, task_id=task_id, context_id=context_id,
                          requester=requester, request=request, brain=brain,
                          state=State.RECEIVED, timestamps={State.RECEIVED: _now()},
                          trace_id=trace_id)  # fmt: skip
    path = _path(root, change_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x"):  # claims the change id: a second record for it fails here
            pass
    except FileExistsError:
        raise RecordError(f"change {change_id} already has a record") from None
    _write(root, record)
    return record


def load(root: Path, change_id: str) -> ChangeRecord:
    path = _path(root, change_id)
    try:
        return ChangeRecord.model_validate_json(path.read_text())
    except FileNotFoundError:
        raise RecordError(f"no record for change {change_id}") from None
    except ValidationError, ValueError:
        raise RecordError(f"the record of change {change_id} is unreadable") from None


def move(root: Path, record: ChangeRecord, to: State, **fields) -> ChangeRecord:
    """Move to `to` with `fields` set, store it and return the new record."""
    check(record.state, to)
    now = load(root, record.change_id).state
    if now != record.state:
        raise TransitionError(f"change {record.change_id} is {now} now, not {record.state}")
    data = record.model_dump() | fields
    data |= {"state": to, "timestamps": record.timestamps | {to: _now()}}
    moved = ChangeRecord.model_validate(data)
    _write(root, moved)
    return moved


def all_records(root: Path) -> list[ChangeRecord]:
    """Every readable record, oldest first (UUIDv7 ids sort by time). Bad files are logged."""
    found = []
    for path in sorted((Path(root) / "run" / "changes").glob("*/record.json")):
        try:
            found.append(load(root, path.parent.name))
        except RecordError as e:
            log.warning("skipped %s: %s", path, e)
    return found
