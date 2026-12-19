"""vca-lab: lab secrets, startup configs and reset (Sections 3.5 and 3.14). Run from the root."""

import os
import secrets
import string
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import typer

from vca import sot
from vca.render.baseline import host_ports, render_startup

if TYPE_CHECKING:
    from vca.changeset import Op
    from vca.device import tx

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
    return gens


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


def reset_ops(fabric: dict, node: str, snapshot: tx.Snapshot) -> list[Op]:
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
    from vca.device import tx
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
        held = tx.FabricLock(run_dir / "locks" / "fabric.lock").holder()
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
    except (DeviceError, tx.TxError, tx.LockedError, OSError, ValueError) as e:
        raise LabError(f"reset failed: {e}") from None
    for path in (root / "sot" / "services").glob("*.yaml"):
        path.unlink()
    counts = dict.fromkeys(nodes, 0)
    for op in ops:
        counts[op.device] += 1
    return counts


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
