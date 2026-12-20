"""Scenarios of the change corpus, one YAML file each: corpus/scenarios/<id>-<slug>.yaml."""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from vca.agents.change.statemachine import State
from vca.render.services import FAULTS

DRIFT_REPORTED = "DRIFT_REPORTED"  # S16 ends with a verdict, not a change record
FINAL_STATES = {s.value for s in State} | {DRIFT_REPORTED}
Status = Literal["pass", "fail", "skip", "not_run"]


class ScenarioError(ValueError):
    """A scenario file that breaks the contract; the message names the file."""


class Expect(BaseModel):
    model_config = ConfigDict(extra="forbid")

    final_state: str
    checks: dict[str, Status] = {}  # check id (or switch, for drift) to the status it must have
    reasons: dict[str, list[str]] = {}  # check id to text that must appear in that check
    device_writes: bool | None  # None: not the agent's to judge (S16's manual edit)
    baseline_after: bool

    @field_validator("final_state")
    @classmethod
    def _state(cls, value: str) -> str:
        if value not in FINAL_STATES:
            raise ValueError(f"{value!r} is not a change state or {DRIFT_REPORTED}")
        return value


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^S\d\d$")
    title: str
    request: str | None  # the scripted sentence; None when the scenario asks for drift only
    env: dict[str, str] = {}  # fault switches for fabric-rw
    approval: Literal["approve", "reject", "wrong_hash", "none"]
    action: Literal["none", "kill_change_agent_after_apply", "continuous_ping", "manual_edit"]
    requires: list[str] = []
    expect: Expect

    @field_validator("env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        if set(value) - {"VCA_FAULT"}:
            raise ValueError("env may set only VCA_FAULT; the runner sets VCA_LAB_FAULTS itself")
        if "VCA_FAULT" in value and value["VCA_FAULT"] not in FAULTS:
            raise ValueError(f"unknown fault {value['VCA_FAULT']!r}, expected one of {FAULTS}")
        return value


def load(path: Path) -> Scenario:
    try:
        found = Scenario.model_validate(yaml.safe_load(path.read_text()))
    except (OSError, yaml.YAMLError) as e:
        raise ScenarioError(f"{path.name}: {e}") from None
    except ValidationError as e:
        first = e.errors(include_input=False)[0]
        where = ".".join(str(p) for p in first["loc"]) or "scenario"
        raise ScenarioError(f"{path.name}: {where}: {first['msg']}") from None
    if not path.name.startswith(f"{found.id}-"):
        raise ScenarioError(f"{path.name}: id {found.id} does not match the file name")
    return found


def load_all(folder: Path) -> list[Scenario]:
    """Every scenario in id order. Each may require only scenarios that run before it."""
    paths = sorted(Path(folder).glob("S*.yaml"))
    if not paths:
        raise ScenarioError(f"no scenario files in {folder}")
    found = [load(p) for p in paths]
    seen: set[str] = set()
    for path, scenario in zip(paths, found, strict=True):
        if scenario.id in seen:
            raise ScenarioError(f"{path.name}: id {scenario.id} is used twice")
        for required in scenario.requires:
            if required not in seen:
                raise ScenarioError(f"{path.name}: {required} is not an earlier scenario")
        seen.add(scenario.id)
    return found
