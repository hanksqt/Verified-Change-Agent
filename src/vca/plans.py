"""Stored plans: what fabric-rw `plan_change` writes to run/changes/<change_id>/plan.json, and what
the other tools and the verifier read back. No device code, so the read side can load it."""

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from vca.changeset import ChangeSet
from vca.intent import check_change_id


class PlanError(ValueError):
    """A change id that names no folder, or a plan that is missing or unreadable."""


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    change_id: str
    intent: dict
    ops: list[dict]
    plan_hash: str
    p1: dict
    p2: dict
    diffs: dict[str, str]

    def changeset(self) -> ChangeSet:
        return ChangeSet.of(self.ops)


def change_dir(base: Path, change_id: str) -> Path:
    """run/changes/<change_id>; only a canonical UUIDv7 names a folder."""
    try:
        check_change_id(change_id)
    except ValueError as e:
        raise PlanError(str(e)) from None
    return Path(base) / "run" / "changes" / change_id


def save(base: Path, plan: Plan) -> Path:
    path = change_dir(base, plan.change_id) / "plan.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(plan.model_dump(mode="json"), indent=1, sort_keys=True) + "\n")
    tmp.replace(path)
    return path


def load(base: Path, change_id: str) -> Plan:
    path = change_dir(base, change_id) / "plan.json"
    try:
        return Plan.model_validate_json(path.read_text())
    except FileNotFoundError:
        raise PlanError(f"no plan for change {change_id}") from None
    except ValidationError, ValueError:
        raise PlanError(f"the plan for change {change_id} is unreadable") from None
