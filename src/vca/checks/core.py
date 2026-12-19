"""What every check shares: the result type, the device reader and polling."""

import time
from collections.abc import Callable
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict

from vca.device.gnmi import DeviceError, GnmiClient
from vca.device.tx import GnmiDevice, Snapshot
from vca.device.values import Entry, entries
from vca.paths import by_name


class CheckResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    status: Literal["pass", "fail", "skip"]
    summary: str
    evidence: dict[str, Any]


class Reader(Protocol):
    def read(self, node: str, name: str) -> list[Entry]:
        """Entries of the catalog pattern `name` (src/vca/paths.py) on one switch."""

    def config(self, node: str, paths: list[str]) -> Snapshot:
        """Running config at each of the given concrete paths; a missing one is empty."""


class GnmiReader:
    """Reads over gNMI with whatever client `connect` builds (the verifier uses vca-ro)."""

    def __init__(self, connect: Callable[[str], GnmiClient]):
        self.connect = connect

    def read(self, node: str, name: str) -> list[Entry]:
        spec = by_name(name)  # only catalog patterns, never a free-form path
        with self.connect(node) as client:
            updates = client.get([spec.pattern], type="CONFIG" if spec.config else "ALL")
        return entries(updates, spec.pattern)

    def config(self, node: str, paths: list[str]) -> Snapshot:
        with GnmiDevice(self.connect(node)) as device:
            return device.read(paths)


def safe(check_id: str, check: Callable[[], CheckResult]) -> CheckResult:
    """Run a check; a switch that cannot be read makes it fail, with the error as evidence."""
    try:
        return check()
    except (DeviceError, OSError) as e:
        error = str(e)
        return CheckResult(
            id=check_id,
            status="fail",
            summary=f"{check_id} could not read the fabric: {error}",
            evidence={"error": error},
        )


def poll(
    check: Callable[[], CheckResult],
    interval: float = 2.0,
    budget: float = 45.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> CheckResult:
    """Retry a failing check until it passes or the budget is spent (Section 3.16)."""
    deadline, attempts = clock() + budget, 0
    while True:
        result, attempts = check(), attempts + 1
        left = deadline - clock()
        if result.status != "fail" or left <= 0:
            return result.model_copy(update={"evidence": result.evidence | {"attempts": attempts}})
        sleep(min(interval, left))
