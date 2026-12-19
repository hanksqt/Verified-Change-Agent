"""ChangeSet (Section 3.8) and the plan hash (Section 3.11).

A ChangeSet is a flat list of ops `{device, op, path, value}`, sorted by device and path so the same
intent always gives the same bytes. The plan hash is SHA-256 over the RFC 8785 canonical JSON of
`{intent, changeset, device_diffs}`; approvals must quote it.
"""

import hashlib
from collections.abc import Iterable, Mapping
from typing import Literal

import rfc8785
from pydantic import BaseModel, ConfigDict, JsonValue, model_validator

from vca.device import pathparse


class Op(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    device: str
    op: Literal["update", "replace", "delete"]
    path: str
    value: JsonValue = None

    @model_validator(mode="after")
    def _shape(self) -> Op:
        if not self.path.startswith("/"):
            raise ValueError(f"path must start with /: {self.path!r}")
        pathparse.elements(self.path)  # raises on malformed keys
        if self.op == "delete" and self.value is not None:
            raise ValueError(f"delete of {self.path} carries no value")
        if self.op != "delete" and self.value is None:
            raise ValueError(f"{self.op} of {self.path} needs a value")
        return self


class ChangeSet(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ops: tuple[Op, ...]

    @classmethod
    def of(cls, ops: Iterable[Op | Mapping]) -> ChangeSet:
        parsed = [o if isinstance(o, Op) else Op.model_validate(o) for o in ops]
        seen = set()
        for o in parsed:
            if (o.device, o.path) in seen:
                raise ValueError(f"{o.device} {o.path} appears twice in one ChangeSet")
            seen.add((o.device, o.path))
        return cls(ops=tuple(sorted(parsed, key=lambda o: (o.device, o.path))))

    def devices(self) -> list[str]:
        return sorted({o.device for o in self.ops})

    def ops_for(self, device: str) -> list[tuple[str, str, JsonValue]]:
        return [(o.op, o.path, o.value) for o in self.ops if o.device == device]

    def as_dicts(self) -> list[dict]:
        return [o.model_dump(mode="json") for o in self.ops]


def canonical(data: object) -> bytes:
    return rfc8785.dumps(data)


def plan_hash(intent: BaseModel, changeset: ChangeSet, device_diffs: Mapping[str, str]) -> str:
    plan = {
        "intent": intent.model_dump(mode="json"),
        "changeset": changeset.as_dicts(),
        "device_diffs": dict(device_diffs),
    }
    return hashlib.sha256(canonical(plan)).hexdigest()


def short(digest: str) -> str:
    """The 12 hex characters an operator quotes when approving."""
    return digest[:12]
