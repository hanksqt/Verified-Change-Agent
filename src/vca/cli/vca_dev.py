"""vca-dev: developer tools against the running lab. Run from the repo root.

Device clients read passwords from .secrets/ and verify TLS with the lab CA; nothing here prints a
credential.
"""

import json
from dataclasses import dataclass
from pathlib import Path

import typer

from vca import sot
from vca.device.gnmi import DeviceError, GnmiClient
from vca.device.jsonrpc import JsonRpcClient
from vca.device.values import entries
from vca.paths import PATHS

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
                    count, error = len(entries(client.get([spec.pattern]), spec.pattern)), None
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


def record(root: Path) -> list[Path]:
    """Save gNMI Get answers and JSON-RPC replies as fixtures for the unit tests."""
    fabric = sot.load(root).fabric
    roles = sot.switch_roles(fabric)
    written = []
    gnmi_dir, jsonrpc_dir = root / FIXTURES / "gnmi", root / FIXTURES / "jsonrpc"
    gnmi_dir.mkdir(parents=True, exist_ok=True)
    jsonrpc_dir.mkdir(parents=True, exist_ok=True)
    for node in RECORD_NODES:
        with gnmi_client(root, node) as client:
            for spec in PATHS:
                if roles[node] in spec.roles:
                    updates = [list(u) for u in client.get([spec.pattern])]
                    data = {"node": node, "pattern": spec.pattern, "updates": updates}
                    written.append(_write_json(gnmi_dir / f"{node}-{spec.name}.json", data))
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
def record_cmd() -> None:
    """Record gNMI and JSON-RPC answers from leaf1 and spine1 into tests/fixtures/srl-26.7.2/."""
    for path in record(Path.cwd()):
        typer.echo(f"wrote {path.relative_to(Path.cwd())}")
