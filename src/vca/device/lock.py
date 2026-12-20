"""The fabric lock: one change at a time (Section 3.16). It touches only the lock file, never a
device, so the read side (P1) can ask who holds it without loading tx."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path


class LockedError(Exception):
    pass


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class FabricLock:
    """One change at a time (Section 3.13). The file holds the holder's PID and change id."""

    def __init__(self, path: Path):
        self.path = path
        self.held: str | None = None  # the change id this object locked with

    def holder(self) -> dict | None:
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return None
        except ValueError:
            return {"pid": None, "change_id": "unreadable lock file"}

    def acquire(self, change_id: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            held = self.holder() or {}
            raise LockedError(
                f"fabric locked by change {held.get('change_id')} (pid {held.get('pid')})"
            ) from None
        with os.fdopen(fd, "w") as f:
            json.dump({"pid": os.getpid(), "change_id": change_id, "since": _now()}, f)
        self.held = change_id

    def release(self) -> None:
        """Remove the lock only if this object took it, in this process."""
        held = self.holder()
        mine = {"pid": os.getpid(), "change_id": self.held}
        if self.held and held and {k: held.get(k) for k in mine} == mine:
            self.path.unlink(missing_ok=True)
        self.held = None

    def clear_stale(self) -> bool:
        """Remove the lock if its process is gone. Returns True when it removed one."""
        held = self.holder()
        if held is None:
            return False
        pid = held.get("pid")
        if isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, 0)
                return False
            except PermissionError:
                return False  # alive, owned by another user
            except ProcessLookupError:
                pass
        self.path.unlink(missing_ok=True)
        return True
