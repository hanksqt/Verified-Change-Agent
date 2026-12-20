"""The simulated fabric in one process: every switch of sot/fabric.yaml over gNMI and JSON-RPC on
127.0.0.1 with a throwaway CA, the fabric model behind them, and a control endpoint for pings.

`start` writes <out>/fabric.json (the file VCA_SIM names) once everything listens. The switches
know the same users and passwords as the lab's, read from .secrets/.
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from vca import sot
from vca.sim import fabric_model
from vca.sim.gnmi_server import SimDevice, SimFabric, make_tls, serve
from vca.sim.jsonrpc_server import serve_jsonrpc

TARGET = "fabric.json"
MODULE = "vca.sim"
WAIT = 30.0


class SimUnavailable(RuntimeError):
    pass


@dataclass
class Running:
    devices: dict[str, SimDevice]
    gnmi: SimFabric
    servers: list[ThreadingHTTPServer]
    target: Path

    def stop(self) -> None:
        self.target.unlink(missing_ok=True)  # first: nobody may connect to a fabric going away
        self.gnmi.stop()
        for server in self.servers:
            server.shutdown()
            server.server_close()


class _Control(BaseHTTPRequestHandler):
    """POST /ping {"host", "ip"} -> {"ok": bool}: one echo request through the fabric model."""

    server: ThreadingHTTPServer

    def do_POST(self):  # noqa: N802 - http.server method name
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            host, ip = str(body["host"]), str(body["ip"])
        except ValueError, KeyError, TypeError:
            body = None
        if self.path != "/ping" or body is None:
            self.send_response(404 if self.path != "/ping" else 400)
            self.end_headers()
            return
        data = json.dumps({"ok": self.server.ping(host, ip)}).encode()  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


def start(root: Path, out: Path) -> Running:
    current = sot.load(root)
    users = {user: (root / ".secrets" / info["secret"]).read_text().strip()
             for user, info in current.baseline["users"].items()}  # fmt: skip
    ca = make_tls(out / "tls")
    devices = {n: SimDevice(n, users, fabric_model.baseline(n))
               for n in sot.switch_roles(current.fabric)}  # fmt: skip
    for device in devices.values():  # a switch boots with its startup config already committed
        device.commits.append({"id": 1, "type": "shared", "name": "default", "status": "complete",
                               "username": "__internal__", "started": device.last_change,
                               "ended": device.last_change})  # fmt: skip
    model = fabric_model.FabricModel(current.fabric)
    lock = threading.Lock()  # one model; each read copies every switch's config under its own lock

    def configs() -> dict[str, dict]:
        return {n: d.config() for n, d in devices.items()}

    def state(node: str) -> dict:
        with lock:
            return model.state(configs())[node]

    def ping(host: str, ip: str) -> bool:
        with lock:
            return model.ping(configs(), host, ip)

    for name, device in devices.items():
        device.state = partial(state, name)
    gnmi = serve(devices, out / "tls")
    servers, jsonrpc = [], {}
    for name, device in devices.items():
        server, jsonrpc[name] = serve_jsonrpc(device, out / "tls")
        servers.append(server)
    control = ThreadingHTTPServer(("127.0.0.1", 0), _Control)
    control.daemon_threads = True
    control.ping = ping  # type: ignore[attr-defined]
    threading.Thread(target=control.serve_forever, daemon=True).start()
    servers.append(control)
    target = out / TARGET
    tmp = target.with_suffix(".tmp")
    control_url = f"http://127.0.0.1:{control.server_address[1]}"
    tmp.write_text(json.dumps({"gnmi": gnmi.address, "jsonrpc": jsonrpc, "ca": str(ca),
                               "control": control_url}))  # fmt: skip
    os.replace(tmp, target)
    return Running(devices, gnmi, servers, target)


def _paths(root: Path) -> tuple[Path, Path, Path]:
    return root / "run" / "pids" / "sim.pid", root / "run" / "sim", root / "run" / "logs"


def _pid(path: Path) -> int:
    try:
        return int(path.read_text().strip())
    except OSError, ValueError:
        return 0


def up(root: Path) -> tuple[Path, bool]:
    """Start the simulator in the background unless it runs; (its VCA_SIM file, started now)."""
    from vca.cli.vca_lab import process_runs

    pid_file, out, logs = _paths(root)
    target = out / TARGET
    if process_runs(_pid(pid_file), MODULE) and target.exists():
        return target, False
    for path in (pid_file.parent, out, logs):
        path.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    with (logs / "sim.log").open("a") as log:
        process = subprocess.Popen(  # noqa: S603 - our own module, fixed argv
            [sys.executable, "-m", MODULE, "serve"], cwd=root, stdout=log,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
        )  # fmt: skip
    pid_file.write_text(str(process.pid))
    deadline = time.monotonic() + WAIT
    while not target.exists():
        if process.poll() is not None or time.monotonic() > deadline:
            process.kill()
            pid_file.unlink(missing_ok=True)
            raise SimUnavailable("the simulator did not start: see run/logs/sim.log")
        time.sleep(0.1)
    return target, True


def down(root: Path) -> bool:
    """Stop the simulator `up` started; whether one was running."""
    from vca.cli.vca_lab import process_runs

    pid_file, out, _ = _paths(root)
    pid = _pid(pid_file)
    running = process_runs(pid, MODULE)
    if running:
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 10
        while process_runs(pid, MODULE) and time.monotonic() < deadline:
            time.sleep(0.1)
        if process_runs(pid, MODULE):
            os.kill(pid, signal.SIGKILL)
        try:  # reap it when this process started it, or it lingers as a zombie
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
    pid_file.unlink(missing_ok=True)
    (out / TARGET).unlink(missing_ok=True)
    return running
