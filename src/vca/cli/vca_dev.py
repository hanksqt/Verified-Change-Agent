"""vca-dev: developer tools against the running lab. Run from the repo root.

Device clients read passwords from .secrets/ and verify TLS with the lab CA; nothing here prints a
credential.
"""

import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
import yaml

from vca import intent, sot
from vca.changeset import ChangeSet
from vca.checks.probe import ProbeError, Prober
from vca.device import lock, tx
from vca.device.gnmi import DeviceError, GnmiClient
from vca.device.jsonrpc import JsonRpcClient, JsonRpcError
from vca.device.values import entries
from vca.paths import PATHS
from vca.render import scope, services

app = typer.Typer(no_args_is_help=True, add_completion=False)
paths_app = typer.Typer(no_args_is_help=True, help="The path catalog in src/vca/paths.py.")
app.add_typer(paths_app, name="paths")

FIXTURES = Path("tests/fixtures/srl-26.7.2")
RECORD_NODES = ("leaf1", "spine1")
DESCRIPTION = {"description": "p3-probe"}
# JSON-RPC calls recorded on leaf1 as vca-rw. validate and diff never change the device.
JSONRPC_RECORDINGS = {
    "get-version": (
        "get",
        {"commands": [{"path": "/system/information/version", "datastore": "state"}]},
    ),
    "validate-ok": (
        "validate",
        {
            "commands": [
                {"action": "update", "path": "/interface[name=ethernet-1/2]", "value": DESCRIPTION}
            ]
        },
    ),
    "validate-bad-vni": (
        "validate",
        {
            "commands": [
                {
                    "action": "update",
                    "path": "/tunnel-interface[name=vxlan1]/vxlan-interface[index=999]",
                    "value": {"type": "bridged", "ingress": {"vni": 16777216}},
                }
            ]
        },
    ),
    "diff-description": (
        "diff",
        {
            "output-format": "text",
            "commands": [
                {"action": "update", "path": "/interface[name=ethernet-1/2]", "value": DESCRIPTION}
            ],
        },
    ),
}


def lab_ca(root: Path) -> Path:
    lab = sot.load(root).fabric["lab"]
    return root / "lab" / f"clab-{lab}" / ".tls" / "ca" / "ca.pem"


def _password(root: Path, user: str) -> str:
    secret = sot.load(root).baseline["users"][user]["secret"]
    return (root / ".secrets" / secret).read_text().strip()


def gnmi_client(root: Path, node: str, user: str = "vca-ro") -> GnmiClient:
    lab = sot.load(root).fabric["lab"]
    return GnmiClient(f"clab-{lab}-{node}:57400", lab_ca(root), user, _password(root, user))


def jsonrpc_client(root: Path, node: str, user: str = "vca-rw") -> JsonRpcClient:
    lab = sot.load(root).fabric["lab"]
    return JsonRpcClient(f"clab-{lab}-{node}", lab_ca(root), user, _password(root, user))


@dataclass(frozen=True)
class Row:
    name: str
    pattern: str
    node: str
    count: int | None
    error: str | None
    baseline: bool


def verify_paths(root: Path, profile: str = "full") -> list[Row]:
    """Get every catalog pattern on every switch it applies to and count the entries."""
    fabric = sot.load(root).fabric
    rows = []
    for node, role in sot.switch_roles(fabric, fabric["profiles"][profile]).items():
        with gnmi_client(root, node) as client:
            for spec in PATHS:
                if role not in spec.roles:
                    continue
                try:
                    kind = "CONFIG" if spec.config else "ALL"
                    found = entries(client.get([spec.pattern], type=kind), spec.pattern)
                    count, error = len(found), None
                except (DeviceError, ValueError) as e:
                    count, error = None, str(e)
                rows.append(Row(spec.name, spec.pattern, node, count, error, spec.baseline))
    return rows


def failures(rows: list[Row]) -> list[str]:
    """Errors, and baseline patterns that returned nothing."""
    return [
        f"{r.node} {r.name}: {r.error or 'no results on the baseline'}"
        for r in rows
        if r.error or (r.baseline and not r.count)
    ]


def record_gnmi(root: Path, out: Path, nodes, connect=gnmi_client) -> list[Path]:
    """Save the gNMI answer to every catalog pattern of each node's role into `out`."""
    roles = sot.switch_roles(sot.load(root).fabric)
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for node in nodes:
        with connect(root, node) as client:
            for spec in PATHS:
                if roles[node] in spec.roles:
                    kind = "CONFIG" if spec.config else "ALL"
                    updates = [list(u) for u in client.get([spec.pattern], type=kind)]
                    data = {"node": node, "pattern": spec.pattern, "updates": updates}
                    written.append(_write_json(out / f"{node}-{spec.name}.json", data))
    return written


def record(root: Path) -> list[Path]:
    """Save gNMI Get answers and JSON-RPC replies as fixtures for the unit tests."""
    written = record_gnmi(root, root / FIXTURES / "gnmi", RECORD_NODES)
    jsonrpc_dir = root / FIXTURES / "jsonrpc"
    jsonrpc_dir.mkdir(parents=True, exist_ok=True)
    node = RECORD_NODES[0]
    with jsonrpc_client(root, node) as client:
        for name, (method, params) in JSONRPC_RECORDINGS.items():
            reply = client.reply(method, params)
            request = {"jsonrpc": "2.0", "id": reply.get("id"), "method": method, "params": params}
            data = {"request": request, "response": reply}
            written.append(_write_json(jsonrpc_dir / f"{node}-{name}.json", data))
    return written


def _write_json(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    return path


@paths_app.command("verify")
def verify_cmd(
    profile: str = typer.Option("full", help="Containerlab profile that is up."),
) -> None:
    """Get every pattern on every relevant node and print path, node and number of results."""
    rows = verify_paths(Path.cwd(), profile)
    width = max(len(r.name) for r in rows)
    for r in rows:
        result = r.error if r.error else str(r.count)
        typer.echo(f"{r.name:<{width}}  {r.node:<7}  {result}")
    problems = failures(rows)
    for line in problems:
        typer.echo(f"vca-dev: {line}", err=True)
    if problems:
        raise typer.Exit(1)


@app.command("record")
def record_cmd(
    out: Annotated[
        Path | None, typer.Option(help="Write gNMI answers only, into this folder.")
    ] = None,
    nodes: Annotated[str, typer.Option(help="Comma-separated switches, with --out.")] = "",
) -> None:
    """Record gNMI and JSON-RPC answers from leaf1 and spine1 into tests/fixtures/srl-26.7.2/."""
    root = Path.cwd()
    if out is None:
        written = record(root)
    else:
        switches = sot.switch_roles(sot.load(root).fabric)
        chosen = [n for n in nodes.split(",") if n] or list(RECORD_NODES)
        unknown = [n for n in chosen if n not in switches]
        if unknown:
            raise typer.BadParameter(f"not a switch: {', '.join(unknown)}")
        written = record_gnmi(root, out.resolve(), chosen)
    for path in written:
        typer.echo(f"wrote {path.relative_to(root) if path.is_relative_to(root) else path}")


@app.command("schema")
def schema_cmd() -> None:
    """Write schemas/intent.schema.json from the intent models."""
    path = Path.cwd() / "schemas" / "intent.schema.json"
    path.write_text(intent.schema_text())
    typer.echo(f"wrote {path.relative_to(Path.cwd())}")


class ApplyError(RuntimeError):
    """apply-raw refused or failed before anything was kept."""


def load_intent(path: Path):
    return intent.parse_intent(yaml.safe_load(Path(path).read_text()))


def plan_raw(root: Path, wanted, fault: str | None) -> tuple[ChangeSet, dict[str, str]]:
    """Render, then P2 (device validate) and P3 (scope of each device's own diff)."""
    current = sot.load(root)
    changeset = services.render(wanted, current, fault)
    diffs = {}
    for device in changeset.devices():
        with jsonrpc_client(root, device) as client:
            try:
                client.validate(changeset.ops_for(device))
            except JsonRpcError as e:
                raise ApplyError(f"P2 device validation failed: {e}") from None
            diffs[device] = client.diff(changeset.ops_for(device))
    violations = scope.check_scope(wanted, diffs, current)
    if violations:
        raise ApplyError("P3 out_of_scope: " + "; ".join(violations))
    return changeset, diffs


def check_ping(root: Path, host: str, target: str) -> str:
    """Only lab hosts ping, and only addresses from fabric.yaml; returns the normalized target."""
    try:
        return Prober(sot.load(root).fabric).check(host, target)
    except ProbeError as e:
        raise ApplyError(str(e)) from None


def ping(root: Path, host: str, target: str, attempts: int = 1) -> bool:
    """At least 2 of 3 replies (C4's rule), trying up to `attempts` times a second apart."""
    prober = Prober(sot.load(root).fabric)
    for attempt in range(attempts):
        if prober.ping(host, target).received >= 2:
            return True
        if attempt + 1 < attempts:
            time.sleep(1)
    return False


def _record_service(root: Path, wanted) -> None:
    """Keep sot/services/ in step with what was confirmed on the devices."""
    current = sot.load(root)
    if wanted.type in ("l2_segment", "l3_tenant"):
        if wanted.action == "create":
            sot.save_service(root, wanted)
        else:
            sot.remove_service(root, wanted.name)
    elif wanted.type in ("port_attach", "port_detach"):
        seg = current.services[wanted.segment]
        member = {"device": wanted.device, "port": wanted.port}
        members = [m.model_dump() for m in seg.members]
        members = (
            members + [member]
            if wanted.type == "port_attach"
            else [m for m in members if m != member]
        )
        updated = intent.parse_intent(seg.model_dump(mode="json") | {"members": members})
        placement = current.placement.get(seg.name, []) + [wanted.device]
        sot.save_service(root, updated, placement=placement)


def apply_raw(
    root: Path,
    wanted,
    pings: list[tuple[str, str]] = (),
    must_fail: list[tuple[str, str]] = (),
    wait_seconds: float = 0.0,
    fault: str | None = None,
) -> str:
    """Plan, apply with commit confirmed, ping, then confirm (all pings as expected) or cancel.
    Developer tool for Phase 5 only; the agents never use it."""
    for host, target in [*pings, *must_fail]:
        check_ping(root, host, target)
    changeset, _ = plan_raw(root, wanted, fault)
    if not changeset.ops:
        raise ApplyError("the change renders no ops")

    def connect(name):
        return tx.GnmiDevice(gnmi_client(root, name, "vca-rw"))

    transaction = tx.Transaction(str(uuid.uuid7()), changeset.as_dicts(), connect, root / "run")
    transaction.apply()
    try:
        time.sleep(wait_seconds)
        good = all(ping(root, h, t, attempts=30) for h, t in pings)
        good = good and not any(ping(root, h, t) for h, t in must_fail)
    except BaseException:
        transaction.cancel_all()  # never leave a commit pending and the lock held
        raise
    if not good:
        transaction.cancel_all()
        return "ROLLED_BACK"
    transaction.confirm_all()
    _record_service(root, wanted)
    return "CONFIRMED"


def _pairs(values: list[str]) -> list[tuple[str, str]]:
    pairs = []
    for value in values:
        host, sep, target = value.partition(":")
        if not sep:
            raise typer.BadParameter(f"expected HOST:IPV4, got {value!r}")
        pairs.append((host, target))
    return pairs


@app.command("render")
def render_cmd(intent_file: Path) -> None:
    """Print the ChangeSet an intent renders to (VCA_FAULT applies, with VCA_LAB_FAULTS=1)."""
    try:
        cs = services.render(
            load_intent(intent_file), sot.load(Path.cwd()), services.fault_from_env(os.environ)
        )
    except (ValueError, OSError) as e:
        typer.echo(f"vca-dev: {e}", err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps(cs.as_dicts(), indent=1, sort_keys=True))


@app.command("apply-raw")
def apply_raw_cmd(
    intent_file: Path,
    confirm_after_seconds: float = typer.Option(0.0, help="Wait this long before the pings."),
    ping_ok: Annotated[
        list[str] | None, typer.Option("--ping", help="HOST:IPV4 that must answer.")
    ] = None,
    ping_fail: Annotated[
        list[str] | None, typer.Option("--no-ping", help="HOST:IPV4 that must not answer.")
    ] = None,
) -> None:
    """Apply an intent with commit confirmed, ping, then confirm or cancel (Phase 5 only)."""
    root = Path.cwd()
    try:
        fault = services.fault_from_env(os.environ)
        result = apply_raw(
            root, load_intent(intent_file), _pairs(ping_ok or []), _pairs(ping_fail or []),
            confirm_after_seconds, fault,
        )  # fmt: skip
    except (ApplyError, ValueError, OSError, DeviceError, tx.TxError, lock.LockedError) as e:
        typer.echo(f"vca-dev: {e}", err=True)
        raise typer.Exit(1) from None
    typer.echo(result)
    if result != "CONFIRMED":
        raise typer.Exit(1)
