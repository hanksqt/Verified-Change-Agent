"""vca: the operator CLI. `vca verify` runs the pre- or post-checks on their own (Section 3.10).

Reads go over gNMI as vca-ro. The device diffs P3 checks come over JSON-RPC as vca-rw, because
vca-ro may not run diff (decision 30); a diff changes nothing on the switch.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer
import yaml
from pydantic import ValidationError

from vca import intent, sot
from vca.changeset import ChangeSet
from vca.checks import postcheck, precheck, snapshot
from vca.checks.core import CheckResult, GnmiReader, Reader
from vca.checks.probe import Prober
from vca.cli import vca_dev
from vca.device.gnmi import DeviceError
from vca.device.jsonrpc import JsonRpcError
from vca.render import services

app = typer.Typer(no_args_is_help=True, add_completion=False)
verify_app = typer.Typer(no_args_is_help=True, help="Run the pre- or post-checks on their own.")
app.add_typer(verify_app, name="verify")


def lab_reader(root: Path) -> Reader:
    return GnmiReader(lambda node: vca_dev.gnmi_client(root, node))


def prober(fabric: dict) -> Prober:
    return Prober(fabric)


def device_diffs(root: Path, changeset: ChangeSet) -> dict[str, str]:
    diffs = {}
    for device in changeset.devices():
        with vca_dev.jsonrpc_client(root, device) as client:
            diffs[device] = client.diff(changeset.ops_for(device))
    return diffs


def table(results: list[CheckResult]) -> str:
    return "\n".join(f"{r.id}  {r.status.upper()}  {r.summary}" for r in results)


def _read_intent(path: Path) -> dict:
    try:
        raw = yaml.safe_load(Path(path).read_text())
    except (OSError, yaml.YAMLError) as e:
        raise ValueError(f"cannot read {path}: {e}") from None
    if not isinstance(raw, dict):
        raise ValueError(f"{path} does not hold an intent")
    return raw


def _nodes(fabric: dict, profile: str) -> list[str]:
    if profile not in fabric["profiles"]:
        raise ValueError(f"no profile named {profile}")
    return list(sot.switch_roles(fabric, fabric["profiles"][profile]))


def latest_change(run_dir: Path) -> str:
    """The newest change under run/changes: UUIDv7 names sort by time."""
    found = sorted(p.name for p in (run_dir / "changes").glob("*") if p.is_dir())
    if not found:
        raise ValueError(f"no change under {run_dir / 'changes'}; pass --change-id")
    return found[-1]


def pre(root: Path, path: Path, profile: str) -> list[CheckResult]:
    raw = _read_intent(path)
    current = sot.load(root)
    nodes = _nodes(current.fabric, profile)
    diffs, refused = None, None
    try:
        changeset = services.render(intent.parse_intent(raw), current)
    except ValidationError, services.RenderError:
        pass  # P1 says why
    else:
        try:
            diffs = device_diffs(root, changeset)
        except (DeviceError, JsonRpcError, OSError) as e:
            summary = f"P3 could not read the device diffs: {e}"
            refused = CheckResult(
                id="P3", status="fail", summary=summary, evidence={"error": str(e)}
            )
    results = precheck.run_pre(raw, current, diffs, lab_reader(root), root / "run", nodes)
    return [refused if refused and r.id == "P3" else r for r in results]


def post(root: Path, path: Path, baseline: Path, change_id: str | None) -> list[CheckResult]:
    change_id = intent.check_change_id(change_id or latest_change(root / "run"))
    current = sot.load(root)
    base = snapshot.load(baseline, current.fabric)
    before = snapshot.sot_before(base, current)
    wanted = intent.parse_intent(_read_intent(path))
    changeset = services.render(wanted, before)
    nodes = list(base["devices"])
    return postcheck.run_post(
        wanted, changeset, before, lab_reader(root), prober(current.fabric), base, change_id, nodes
    )


def _report(run: Callable[[], list[CheckResult]], as_json: bool) -> None:
    try:
        results = run()
    except (ValueError, OSError) as e:  # SotError, SnapshotError, ValidationError, RenderError
        typer.echo(f"vca: {e}", err=True)
        raise typer.Exit(1) from None
    if as_json:
        typer.echo(json.dumps([r.model_dump(mode="json") for r in results], indent=1))
    else:
        typer.echo(table(results))
    if any(r.status == "fail" for r in results):
        raise typer.Exit(1)


@verify_app.command("pre")
def pre_cmd(
    intent_file: Annotated[Path, typer.Argument(help="The intent YAML.")],
    profile: Annotated[str, typer.Option(help="Containerlab profile that is up.")] = "full",
    as_json: Annotated[bool, typer.Option("--json", help="Print results as JSON.")] = False,
) -> None:
    """P1, P3, P4 and P5; P5 writes the baseline snapshot under run/snapshots/."""
    _report(lambda: pre(Path.cwd(), intent_file, profile), as_json)


@verify_app.command("post")
def post_cmd(
    intent_file: Annotated[Path, typer.Argument(help="The intent YAML.")],
    baseline: Annotated[Path, typer.Option(help="The snapshot P5 wrote before the change.")],
    change_id: Annotated[
        str | None, typer.Option(help="The change's id; default the newest under run/changes.")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print results as JSON.")] = False,
) -> None:
    """C1 to C7 against the baseline snapshot, on the switches the snapshot holds."""
    _report(lambda: post(Path.cwd(), intent_file, baseline, change_id), as_json)
