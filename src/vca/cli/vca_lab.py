"""vca-lab: lab secrets, startup configs and reset (Sections 3.5 and 3.14). Run from the root."""

import json
import os
import secrets
import signal
import socket
import string
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import typer

from vca import sot
from vca.mcp_servers import CLIENTS, SERVERS
from vca.render.baseline import host_ports, render_startup

if TYPE_CHECKING:
    from vca.changeset import Op
    from vca.device import gnmi, tx

# What reset reads on every switch. A checkpoint revert is refused for vca-rw (/system is read
# only), so reset undoes, as one confirmed change, everything services, drains and the corpus
# can change.
NI = "/network-instance[name=*]/type"
VXLAN = "/tunnel-interface[name=vxlan1]/vxlan-interface[index=*]"
IRB = "/interface[name=irb0]"
GROUPS = "/network-instance[name=default]/protocols/bgp/group[group-name=*]/admin-state"
HOST_PORT = {"admin-state": "enable", "vlan-tagging": True}
KEEP = ("default", "mgmt")  # hard rule 6: never touch mgmt

app = typer.Typer(no_args_is_help=True, add_completion=False)
services_app = typer.Typer(
    no_args_is_help=True, help="The MCP servers and the two agents, in the background."
)
app.add_typer(services_app, name="services")

ALPHABET = string.ascii_letters + string.digits


class LabError(RuntimeError):
    """A lab command cannot run; the message says what to do."""


def _password() -> str:
    # Letters and digits only, so the SR Linux CLI never needs quoting (render/baseline.py).
    return "".join(secrets.choice(ALPHABET) for _ in range(24))


def _generators(baseline: dict) -> dict[str, Callable[[], str]]:
    gens: dict[str, Callable[[], str]] = {
        u["secret"]: _password for u in baseline["users"].values()
    }
    gens["approval_key"] = lambda: secrets.token_hex(32)
    gens["mcp_tokens.json"] = _mcp_tokens
    gens["anthropic_api_key"] = str  # empty: the operator pastes a key to use --brain claude
    return gens


def _mcp_tokens() -> str:
    """One random bearer token per client per server it uses; a token carries its server's scope."""
    tokens = [
        {"client_id": client, "server": server, "scopes": [SERVERS[server][1]],
         "token": secrets.token_hex(32)}
        for client, servers in CLIENTS.items()
        for server in servers
    ]  # fmt: skip
    return json.dumps({"tokens": tokens}, indent=1) + "\n"


def ensure_secrets(root: Path) -> list[str]:
    """Create every missing secret file (mode 600) and return their names. Never overwrites."""
    loaded = sot.load(root)
    folder = root / ".secrets"
    folder.mkdir(mode=0o700, exist_ok=True)
    folder.chmod(0o700)
    created = []
    for name, generate in _generators(loaded.baseline).items():
        try:
            fd = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w") as f:
            f.write(generate())
        created.append(name)
    return created


def _read_passwords(root: Path, baseline: dict) -> dict[str, str]:
    passwords = {}
    for user, spec in baseline["users"].items():
        path = root / ".secrets" / spec["secret"]
        if not path.is_file():
            raise LabError(f"missing .secrets/{spec['secret']}: run make secrets first")
        passwords[user] = path.read_text().strip()
    return passwords


def _write_private_or_public(path: Path, text: str, private: bool) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    tmp.chmod(0o600 if private else 0o644)
    tmp.replace(path)


def write_startup(root: Path) -> list[Path]:
    """Render run/startup/ from the source of truth and secrets. Password files get mode 600."""
    loaded = sot.load(root)
    passwords = _read_passwords(root, loaded.baseline)
    try:
        files = render_startup(loaded, passwords)
    except ValueError as e:
        raise LabError(f"{e}: fix .secrets/ or run make secrets") from e
    out = root / "run" / "startup"
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    written = []
    for name, text in files.items():
        path = out / name
        _write_private_or_public(path, text, any(pw in text for pw in passwords.values()))
        written.append(path)
    return written


def reset_reads(fabric: dict, node: str) -> list[str]:
    return [NI, VXLAN, IRB, GROUPS] + [f"/interface[name={p}]" for p in host_ports(fabric, node)]


def reset_ops(fabric: dict, node: str, snapshot: gnmi.Snapshot) -> list[Op]:
    """The ops that take one switch back to the baseline; none when it is already there."""
    # Device modules need `make protos`; vca-lab secrets and startup run before it.
    from vca.changeset import Op
    from vca.device.values import entries

    def found(path: str) -> list:
        return entries(snapshot.get(path, []), path)

    ops = [
        Op(device=node, op="delete", path=f"/network-instance[name={e.keys['name']}]")
        for e in found(NI)
        if e.keys["name"] not in KEEP
    ]
    ops += [
        Op(
            device=node,
            op="delete",
            path=VXLAN.replace("*", str(e.keys["index"])),
        )
        for e in found(VXLAN)
    ]
    if found(IRB):
        ops.append(Op(device=node, op="delete", path=IRB))
    for port in host_ports(fabric, node):
        path = f"/interface[name={port}]"
        if [{k: v for k, v in e.value.items() if k != "name"} for e in found(path)] != [HOST_PORT]:
            ops.append(Op(device=node, op="replace", path=path, value=HOST_PORT))
    ops += [
        Op(device=node, op="update", path=GROUPS.replace("*", e.keys["group-name"]), value="enable")
        for e in found(GROUPS)
        if e.value == "disable"
    ]
    return ops


def reset(root: Path, connect: tx.Connect | None = None, profile: str = "full") -> dict[str, int]:
    """Take every switch of the profile back to the baseline with one commit-confirmed change as
    vca-rw, check it, confirm it, then clear sot/services/. Returns the op count per switch."""
    from vca.changeset import ChangeSet
    from vca.cli.vca_dev import gnmi_client
    from vca.device import lock, tx
    from vca.device.gnmi import DeviceError

    root = Path(root)
    run_dir = root / "run"
    fabric = sot.load(root).fabric
    if profile not in fabric["profiles"]:
        raise LabError(f"no profile named {profile}")
    nodes = list(sot.switch_roles(fabric, fabric["profiles"][profile]))
    if connect is None:

        def connect(node: str) -> tx.GnmiDevice:
            return tx.GnmiDevice(gnmi_client(root, node, "vca-rw"))

    def plan() -> list[Op]:
        ops = []
        for node in nodes:
            with connect(node) as device:
                ops += reset_ops(fabric, node, device.read(reset_reads(fabric, node)))
        return ops

    try:
        tx.reconcile(run_dir, connect)  # settles a crashed change and clears a stale lock
        held = lock.FabricLock(run_dir / "locks" / "fabric.lock").holder()
        if held:
            raise LabError(f"change {held.get('change_id')} holds the fabric lock; reset refused")
        ops = plan()
        if ops:
            changes = ChangeSet.of(ops).as_dicts()
            transaction = tx.Transaction(str(uuid.uuid7()), changes, connect, run_dir)
            transaction.apply()
            try:
                left = plan()
            except BaseException:
                transaction.cancel_all()  # never leave a commit pending and the lock held
                raise
            if left:
                transaction.cancel_all()
                paths = ", ".join(f"{o.device} {o.path}" for o in left)
                raise LabError(f"still off the baseline after the change, cancelled: {paths}")
            transaction.confirm_all()
    except (DeviceError, tx.TxError, lock.LockedError, OSError, ValueError) as e:
        raise LabError(f"reset failed: {e}") from None
    for path in (root / "sot" / "services").glob("*.yaml"):
        path.unlink()
    (root / "sot" / "drained.yaml").unlink(missing_ok=True)  # the reset undrained every spine
    counts = dict.fromkeys(nodes, 0)
    for op in ops:
        counts[op.device] += 1
    return counts


# Name -> (module, port), started in this order: the verifier needs fabric-ro and probe, and the
# change agent needs fabric-rw, fabric-ro and the verifier.
SERVICES = {
    "fabric-rw": ("vca.mcp_servers.fabric_rw", SERVERS["fabric-rw"][0]),
    "fabric-ro": ("vca.mcp_servers.fabric_ro", SERVERS["fabric-ro"][0]),
    "probe": ("vca.mcp_servers.probe", SERVERS["probe"][0]),
    "verifier": ("vca.agents.verifier.app", 8302),  # Section 3.13
    "change-agent": ("vca.agents.change.app", 8301),
}


def process_runs(pid: int, module: str) -> bool:
    """Alive and running `module`: a pid the OS has reused for something else is not ours."""
    try:
        return module.encode() in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False


def _listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _pid(path: Path) -> int:
    try:
        return int(path.read_text().strip())
    except OSError, ValueError:
        return 0


def services_up(root: Path, spawn=subprocess.Popen, alive=process_runs, ready=_listening,
                wait: float = 15.0) -> list[str]:  # fmt: skip
    """Start each service that is not running, in its own session, logging to run/logs/."""
    if not (root / ".secrets" / "mcp_tokens.json").exists():
        raise LabError("no .secrets/mcp_tokens.json: run make secrets first")
    pids, logs = root / "run" / "pids", root / "run" / "logs"
    pids.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    started = []
    for name, (module, port) in SERVICES.items():
        pid_file = pids / f"{name}.pid"
        if alive(_pid(pid_file), module):
            continue
        if ready(port):  # clients would hand their bearer tokens to whatever listens there
            raise LabError(f"{name} was not started: 127.0.0.1:{port} is in use by another process")
        with (logs / f"{name}.log").open("a") as log:
            process = spawn([sys.executable, "-m", module], cwd=root, stdout=log,
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            start_new_session=True)  # fmt: skip
        pid_file.write_text(str(process.pid))
        deadline = time.monotonic() + wait
        while not ready(port):
            if process.poll() is not None or time.monotonic() >= deadline:
                raise LabError(f"{name} did not start: see run/logs/{name}.log")
            time.sleep(0.2)
        started.append(name)
    return started


def services_down(root: Path, alive=process_runs, kill=os.kill, wait: float = 10.0) -> list[str]:
    """Stop the servers our pid files name, and only if the pid still runs that server."""
    stopped = []
    for name, (module, _port) in SERVICES.items():
        pid_file = root / "run" / "pids" / f"{name}.pid"
        if not pid_file.exists():
            continue
        pid = _pid(pid_file)
        if alive(pid, module):
            kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + wait
            while alive(pid, module) and time.monotonic() < deadline:
                time.sleep(0.2)
            if alive(pid, module):
                kill(pid, signal.SIGKILL)
            stopped.append(name)
        pid_file.unlink()
    return stopped


def _run(action: Callable[[], None]) -> None:
    try:
        action()
    except (LabError, sot.SotError) as e:
        typer.echo(f"vca-lab: {e}", err=True)
        raise typer.Exit(1) from e


@app.command("secrets")
def secrets_cmd() -> None:
    """Create any missing secret in .secrets/ (never overwrites)."""

    def action() -> None:
        created = ensure_secrets(Path.cwd())
        for name in created:
            typer.echo(f"created .secrets/{name}")
        if not created:
            typer.echo("all secrets exist, nothing created")

    _run(action)


@app.command("startup")
def startup_cmd() -> None:
    """Render run/startup/<node>.cli and the wan1 FRR config."""

    def action() -> None:
        for path in write_startup(Path.cwd()):
            typer.echo(f"wrote {path.relative_to(Path.cwd())}")

    _run(action)


@app.command("reset")
def reset_cmd(profile: str = typer.Option("full", help="Containerlab profile that is up.")) -> None:
    """Take every switch back to the baseline in one confirmed change and clear sot/services/."""

    def action() -> None:
        counts = reset(Path.cwd(), profile=profile)
        for node, n in counts.items():
            typer.echo(f"{node}: {n} ops" if n else f"{node}: at baseline")
        typer.echo("confirmed" if any(counts.values()) else "nothing to change")
        typer.echo("cleared sot/services/")

    _run(action)


@services_app.command("up")
def services_up_cmd() -> None:
    """Start fabric-rw, fabric-ro, probe, the verifier and the change agent on 127.0.0.1.

    Logs go to run/logs/. VCA_APPROVAL_TIMEOUT in the environment sets the change agent's
    approval timeout (default 300 s).
    """

    def action() -> None:
        started = services_up(Path.cwd())
        typer.echo(f"started {', '.join(started)}" if started else "all servers already running")

    _run(action)


@services_app.command("down")
def services_down_cmd() -> None:
    """Stop the servers services up started."""

    def action() -> None:
        stopped = services_down(Path.cwd())
        typer.echo(f"stopped {', '.join(stopped)}" if stopped else "no server was running")

    _run(action)
