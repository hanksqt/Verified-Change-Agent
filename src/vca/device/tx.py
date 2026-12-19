"""Multi-device confirmed transactions, the fabric lock and reconciliation (Phase 4).

Every write is a commit-confirmed Set whose commit id is the change id, so the device's commit list
(`persist-id`) and our logs line up. Devices are written one by one in name order; the first failure
cancels every device already written. Each step appends a JSON line to run/changes/<id>/tx.log and
devices.json keeps each device's config at the op paths before and after its Set, which is what
reconciliation compares against after a crash.
"""

import json
import os
import uuid
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from vca.device import gnmi
from vca.device.jsonrpc import JsonRpcClient, JsonRpcError
from vca.device.values import entries

ACTIONS = ("update", "replace", "delete")
MAX_EXTEND_SECONDS = 300
COMMITS = "/system/configuration/commit[id=*]"

Op = tuple[str, str, object]
Snapshot = dict[str, list]  # op path -> [[path, value], ...] as read from the device


class LockedError(Exception):
    pass


class TxError(Exception):
    """A transaction step failed. `state` is where the change ended: ROLLED_BACK, NEEDS_ATTENTION,
    or None when the transaction is still open (a failed extend)."""

    def __init__(self, message: str, state: str | None, device: str | None = None):
        super().__init__(message)
        self.state, self.device = state, device


class Device(Protocol):
    def __enter__(self) -> Device: ...
    def __exit__(self, *exc) -> None: ...
    def read(self, paths: list[str]) -> Snapshot: ...
    def start(self, ops: list[Op], change_id: str, seconds: int) -> None: ...
    def confirm(self, change_id: str) -> None: ...
    def cancel(self, change_id: str) -> None: ...
    def extend(self, change_id: str, seconds: int) -> None: ...
    def commit_status(self, change_id: str) -> str | None: ...


Connect = Callable[[str], Device]


class GnmiDevice:
    """The gNMI Commit Confirmed adapter. Owns the client and closes it on exit."""

    def __init__(self, client: gnmi.GnmiClient):
        self.client = client

    def __enter__(self) -> GnmiDevice:
        return self

    def __exit__(self, *exc) -> None:
        self.client.close()

    def read(self, paths: list[str]) -> Snapshot:
        snapshot = {}
        for path in paths:
            try:
                updates = self.client.get([path], type="CONFIG")
            except gnmi.NotFoundError:
                updates = []
            snapshot[path] = [[p, v] for p, v in updates]
        return snapshot

    def start(self, ops: list[Op], change_id: str, seconds: int) -> None:
        self.client.set(ops, gnmi.commit_start(change_id, seconds))

    def confirm(self, change_id: str) -> None:
        self.client.confirm(change_id)

    def cancel(self, change_id: str) -> None:
        self.client.cancel(change_id)

    def extend(self, change_id: str, seconds: int) -> None:
        self.client.set_rollback_duration(change_id, seconds)

    def commit_status(self, change_id: str) -> str | None:
        """The device's status for this change's commit: unconfirmed, complete, failed or None."""
        found = [
            e.value.get("status")
            for e in entries(self.client.get([COMMITS]), COMMITS)
            if e.value.get("persist-id") == change_id
        ]
        return found[-1] if found else None


class JsonRpcDevice:
    """Fallback for a device that rejects the gNMI Commit extension (Phase 4 task 6): JSON-RPC set
    with confirm-timeout, then tools confirmed-accept or confirmed-reject. Off unless asked for.

    JSON-RPC cannot name the commit (its persist-id stays empty) or move the timer, so status means
    "some commit is pending" and extend is refused.
    """

    def __init__(self, client: JsonRpcClient):
        self.client = client

    def __enter__(self) -> JsonRpcDevice:
        return self

    def __exit__(self, *exc) -> None:
        self.client.close()

    def _call(self, fn: Callable, *args):
        try:
            return fn(*args)
        except JsonRpcError as e:
            text = str(e)
            if e.status == 401:
                raise gnmi.AuthError(text) from None
            if "commit confirmed in progress" in text:  # the same words the gNMI path answers with
                raise gnmi.AbortedError(text) from None
            raise gnmi.DeviceError(text) from None

    def read(self, paths: list[str]) -> Snapshot:
        results = self._call(self.client.get, paths, "running")
        return {path: [[path, value]] for path, value in zip(paths, results, strict=True)}

    def start(self, ops: list[Op], change_id: str, seconds: int) -> None:
        self._call(lambda: self.client.set(ops, confirm_timeout=seconds))

    def confirm(self, change_id: str) -> None:
        self._call(self.client.tools, "/system/configuration/confirmed-accept")

    def cancel(self, change_id: str) -> None:
        self._call(self.client.tools, "/system/configuration/confirmed-reject")

    def extend(self, change_id: str, seconds: int) -> None:
        raise gnmi.DeviceError(f"{self.client.host}: JSON-RPC cannot change the rollback timer")

    def commit_status(self, change_id: str) -> str | None:
        result = self._call(self.client.get, ["/system/configuration/commit"])
        commits = (result[0] or {}).get("commit", []) if result else []
        return "unconfirmed" if any(c.get("status") == "unconfirmed" for c in commits) else None


def check_change_id(change_id: str) -> str:
    """Change ids name files and device commits, so only the canonical UUIDv7 form passes."""
    try:
        parsed = uuid.UUID(change_id)
    except ValueError, TypeError, AttributeError:
        parsed = None
    if parsed is None or parsed.version != 7 or str(parsed) != change_id:
        raise ValueError(f"change id must be a UUIDv7, got {change_id!r}")
    return change_id


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _write_json(path: Path, data: object) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    tmp.replace(path)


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


def _group(ops: Iterable[Mapping]) -> dict[str, list[Op]]:
    by_device: dict[str, list[Op]] = {}
    for op in ops:
        device, action = op.get("device"), op.get("op")
        if not isinstance(device, str) or not device:
            raise ValueError(f"every op needs a device name: {op!r}")
        if action not in ACTIONS:
            raise ValueError(f"unknown op {action!r}, expected one of {ACTIONS}")
        if not isinstance(op.get("path"), str):
            raise ValueError(f"every op needs a path: {op!r}")
        by_device.setdefault(device, []).append((action, op["path"], op.get("value")))
    if not by_device:
        raise ValueError("a transaction with no ops")
    return {name: by_device[name] for name in sorted(by_device)}


def _nothing_pending(error: Exception) -> bool:
    """ABORTED on confirm or cancel means our commit is not pending there (already reverted)."""
    return isinstance(error, gnmi.AbortedError)


class Transaction:
    def __init__(
        self,
        change_id: str,
        ops: Iterable[Mapping],
        connect: Connect,
        run_dir: Path,
        rollback_seconds: int = 120,
    ):
        if rollback_seconds <= 0:
            raise ValueError("rollback window must be positive")
        self.change_id = check_change_id(change_id)
        self.ops = _group(ops)
        self.connect = connect
        self.rollback_seconds = rollback_seconds
        self.dir = run_dir / "changes" / change_id
        self.lock = FabricLock(run_dir / "locks" / "fabric.lock")
        self.sent: list[str] = []
        self.extended = False
        self.state = {name: {"before": None, "after": None, "sent": False} for name in self.ops}

    def _log(self, step: str, device: str | None, ok: bool, detail: str = "") -> None:
        line = {"time": _now(), "change_id": self.change_id, "step": step, "device": device}
        line |= {"ok": ok, "detail": detail}
        with (self.dir / "tx.log").open("a") as f:
            f.write(json.dumps(line, sort_keys=True) + "\n")

    def _save(self) -> None:
        _write_json(self.dir / "devices.json", self.state)

    def apply(self) -> None:
        """Start a confirmed commit on every device. On a failure, cancel and raise TxError."""
        self.lock.acquire(self.change_id)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._log("lock", None, True)
        self._save()
        for name, ops in self.ops.items():
            paths = list(dict.fromkeys(path for _, path, _ in ops))
            try:
                with self.connect(name) as device:
                    self.state[name]["before"] = device.read(paths)
                    self._save()
                    self.state[name]["sent"] = True  # the Set may land even if its reply is lost
                    self._save()
                    device.start(ops, self.change_id, self.rollback_seconds)
                    self.sent.append(name)
                    self._log("set", name, True)
                    self.state[name]["after"] = device.read(paths)
                    self._save()
            except Exception as e:  # any failure, ours or the device's, must not leave commits open
                self._log("set", name, False, str(e))
                state = self._cancel([n for n in self.ops if self.state[n]["sent"]])
                cause = None if isinstance(e, gnmi.DeviceError) else e
                raise TxError(f"apply failed on {name}: {e}", state, name) from cause

    def _cancel(self, names: list[str]) -> str:
        """Cancel on each device, keep going on errors, release the lock, return the end state."""
        failed = []
        for name in names:
            try:
                with self.connect(name) as device:
                    device.cancel(self.change_id)
                self._log("cancel", name, True)
            except Exception as e:
                if _nothing_pending(e):
                    self._log("cancel", name, True, f"nothing pending: {e}")
                else:
                    failed.append(name)
                    self._log("cancel", name, False, str(e))
        self.lock.release()
        self._log("unlock", None, True)
        return "NEEDS_ATTENTION" if failed else "ROLLED_BACK"

    def confirm_all(self) -> None:
        """Confirm device by device. A failure is never retried: the rest are cancelled, and if any
        device was already confirmed the change NEEDS_ATTENTION."""
        for i, name in enumerate(self.sent):
            try:
                with self.connect(name) as device:
                    device.confirm(self.change_id)
                self._log("confirm", name, True)
            except Exception as e:
                self._log("confirm", name, False, str(e))
                state = self._cancel(self.sent[i:])
                if i > 0:
                    state = "NEEDS_ATTENTION"
                raise TxError(f"confirm failed on {name}: {e}", state, name) from None
        self.lock.release()
        self._log("unlock", None, True)

    def cancel_all(self) -> None:
        state = self._cancel(list(self.sent))
        if state != "ROLLED_BACK":
            raise TxError("cancel failed on at least one device, see tx.log", state)

    def extend_all(self, seconds: int) -> None:
        """Restart every device's rollback timer at `seconds` from now. Allowed once."""
        if not 0 < seconds <= MAX_EXTEND_SECONDS:
            raise ValueError(f"extend must be 1 to {MAX_EXTEND_SECONDS} seconds, got {seconds}")
        if self.extended:
            raise TxError("the rollback window can be extended only once", None)
        self.extended = True
        for name in self.sent:
            try:
                with self.connect(name) as device:
                    device.extend(self.change_id, seconds)
                self._log("extend", name, True, f"{seconds} s")
            except gnmi.DeviceError as e:
                self._log("extend", name, False, str(e))
                raise TxError(f"extend failed on {name}: {e}", None, name) from None

    def status(self) -> dict[str, bool]:
        """Whether each device still holds this change as a pending commit."""
        pending = {}
        for name in self.ops:
            with self.connect(name) as device:
                pending[name] = device.commit_status(self.change_id) == "unconfirmed"
        return pending


IN_FLIGHT = ("APPLYING", "VERIFYING", "CONFIRMING", "ROLLING_BACK")


def _verdict(state: dict, running: Snapshot, status: str | None, cancelled: bool) -> str:
    """kept, reverted or unknown, from the config first and the commit status only on a tie."""
    before, after = state["before"], state["after"]
    if before is None:
        return "unknown"
    if after is None:
        return "reverted" if running == before and status != "complete" else "unknown"
    if before == after == running:
        if cancelled or status == "failed":
            return "reverted"
        return "kept" if status == "complete" else "unknown"
    if running == before:
        return "reverted"
    if running == after:
        return "kept"
    return "unknown"


def _check_device(name: str, state: dict, change_id: str, connect: Connect) -> tuple[str, bool]:
    try:
        with connect(name) as device:
            status = device.commit_status(change_id)
            cancelled = False
            if status == "unconfirmed":
                try:
                    device.cancel(change_id)
                    cancelled = True
                except gnmi.DeviceError as e:
                    if not _nothing_pending(e):
                        raise
                status = device.commit_status(change_id)
            running = device.read(list((state["before"] or {}).keys()))
    except Exception:  # an unreachable device is a fact to report, not a reason to stop
        return "unknown", False
    return _verdict(state, running, status, cancelled), cancelled


def _reconcile_one(run_dir: Path, change_id: str, connect: Connect) -> tuple[str, dict]:
    path = run_dir / "changes" / change_id / "devices.json"
    if not path.exists():
        return "ROLLED_BACK", {"reason": "no device was written before the restart", "devices": {}}
    states = json.loads(path.read_text())
    verdicts, any_cancelled = {}, False
    for name, state in states.items():
        if not state.get("sent"):
            verdicts[name] = "untouched"
            continue
        verdicts[name], cancelled = _check_device(name, state, change_id, connect)
        any_cancelled |= cancelled
    written = {v for name, v in verdicts.items() if v != "untouched"}
    if not written or written == {"reverted"}:
        if any_cancelled:
            reason = "pending commits cancelled at restart; config is back to before"
            return "ROLLED_BACK", {"reason": reason, "devices": verdicts}
        reason = "no pending commit and config is back to before"
        return "ROLLED_BACK_BY_DEVICE", {"reason": reason, "devices": verdicts}
    if written == {"kept"}:
        return "CONFIRMED", {"reason": "commits confirmed and config matches", "devices": verdicts}
    reason = "devices disagree with the change or could not be read"
    return "NEEDS_ATTENTION", {"reason": reason, "devices": verdicts}


def reconcile(run_dir: Path, connect: Connect) -> dict[str, str]:
    """At process start: clear a stale lock, then settle every change left in flight.

    While a live process holds the lock it may have commits pending, so nothing is touched.
    """
    lock = FabricLock(run_dir / "locks" / "fabric.lock")
    lock.clear_stale()
    if lock.holder() is not None:
        return {}
    settled = {}
    for record_path in sorted((run_dir / "changes").glob("*/record.json")):
        record = json.loads(record_path.read_text())
        change_id = record_path.parent.name
        if record.get("state") not in IN_FLIGHT:
            continue
        try:
            check_change_id(change_id)
        except ValueError:  # never send a stray name to a device as a commit id
            state, details = "NEEDS_ATTENTION", {"reason": "not a change id", "devices": {}}
        else:
            state, details = _reconcile_one(run_dir, change_id, connect)
        now = _now()
        record["state"] = state
        record.setdefault("timestamps", {})[state] = now
        record["reconciled"] = {"time": now} | details
        _write_json(record_path, record)
        settled[change_id] = state
    return settled
