"""vca: the operator CLI. `vca change`, `approve` and `reject` talk to the change agent over A2A
(Section 3.13); `show` and `list` read its records; `verify` runs the pre- or post-checks on their
own (Section 3.10).

Reads go over gNMI as vca-ro. The device diffs P3 checks come over JSON-RPC as vca-rw, because
vca-ro may not run diff (decision 30); a diff changes nothing on the switch.
"""

import asyncio
import getpass
import json
import uuid
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import httpx
import typer
import yaml
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_data_parts, get_text_parts, new_data_part, new_text_part
from a2a.types import GetTaskRequest, Message, Role, SendMessageRequest, Task, TaskState
from a2a.utils.errors import A2AError
from pydantic import ValidationError

from vca import intent, sot
from vca.agents.change import records
from vca.agents.change.app import URL as CHANGE_AGENT_URL
from vca.agents.change.clients import VERIFIER_URL
from vca.agents.change.statemachine import FINAL, State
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


# The change agent's commands

TIMEOUT = 300.0  # an approval runs apply (60 s), the post-check (up to 45 s polling) and confirm
ERROR_LIMIT = 300
RequesterOption = Annotated[
    str | None, typer.Option(help="Who asks or answers; default the login name.")
]


class AgentError(Exception):
    """The agent could not be reached, or refused the message before it made a task."""


class BrainName(StrEnum):
    scripted = "scripted"
    claude = "claude"


async def ask(
    url: str,
    parts: list,
    *,
    task_id: str = "",
    context_id: str = "",
    metadata: dict | None = None,
    show: Callable[[str], object],
    timeout: float = TIMEOUT,
) -> Task:
    """Send one message and stream the agent's status lines to `show`; return the task after."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as http:
            client = await create_client(url, ClientConfig(httpx_client=http, streaming=True))
            try:
                message = Message(
                    role=Role.ROLE_USER,
                    message_id=str(uuid.uuid4()),
                    parts=parts,
                    task_id=task_id,
                    context_id=context_id,
                )
                message.metadata.update(metadata or {})
                found = task_id
                async for response in client.send_message(SendMessageRequest(message=message)):
                    kind = response.WhichOneof("payload")
                    if kind == "task":
                        found, status = response.task.id, response.task.status
                    elif kind == "status_update":
                        status = response.status_update.status
                    else:
                        continue
                    for text in get_text_parts(status.message.parts):
                        show(text)
                return await client.get_task(GetTaskRequest(id=found))
            finally:
                await client.close()
    except (A2AError, httpx.HTTPError) as e:
        said = str(e) or type(e).__name__
        raise AgentError(f"{url}: {said}"[:ERROR_LIMIT]) from None


def _call(url: str, parts: list, **kwargs) -> Task:
    try:
        return asyncio.run(ask(url, parts, show=typer.echo, timeout=TIMEOUT, **kwargs))
    except AgentError as e:
        typer.echo(f"vca: {e}", err=True)
        raise typer.Exit(1) from None


def _record(change_id: str) -> records.ChangeRecord:
    try:
        return records.load(Path.cwd(), change_id)
    except ValueError as e:  # RecordError, or PlanError for an id that is not a UUIDv7
        typer.echo(f"vca: {e}", err=True)
        raise typer.Exit(1) from None


def _artifact(found: Task) -> dict:
    data = [d for artifact in found.artifacts for d in get_data_parts(artifact.parts)]
    if not data or not isinstance(data[-1], dict):
        typer.echo("vca: the agent sent no result", err=True)
        raise typer.Exit(1)
    return data[-1]


def _answer(change_id: str, answer: dict, requester: str | None, wanted: State) -> None:
    record = _record(change_id)
    if record.state != State.AWAITING_APPROVAL:
        typer.echo(
            f"vca: change {change_id} is {record.state}, not waiting for an answer", err=True
        )
        raise typer.Exit(1)
    _call(
        CHANGE_AGENT_URL,
        [new_data_part({"change_id": change_id} | answer)],
        task_id=record.task_id,
        context_id=record.context_id,
        metadata={"requester": requester or getpass.getuser()},
    )
    if _record(change_id).state != wanted:
        raise typer.Exit(1)


@app.command("change")
def change_cmd(
    request: Annotated[str, typer.Argument(help="The change in words (Appendix A.3).")],
    brain: Annotated[BrainName, typer.Option(help="Who reads the words.")] = BrainName.scripted,
    requester: RequesterOption = None,
) -> None:
    """Plan a change; it waits for vca approve with its plan hash, or vca reject."""
    found = _call(
        CHANGE_AGENT_URL,
        [new_text_part(request)],
        metadata={"brain": brain.value, "requester": requester or getpass.getuser()},
    )
    if found.status.state not in (
        TaskState.TASK_STATE_INPUT_REQUIRED,
        TaskState.TASK_STATE_COMPLETED,
    ):
        raise typer.Exit(1)


@app.command("approve")
def approve_cmd(
    change_id: Annotated[str, typer.Argument(help="The change waiting for an answer.")],
    plan_hash: Annotated[str, typer.Argument(help="The plan hash shown: 12 hex or all 64.")],
    requester: RequesterOption = None,
) -> None:
    """Approve the plan with its hash; exits 0 only when the change ends CONFIRMED."""
    _answer(change_id, {"decision": "approve", "plan_hash": plan_hash}, requester, State.CONFIRMED)


@app.command("reject")
def reject_cmd(
    change_id: Annotated[str, typer.Argument(help="The change waiting for an answer.")],
    requester: RequesterOption = None,
) -> None:
    """Reject the plan; nothing is written."""
    _answer(change_id, {"decision": "reject"}, requester, State.REJECTED)


@app.command("status")
def status_cmd() -> None:
    """Ask the change agent for the changes not finished yet and the services in sot/."""
    found = _artifact(_call(CHANGE_AGENT_URL, [new_data_part({"kind": "status"})]))
    open_changes = [c for c in found.get("changes", []) if c.get("state") not in FINAL]
    for c in open_changes:
        typer.echo(f"{c['change_id']}  {c['state']}  {c['request']}")
    if not open_changes:
        typer.echo("no change in progress")
    typer.echo(f"services: {', '.join(found.get('services', [])) or 'none'}")


@app.command("show")
def show_cmd(
    change_id: Annotated[str, typer.Argument(help="The change's id.")],
    as_json: Annotated[bool, typer.Option("--json", help="Print the whole record.")] = False,
) -> None:
    """One change: its state, plan hash, summary and why it ended as it did."""
    record = _record(change_id)
    if as_json:
        typer.echo(record.model_dump_json(indent=1))
        return
    for line in show_lines(record):
        typer.echo(line)


def show_lines(record: records.ChangeRecord) -> list[str]:
    """What `vca show` prints for one change (also drawn in the README's demo image)."""
    lines = [
        ("change", record.change_id),
        ("state", record.state),
        ("request", record.request),
        ("requester", record.requester),
        ("brain", record.brain),
        ("plan hash", record.plan_hash or "-"),
        ("summary", record.summary),
        ("reason", record.reason),
        ("explanation", record.explanation),
        ("trace id", record.trace_id),
    ]
    found = [f"{name:<10} {value}" for name, value in lines if value]
    # One UTC ISO format for every stamp, so string order is time order. Two moves in the same
    # millisecond fall back on State's order: every allowed move goes to a later member.
    order = list(State)
    timeline = sorted(record.timestamps.items(), key=lambda i: (str(i[1]), order.index(i[0])))
    return found + [f"  {when}  {state}" for state, when in timeline]


@app.command("list")
def list_cmd() -> None:
    """Every change under run/changes, oldest first."""
    found = records.all_records(Path.cwd())
    if not found:
        typer.echo("no changes yet")
    for r in found:
        typer.echo(f"{r.change_id}  {r.state:<22} {max(r.timestamps.values())}  {r.request[:60]}")


@app.command("drift")
def drift_cmd() -> None:
    """Ask the verifier whether a switch differs from the source of truth; exits 1 if one does."""
    found = _call(VERIFIER_URL, [new_data_part({"kind": "drift"})])
    if found.status.state != TaskState.TASK_STATE_COMPLETED:
        raise typer.Exit(1)
    verdict = _artifact(found)
    for check in verdict.get("checks", []):
        typer.echo(f"{check['id']}  {str(check['status']).upper()}  {check['summary']}")
    if verdict.get("verdict") != "PASS":
        raise typer.Exit(1)
