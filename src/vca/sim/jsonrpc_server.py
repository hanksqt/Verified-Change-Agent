"""JSON-RPC of a simulated switch: `validate` and `diff`, the two calls fabric-rw makes for P2.

The diff is SR Linux CLI text (`output-format text`): a marker column, then five spaces and four
per level, list entries headed by their key values, the way render/scope.diff_changes reads it.
"""

import base64
import binascii
import copy
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from vca.device.pathparse import elements
from vca.sim.gnmi_server import SimDevice, SimError, apply_ops
from vca.sim.tree import identity, strip

INDENT = 5


def _value(value: object) -> str:
    text = str(value).lower() if isinstance(value, bool) else str(value)
    return f'"{text}"' if " " in text or not text else text


def _line(marker: str, depth: int, text: str) -> str:
    return f"{marker}{' ' * (INDENT + 4 * depth)}{text}\n"


def _header(name: str, item: dict) -> str:
    return " ".join([name, *(v for _, v in identity(item))])


def _block(marker: str, depth: int, head: str, body: dict, entry: bool = False) -> str:
    """A container, or a list entry whose head already names its key leaves."""
    keys = {k for k, _ in identity(body)} if entry else set()
    inner = {k: v for k, v in body.items() if k not in keys}
    return (_line(marker, depth, f"{head} {{") + _leaves(marker, depth + 1, inner)
            + _line(marker, depth, "}"))  # fmt: skip


def _leaves(marker: str, depth: int, tree: dict) -> str:
    """Every line of a subtree that is all added or all removed."""
    out = ""
    for name, value in tree.items():
        out += _one(marker, depth, name, value)
    return out


def _one(marker: str, depth: int, name: str, value: object) -> str:
    if isinstance(value, dict):
        return _block(marker, depth, name, value)
    if isinstance(value, list) and value and all(isinstance(i, dict) for i in value):
        return "".join(_block(marker, depth, _header(name, i), i, entry=True) for i in value)
    if isinstance(value, list):
        items = "".join(_line(marker, depth + 1, _value(i)) for i in value)
        return _line(marker, depth, f"{name} [") + items + _line(marker, depth, "]")
    return _line(marker, depth, f"{name} {_value(value)}")


def cli_diff(before: dict, after: dict, depth: int = 0) -> str:
    """What changes from `before` to `after`, as the switch prints it."""
    out = ""
    for name in list(dict.fromkeys([*before, *after])):
        old, new = before.get(name), after.get(name)
        if old == new:
            continue
        if old is None or new is None:
            out += _one("+" if old is None else "-", depth, name, new if old is None else old)
        elif isinstance(old, dict) and isinstance(new, dict):
            inner = cli_diff(old, new, depth + 1)
            out += _line(" ", depth, f"{name} {{") + inner + _line(" ", depth, "}")
        elif _keyed(old) and _keyed(new):
            olds = {identity(i): i for i in old}
            news = {identity(i): i for i in new}
            for key in dict.fromkeys([*olds, *news]):
                a, b = olds.get(key), news.get(key)
                head = _header(name, a or b)
                if a is None or b is None:
                    marker, item = ("+", b) if a is None else ("-", a)
                    out += _block(marker, depth, head, item, entry=True)
                elif a != b:
                    inner = cli_diff(a, b, depth + 1)
                    out += _line(" ", depth, f"{head} {{") + inner + _line(" ", depth, "}")
        else:
            out += _one("-", depth, name, old) + _one("+", depth, name, new)
    return out


def _keyed(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(i, dict) and identity(i) for i in value)


def _ops(commands: list[dict]) -> list:
    ops = []
    for c in commands:
        if c.get("action") not in ("update", "replace", "delete") or "path" not in c:
            raise SimError(None, f"bad command {c!r}")
        path = [(strip(name), keys) for name, keys in elements(c["path"])]
        ops.append((c["action"], path, c.get("value")))
    return ops


def _answer(device: SimDevice, method: str, params: dict) -> list:
    if method not in ("validate", "diff"):
        raise SimError(None, f"the simulator does not serve {method}")
    before = device.config()
    after = copy.deepcopy(before)
    apply_ops(after, _ops(params.get("commands", [])))
    return [{}] if method == "validate" else [cli_diff(before, after)]


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def do_POST(self):  # noqa: N802 - http.server method name
        if self.path != "/jsonrpc":
            return self._send(404, {})
        try:
            scheme, _, encoded = self.headers.get("Authorization", "").partition(" ")
            user, _, password = base64.b64decode(encoded).decode().partition(":")
        except binascii.Error, UnicodeDecodeError:
            scheme = ""
        if scheme != "Basic" or not self.server.device.authorized(user, password):
            return self._send(401, {})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            method, params, rid = body["method"], body.get("params", {}), body.get("id")
        except ValueError, KeyError, TypeError:
            return self._send(400, {})
        try:
            reply = {
                "jsonrpc": "2.0",
                "id": rid,
                "result": _answer(self.server.device, method, params),
            }
        except SimError as e:
            reply = {"jsonrpc": "2.0", "id": rid, "error": {"code": -1, "message": str(e)}}
        return self._send(200, reply)

    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:  # one line per request is noise in the corpus logs
        pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    device: SimDevice


def serve_jsonrpc(device: SimDevice, tls_dir: Path) -> tuple[_Server, str]:
    """Start the device's JSON-RPC server on a free 127.0.0.1 port, over TLS from make_tls."""
    server = _Server(("127.0.0.1", 0), _Handler)
    server.device = device
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tls_dir / "server.pem", tls_dir / "server.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"127.0.0.1:{server.server_address[1]}"
