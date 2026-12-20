"""Minimal gNMI simulator for CI: one TLS gRPC server per device, each with a JSON config tree.

It answers the way SR Linux 26.7.2 answered on the lab (specs/phase-4/plan.md): Set is one
transaction, the Commit Confirmed extension starts a rollback timer, and the error codes and texts
match the device, including ABORTED (not FAILED_PRECONDITION) for writes while a commit is pending.
"""

import copy
import hmac
import json
import os
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from concurrent import futures
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from pathlib import Path

import grpc

from vca.device._gen import gnmi_ext_pb2, gnmi_pb2, gnmi_pb2_grpc
from vca.sim.tree import merge

IN_PROGRESS = "Cannot commit transaction (commit confirmed in progress)"
VNI_MAX = 16777215
# The device's own words for each commit action, used in its error texts.
VERBS = {"confirm": "accept", "cancel": "reject", "set_rollback_duration": "reset-timeout"}
IGNORED = {"confirm": "confirm", "cancel": "reject", "set_rollback_duration": "reset-timeout"}

Elem = tuple[str, dict[str, str]]
Op = tuple[str, list[Elem], object]


class SimError(Exception):
    def __init__(self, code: grpc.StatusCode, message: str):
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _key_value(text: str) -> object:
    return int(text) if text.isdigit() else text


def _strip(name: str) -> str:
    return name.split(":")[-1]


def _child(node: dict, name: str, keys: dict[str, str], create: bool) -> dict | None:
    if not keys:
        if name not in node and create:
            node[name] = {}
        return node.get(name)
    items = node.setdefault(name, []) if create else node.get(name, [])
    for item in items:
        if all(str(item.get(k)) == v for k, v in keys.items()):
            return item
    if not create:
        return None
    item = {k: _key_value(v) for k, v in keys.items()}
    items.append(item)
    return item


def _check_value(value: object, where: str) -> None:
    if isinstance(value, dict):
        for raw, inner in value.items():
            _check_value(inner, f"{where}/{_strip(raw)}")
    elif where.endswith("/vni") and not (isinstance(value, int) and 1 <= value <= VNI_MAX):
        raise SimError(
            grpc.StatusCode.INVALID_ARGUMENT,
            f"Schema leaf '{where}' could not parse json element value '{value}': "
            f'Invalid value "{value}": Must be an integer in range 1..{VNI_MAX}',
        )


def apply_ops(tree: dict, ops: list[Op]) -> None:
    """Apply gNMI ops to a config tree; SimError for a value the switch would refuse."""
    for action, elems, value in ops:
        if action == "delete":
            _delete(tree, elems)
        else:
            _check_value(value, "/" + "/".join(name for name, _ in elems))
            _put(tree, elems, value, replace=action == "replace")


def _put(tree: dict, elems: list[Elem], value: object, replace: bool) -> None:
    if not elems:
        if not isinstance(value, dict):
            raise SimError(grpc.StatusCode.INVALID_ARGUMENT, "root value must be an object")
        if replace:
            tree.clear()
        merge(tree, value)
        return
    parent = tree
    for name, keys in elems[:-1]:
        parent = _child(parent, name, keys, create=True)
    name, keys = elems[-1]
    if not isinstance(value, dict):
        if keys:
            raise SimError(grpc.StatusCode.INVALID_ARGUMENT, f"list entry {name} needs an object")
        parent[name] = value
        return
    if replace and not keys:
        parent.pop(name, None)
    node = _child(parent, name, keys, create=True)
    if replace and keys:
        node.clear()
        node.update({k: _key_value(v) for k, v in keys.items()})
    merge(node, value)


def _delete(tree: dict, elems: list[Elem]) -> None:
    if not elems:
        tree.clear()
        return
    parent = tree
    for name, keys in elems[:-1]:
        parent = _child(parent, name, keys, create=False)
        if not isinstance(parent, dict):
            return
    name, keys = elems[-1]
    if not keys:
        parent.pop(name, None)
        return
    target = _child(parent, name, keys, create=False)
    if target is not None:
        parent[name].remove(target)


def _find(tree: dict, elems: list[Elem]) -> list[tuple[list[Elem], object]]:
    """Every node under a path; `*` and globs in keys match like the device."""
    found: list[tuple[list[Elem], object]] = []

    def walk(node: object, i: int, done: list[Elem]) -> None:
        if i == len(elems):
            found.append((done, copy.deepcopy(node)))
            return
        name, keys = elems[i]
        if not isinstance(node, dict) or name not in node:
            return
        child = node[name]
        if not keys:
            walk(child, i + 1, done + [(name, {})])
            return
        for item in child if isinstance(child, list) else []:
            if all(fnmatchcase(str(item.get(k, "")), v) for k, v in keys.items()):
                walk(item, i + 1, done + [(name, {k: str(item[k]) for k in keys})])

    walk(tree, 0, [])
    return found


def _wild(value: str) -> bool:
    return any(c in value for c in "*?[")


def _answer(tree: dict, elems: list[Elem]) -> list[tuple[list[Elem], object]]:
    """What SR Linux answers for one requested path: a concrete path gives its node; a path with
    a wildcard gives one update at the deepest concrete prefix holding only what matches, each
    matched list entry with its keys even when nothing below it is set (docs/srl-notes.md)."""
    cut = next((i for i, (_, keys) in enumerate(elems) if any(map(_wild, keys.values()))), None)
    if cut is None:
        return _find(tree, elems)
    found = []
    for done, node in _find(tree, elems[:cut]):
        pruned = _prune(node, elems[cut:])
        if pruned is not None:
            found.append((done, pruned))
    return found


def _prune(node: object, elems: list[Elem]) -> dict | None:
    name, keys = elems[0]
    if not isinstance(node, dict) or name not in node:
        return None
    child, rest = node[name], elems[1:]
    if not keys:
        inner = _prune(child, rest) if rest else copy.deepcopy(child)
        return None if inner is None else {name: inner}
    items = []
    for item in child if isinstance(child, list) else []:
        if all(fnmatchcase(str(item.get(k, "")), v) for k, v in keys.items()):
            inner = (_prune(item, rest) or {}) if rest else copy.deepcopy(item)
            items.append({k: item[k] for k in keys if k in item} | inner)
    return {name: items} if items else None


@dataclass
class _Pending:
    commit_id: str
    before: dict
    entry: dict
    timer: threading.Timer


class SimDevice:
    """One device's config, commit list and pending confirmed commit. Thread safe."""

    def __init__(self, name: str, users: Mapping[str, str], config: dict | None = None):
        self.name = name
        self.users = dict(users)
        self.running = copy.deepcopy(config or {})
        self.commits: list[dict] = []
        self.last_change = _now()
        # Operational state laid over config on a Get of type ALL; the fabric model sets it.
        self.state: Callable[[], dict] | None = None
        self._pending: _Pending | None = None
        self._lock = threading.RLock()

    def authorized(self, username: str | None, password: str | None) -> bool:
        expected = self.users.get(username or "")
        return expected is not None and hmac.compare_digest(expected, password or "")

    def config(self) -> dict:
        with self._lock:
            return copy.deepcopy(self.running)

    def get(self, elems: list[Elem], config_only: bool) -> list[tuple[list[Elem], object]]:
        # Before taking our lock: the model reads every switch, each under its own lock.
        state = self.state() if self.state and not config_only else None
        with self._lock:
            tree = self.running
            if not config_only:
                tree = copy.deepcopy(tree)
                if state:
                    merge(tree, state)
                system = tree.setdefault("system", {}).setdefault("configuration", {})
                system["commit"] = copy.deepcopy(self.commits)
                system["last-change"] = self.last_change
            return _answer(tree, elems)

    def set(self, ops: list[Op], commit: gnmi_ext_pb2.Commit | None, username: str) -> None:
        action = commit.WhichOneof("action") if commit else None
        with self._lock:
            if action in ("confirm", "cancel", "set_rollback_duration"):
                if ops:
                    raise SimError(grpc.StatusCode.INVALID_ARGUMENT, f"{action} carries no updates")
                self._commit_action(action, commit)
                return
            if self._pending:
                raise SimError(grpc.StatusCode.ABORTED, IN_PROGRESS)
            seconds = _seconds(commit.commit.rollback_duration) if commit else 0.0
            new = copy.deepcopy(self.running)
            apply_ops(new, ops)
            entry = {
                "id": len(self.commits) + 1,
                "type": "private",
                "name": f"grpcrpc-{len(self.commits) + 1}",
                "username": username,
                "started": _now(),
                "persist-id": commit.id if commit else "",
                "status": "unconfirmed" if commit else "complete",
            }
            self.commits.append(entry)
            if commit is None:
                self.running, entry["ended"] = new, _now()
                self.last_change = entry["ended"]
                return
            self._pending = _Pending(
                commit.id, self.running, entry, self._timer(commit.id, seconds)
            )
            self.running, self.last_change = new, _now()

    def _timer(self, commit_id: str, seconds: float) -> threading.Timer:
        timer = threading.Timer(seconds, self._expire, args=(commit_id,))
        timer.daemon = True
        timer.start()
        return timer

    def _commit_action(self, action: str, commit: gnmi_ext_pb2.Commit) -> None:
        pending = self._pending
        if pending is None:
            raise SimError(
                grpc.StatusCode.ABORTED,
                f"Commit confirmed {IGNORED[action]} command ignored "
                "(no commit confirmed in progress)",
            )
        if commit.id != pending.commit_id:
            raise SimError(
                grpc.StatusCode.ABORTED,
                f"Commit confirmed was started for candidate '{pending.entry['name']}' with "
                f"persist-id '{pending.commit_id}' (cannot {VERBS[action]} commit using "
                f"persist-id '{commit.id}')",
            )
        pending.timer.cancel()
        if action == "set_rollback_duration":
            seconds = _seconds(commit.set_rollback_duration.rollback_duration)
            pending.timer = self._timer(pending.commit_id, seconds)
        else:
            self._finish(keep=action == "confirm")

    def _finish(self, keep: bool) -> None:
        pending, self._pending = self._pending, None
        if not keep:
            self.running, self.last_change = pending.before, _now()
        pending.entry["status"] = "complete" if keep else "failed"
        pending.entry["ended"] = _now()

    def _expire(self, commit_id: str) -> None:
        with self._lock:
            if self._pending and self._pending.commit_id == commit_id:
                self._finish(keep=False)

    def stop(self) -> None:
        with self._lock:
            if self._pending:
                self._pending.timer.cancel()


def _seconds(duration) -> float:
    seconds = duration.seconds + duration.nanos / 1e9
    if seconds <= 0:
        raise SimError(grpc.StatusCode.INVALID_ARGUMENT, "rollback duration must be positive")
    return seconds


def _elems(prefix: gnmi_pb2.Path, path: gnmi_pb2.Path) -> list[Elem]:
    return [(_strip(e.name), dict(e.key)) for e in list(prefix.elem) + list(path.elem)]


def _path(elems: list[Elem]) -> gnmi_pb2.Path:
    return gnmi_pb2.Path(elem=[gnmi_pb2.PathElem(name=n, key=k) for n, k in elems])


def _value(typed: gnmi_pb2.TypedValue) -> object:
    kind = typed.WhichOneof("value")
    if kind not in ("json_ietf_val", "json_val"):
        raise SimError(grpc.StatusCode.INVALID_ARGUMENT, f"unsupported value type {kind}")
    return json.loads(getattr(typed, kind))


class _Servicer(gnmi_pb2_grpc.gNMIServicer):
    def __init__(self, device: SimDevice):
        self.device = device

    def _user(self, context: grpc.ServicerContext) -> str:
        metadata = dict(context.invocation_metadata())
        username = metadata.get("username")
        if not self.device.authorized(username, metadata.get("password")):
            context.abort(grpc.StatusCode.UNAUTHENTICATED, "Username or password is not valid")
        return username

    def Capabilities(self, request, context):  # noqa: N802 - gRPC method name
        self._user(context)
        return gnmi_pb2.CapabilityResponse(
            gNMI_version="0.10.0", supported_encodings=[gnmi_pb2.JSON_IETF]
        )

    def Get(self, request, context):  # noqa: N802
        self._user(context)
        config_only = request.type == gnmi_pb2.GetRequest.CONFIG
        notifications = []
        for path in request.path:
            found = self.device.get(_elems(request.prefix, path), config_only)
            updates = [
                gnmi_pb2.Update(
                    path=_path(elems),
                    val=gnmi_pb2.TypedValue(json_ietf_val=json.dumps(value).encode()),
                )
                for elems, value in found
            ]
            notifications.append(gnmi_pb2.Notification(timestamp=time.time_ns(), update=updates))
        return gnmi_pb2.GetResponse(notification=notifications)

    def Set(self, request, context):  # noqa: N802
        username = self._user(context)
        try:
            ops: list[Op] = [("delete", _elems(request.prefix, p), None) for p in request.delete]
            for action in ("replace", "update"):
                for u in getattr(request, action):
                    ops.append((action, _elems(request.prefix, u.path), _value(u.val)))
            commits = [e.commit for e in request.extension if e.HasField("commit")]
            self.device.set(ops, commits[0] if commits else None, username)
        except SimError as e:
            context.abort(e.code, str(e))
        return gnmi_pb2.SetResponse(timestamp=time.time_ns())


@dataclass
class SimFabric:
    devices: dict[str, SimDevice]
    servers: dict[str, grpc.Server]
    address: dict[str, str]

    def stop(self) -> None:
        for name, server in self.servers.items():
            server.stop(None)
            self.devices[name].stop()


def serve(devices: Mapping[str, SimDevice], tls_dir: Path, host: str = "127.0.0.1") -> SimFabric:
    """Start one server per device on a free port of `host`, with the certificate from make_tls."""
    creds = grpc.ssl_server_credentials(
        [((tls_dir / "server.key").read_bytes(), (tls_dir / "server.pem").read_bytes())]
    )
    servers, address = {}, {}
    for name, device in devices.items():
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=8))
        gnmi_pb2_grpc.add_gNMIServicer_to_server(_Servicer(device), server)
        port = server.add_secure_port(f"{host}:0", creds)
        server.start()
        servers[name], address[name] = server, f"{host}:{port}"
    return SimFabric(dict(devices), servers, address)


def make_tls(directory: Path) -> Path:
    """Write a throwaway CA and a server certificate for 127.0.0.1 and localhost; return the CA."""
    directory.mkdir(parents=True, exist_ok=True)
    ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]

    def openssl(*args: str) -> None:
        subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["openssl", *args],  # noqa: S607
            cwd=directory,
            check=True,
            capture_output=True,
        )

    # Python's ssl checks key usage strictly (VERIFY_X509_STRICT), so both certificates carry it.
    openssl("req", "-x509", *ec, "-days", "2", "-subj", "/CN=vca-sim-ca",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            "-keyout", "ca.key", "-out", "ca.pem")  # fmt: skip
    openssl("req", *ec, "-subj", "/CN=vca-sim", "-keyout", "server.key", "-out", "server.csr")
    (directory / "server.ext").write_text(
        "subjectAltName=IP:127.0.0.1,DNS:localhost\nbasicConstraints=CA:FALSE\n"
        "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
        "authorityKeyIdentifier=keyid\n"
    )
    openssl("x509", "-req", "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
            "-CAcreateserial", "-days", "2", "-extfile", "server.ext",
            "-out", "server.pem")  # fmt: skip
    for key in ("ca.key", "server.key"):
        os.chmod(directory / key, 0o600)
    return directory / "ca.pem"
