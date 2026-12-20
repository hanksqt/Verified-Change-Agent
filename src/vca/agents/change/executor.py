"""The change agent's A2A executor (Sections 3.11 and 3.13): one task per change.

A new task runs the brain, fabric-rw plan_change and the verifier's pre-check, then waits in
INPUT_REQUIRED with the plan. The answer must quote the plan hash; only then does the agent mint
the approval token, apply, ask for the post-check and confirm or cancel. Every step is a move of
the change record, so a crash leaves a record that `startup` settles before the next task.

The brain only turns text into an intent and writes words. It never holds a write tool: the
write calls below are made by this code, after the approval.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import uuid
from pathlib import Path

from a2a.helpers import get_data_parts, get_text_parts, new_data_part, new_task, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import Message, Role, TaskState, TaskStatus
from google.protobuf.json_format import MessageToDict
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import ValidationError

from vca import intent as intents
from vca import plans, sot
from vca.agents import mcp_client
from vca.agents.brains import Brain, BrainRefused
from vca.agents.brains.claude import READ_ONLY, ClaudeBrain
from vca.agents.brains.scripted import ScriptedBrain
from vca.agents.change import records
from vca.agents.change.clients import VERIFIER_URL, Verifier, VerifierError
from vca.agents.change.records import ChangeRecord
from vca.agents.change.statemachine import State
from vca.checks.postcheck import kind as post_kind
from vca.device.lock import _now
from vca.mcp_servers import auth

log = logging.getLogger(__name__)
PROPAGATOR = TraceContextTextMapPropagator()
TRACER = TracerProvider().get_tracer("vca.change")
CLIENT_ID = "change-agent"
WRITE_TIMEOUT = 60.0  # fabric-rw calls write devices (Section 3.16: apply 60 s)
IN_FLIGHT = (State.APPLYING, State.VERIFYING, State.CONFIRMING)
BRAINS = ("scripted", "claude")
REQUESTER = re.compile(r"[A-Za-z0-9._@-]{1,64}")
REASON_LIMIT = 500
REQUEST_LIMIT = 1000  # the longest documented sentence is under 300; the Claude brain is paid


def timeout_from_env() -> float:
    """VCA_APPROVAL_TIMEOUT seconds (the corpus sets 10), else Section 3.16's 300."""
    raw = os.environ.get("VCA_APPROVAL_TIMEOUT", "300")
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not 0 < value <= 3600:
        raise ValueError(f"VCA_APPROVAL_TIMEOUT must be 1 to 3600 seconds, got {raw!r}")
    return value


def _metadata(message: Message | None) -> dict:
    return MessageToDict(message.metadata) if message and message.HasField("metadata") else {}


def _failed(verdict: dict) -> str:
    bad = [c for c in verdict["checks"] if c.get("status") == "fail"]
    return f"{bad[0]['id']} {bad[0]['summary']}" if bad else verdict["verdict"]


def _intent(raw: object) -> dict:
    """The brain's (or sender's) intent, validated; the change id and requester are the agent's."""
    if not isinstance(raw, dict):
        raise BrainRefused("the brain gave no intent")
    try:
        wanted = intents.parse_intent(
            {k: v for k, v in raw.items() if k not in ("change_id", "requested_by")}
        )
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        raise BrainRefused(f"not a valid intent: {where}: {first['msg']}") from None
    return wanted.model_dump(mode="json", exclude_unset=True)


def _say(updater: TaskUpdater, text: str) -> Message:
    return updater.new_agent_message([new_text_part(text)])


class ChangeExecutor(AgentExecutor):
    def __init__(
        self,
        root: Path,
        urls: dict[str, str] | None = None,
        verifier_url: str | None = None,
        approval_timeout: float | None = None,
    ):
        self.root, self.urls = Path(root), urls
        self.store = InMemoryTaskStore()
        self.verifier = Verifier(verifier_url or VERIFIER_URL)
        self.timeout = timeout_from_env() if approval_timeout is None else approval_timeout
        self.locks: dict[str, asyncio.Lock] = {}
        self.active: set[str] = set()  # changes an execute call is working on right now
        self.timers: dict[str, asyncio.Task] = {}
        self.traces: dict[str, dict[str, str]] = {}  # change id to its trace context

    # A2A entry points

    async def execute(self, context: RequestContext, event_queue) -> None:
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        try:
            if context.current_task is None:
                await event_queue.enqueue_event(
                    new_task(
                        context.task_id,
                        context.context_id,
                        TaskState.TASK_STATE_SUBMITTED,
                        history=[context.message] if context.message else [],
                    )
                )
                await self._new(context, updater)
            else:
                await self._answer(context, updater)
        except Exception:  # details stay in the log; a record in flight is settled at startup
            log.exception("the change agent failed on task %s", context.task_id)
            with contextlib.suppress(Exception):
                await updater.failed(_say(updater, "the change agent failed; see its log"))

    async def cancel(self, context: RequestContext, event_queue) -> None:
        raise NotImplementedError("a change ends by reject, expiry or rollback, never by cancel")

    async def startup(self) -> None:
        """Before the first task: settle every change a stopped agent left unfinished."""
        for record in records.all_records(self.root):
            if record.state == State.AWAITING_APPROVAL:
                records.move(
                    self.root,
                    record,
                    State.EXPIRED,
                    reason="the change agent restarted before an answer; plan it again",
                )
            elif record.state in (State.RECEIVED, State.PLANNING, State.PRECHECK):
                records.move(
                    self.root,
                    record,
                    State.REJECTED,
                    reason="the change agent "
                    "restarted before the plan was approved; nothing was written",
                )
        await self._reconcile()

    # A new task: plan, pre-check, ask

    async def _new(self, context: RequestContext, updater: TaskUpdater) -> None:
        message, meta = context.message, _metadata(context.message)
        data = get_data_parts(message.parts) if message else []
        text = " ".join(get_text_parts(message.parts)).strip() if message else ""
        if data == [{"kind": "status"}] and not text:
            await self._status(updater)
            return
        brain, requester = meta.get("brain", "scripted"), meta.get("requester", "operator")
        problem = None
        if bool(text) == bool(data) or len(data) > 1:
            problem = "send one text part (a sentence) or one data part (an intent)"
        elif len(text) > REQUEST_LIMIT:
            problem = f"a request is at most {REQUEST_LIMIT} characters"
        elif brain not in BRAINS:
            problem = f"no brain named {str(brain)[:20]!r}: use scripted or claude"
        elif not isinstance(requester, str) or not REQUESTER.fullmatch(requester):
            problem = "requester must be 1 to 64 letters, digits or . _ @ -"
        if problem:
            await updater.reject(_say(updater, problem))
            return
        await self._reconcile()
        change_id = str(uuid.uuid7())
        headers = context.call_context.state.get("headers", {}) if context.call_context else {}
        with TRACER.start_as_current_span("change", context=PROPAGATOR.extract(headers)) as span:
            carrier: dict[str, str] = {}
            PROPAGATOR.inject(carrier)
            self.traces[change_id] = carrier
            record = records.new(
                self.root,
                change_id=change_id,
                task_id=context.task_id,
                context_id=context.context_id,
                requester=requester,
                request=text or json.dumps(data[0], sort_keys=True),
                brain=brain if text else "none",
                trace_id=format(span.get_span_context().trace_id, "032x"),
            )
            self.active.add(change_id)
            try:
                await updater.start_work(_say(updater, f"change {change_id} received"))
                await self._plan(record, updater, text, data[0] if data else None, carrier)
            finally:
                self.active.discard(change_id)

    async def _plan(
        self,
        record: ChangeRecord,
        updater: TaskUpdater,
        text: str,
        given: object,
        carrier: dict[str, str],
    ) -> None:
        try:
            async with self._fabric(carrier) as fab:
                try:
                    brain = await self._brain(record.brain, fab)
                    intent = _intent(given if given is not None else await brain.intent(text))
                except BrainRefused as e:
                    await self._reject(updater, record, str(e))
                    return
                record = await self._move(updater, record, State.PLANNING, intent=intent)
                plan = await fab.acall(
                    "fabric-rw", "plan_change", {"intent": intent, "change_id": record.change_id}
                )
                stored = plans.load(self.root, record.change_id)
                found = {
                    "changeset": stored.ops,
                    "p1": plan["p1"],
                    "p2": plan["p2"],
                    "diffs": plan["diffs"],
                    "plan_hash": plan["plan_hash"],
                }
                if reason := self._unplannable(plan, stored):
                    await self._reject(updater, record, reason, **found)
                    return
                record = await self._move(updater, record, State.PRECHECK, **found)
                ref = f"run/changes/{record.change_id}/plan.json"
                try:
                    verdict = await self.verifier.ask(
                        {
                            "kind": "precheck",
                            "change_id": record.change_id,
                            "intent": intent,
                            "changeset_ref": ref,
                            "plan_hash": record.plan_hash,
                        },
                        carrier,
                    )
                except VerifierError as e:
                    await self._reject(updater, record, f"pre-check could not run: {e}")
                    return
                if verdict["verdict"] != "PASS":
                    await self._reject(
                        updater, record, f"pre-check failed: {_failed(verdict)}", precheck=verdict
                    )
                    return
                summary = await brain.summary(intent, plan)
                record = records.move(
                    self.root, record, State.AWAITING_APPROVAL, precheck=verdict, summary=summary
                )
        except (mcp_client.McpError, plans.PlanError) as e:  # nothing reached a device
            await self._reject(
                updater, records.load(self.root, record.change_id), f"planning failed: {e}"
            )
            return
        shown = record.plan_hash[:12]
        ask = {
            "change_id": record.change_id,
            "plan_hash": record.plan_hash,
            "summary": record.summary,
            "device_diffs": record.diffs,
        }
        words = (
            f"{record.summary}\nApprove: vca approve {record.change_id} {shown}\n"
            f"Reject: vca reject {record.change_id}"
        )
        await updater.requires_input(
            updater.new_agent_message([new_data_part(ask), new_text_part(words)])
        )
        self.timers[record.change_id] = asyncio.create_task(
            self._expire(record.change_id, self.timeout)
        )

    @staticmethod
    def _unplannable(plan: dict, stored: plans.Plan) -> str:
        if plan["p1"]["status"] != "pass":
            return (
                f"P1 failed: {', '.join(plan['p1'].get('reasons') or []) or plan['p1']['summary']}"
            )
        if plan["p2"]["status"] != "pass":
            return f"P2 failed: {plan['p2']['summary']}"
        if not stored.ops:
            return "nothing to change: the fabric already matches this intent"
        return ""

    # The answer: approve with the hash, or reject

    async def _answer(self, context: RequestContext, updater: TaskUpdater) -> None:
        if context.current_task.status.state != TaskState.TASK_STATE_INPUT_REQUIRED:
            log.info(
                "task %s is %s; the message changes nothing",
                context.task_id,
                TaskState.Name(context.current_task.status.state),
            )
            return
        mine = [r for r in records.all_records(self.root) if r.task_id == context.task_id]
        if not mine:
            await updater.failed(_say(updater, "this task has no change record"))
            return
        change_id = mine[0].change_id
        data = get_data_parts(context.message.parts) if context.message else []
        answer = data[0] if len(data) == 1 and isinstance(data[0], dict) else {}
        async with self._lock(change_id):
            record = records.load(self.root, change_id)
            if record.state != State.AWAITING_APPROVAL:
                if record.state == State.EXPIRED:
                    await updater.cancel(_say(updater, f"change {change_id} EXPIRED"))
                return
            if problem := self._unanswerable(answer, record):
                await updater.requires_input(_say(updater, f"{problem}; nothing was applied"))
                return
            requester = _metadata(context.message).get("requester", "operator")
            valid = isinstance(requester, str) and REQUESTER.fullmatch(requester)
            who = requester if valid else "operator"
            approval = {
                "who": who,
                "when": _now(),
                "decision": answer["decision"],
                "plan_hash": record.plan_hash,
            }
            self._disarm(change_id)
            if answer["decision"] == "reject":
                moved = records.move(
                    self.root,
                    record,
                    State.REJECTED,
                    approval=approval,
                    reason=f"{who} rejected the plan",
                )
                await self._finish(updater, updater.reject, moved, f"change {change_id} REJECTED")
                return
            self.active.add(change_id)
            try:
                await self._apply(record, updater, approval)
            finally:
                self.active.discard(change_id)

    @staticmethod
    def _unanswerable(answer: dict, record: ChangeRecord) -> str:
        decision, quoted = answer.get("decision"), answer.get("plan_hash")
        if decision not in ("approve", "reject"):
            return "send {decision: approve or reject, change_id, plan_hash}"
        if answer.get("change_id") != record.change_id:
            return f"this task plans change {record.change_id}"
        if decision == "approve" and quoted not in (record.plan_hash[:12], record.plan_hash):
            return f"plan hash {str(quoted)[:64]!r} does not match this change's plan"
        return ""

    async def _apply(self, record: ChangeRecord, updater: TaskUpdater, approval: dict) -> None:
        carrier = self.traces.get(record.change_id, {})
        with TRACER.start_as_current_span("change.approved", context=PROPAGATOR.extract(carrier)):
            inner: dict[str, str] = {}
            PROPAGATOR.inject(inner)
            try:
                key = (self.root / ".secrets" / "approval_key").read_text().strip()
            except FileNotFoundError:
                key = ""
            if not key:
                await self._reject(
                    updater, record, "no approval key: run make secrets", approval=approval
                )
                return
            token = auth.sign(key, record.change_id, record.plan_hash)
            record = await self._move(updater, record, State.APPLYING, approval=approval)
            try:
                async with self._fabric(inner) as fab:
                    await self._write(record, updater, fab, token, inner)
            except mcp_client.McpError as e:  # the sessions did not open: nothing was sent
                await self._rollback(
                    updater, records.load(self.root, record.change_id), None, f"apply failed: {e}"
                )

    async def _write(
        self,
        record: ChangeRecord,
        updater: TaskUpdater,
        fab: mcp_client.Fabric,
        token: str,
        carrier: dict[str, str],
    ) -> None:
        change_id = record.change_id
        try:
            applied = await fab.acall(
                "fabric-rw", "apply_change", {"change_id": change_id, "approval_token": token}
            )
        except mcp_client.McpError as e:
            await self._rollback(updater, record, fab, f"apply failed: {e}")
            return
        record = await self._move(updater, record, State.VERIFYING, apply=applied)
        wanted = intents.parse_intent(record.intent)
        try:
            verdict = await self.verifier.ask(
                {
                    "kind": "postcheck",
                    "change_id": change_id,
                    "baseline_snapshot_id": record.precheck["baseline_snapshot_id"],
                    "expectations": post_kind(wanted),
                },
                carrier,
            )
        except VerifierError as e:
            await self._rollback(updater, record, fab, f"post-check could not run: {e}")
            return
        if verdict["verdict"] != "PASS":
            await self._rollback(
                updater, record, fab, f"post-check failed: {_failed(verdict)}", postcheck=verdict
            )
            return
        record = await self._move(updater, record, State.CONFIRMING, postcheck=verdict)
        try:
            state = (await fab.acall("fabric-rw", "confirm_change", {"change_id": change_id}))[
                "state"
            ]
        except mcp_client.McpError as e:
            state = self._written(change_id)  # the confirm may have landed before the error
            if state != "CONFIRMED":
                await self._rollback(updater, record, fab, f"confirm failed: {e}")
                return
        if state != "CONFIRMED":
            await self._rollback(updater, record, fab, f"confirm ended {state}")
            return
        await self._confirmed(updater, record)

    async def _confirmed(self, updater: TaskUpdater | None, record: ChangeRecord) -> None:
        try:
            sot.record_change(self.root, intents.parse_intent(record.intent))
        except (sot.SotError, OSError, KeyError) as e:
            moved = records.move(
                self.root,
                record,
                State.NEEDS_ATTENTION,
                reason=(f"confirmed on the devices, but sot/services was not updated: {e}")[
                    :REASON_LIMIT
                ],
            )
            if updater:
                await self._finish(updater, updater.failed, moved, moved.reason)
            return
        moved = records.move(self.root, record, State.CONFIRMED)
        if updater:
            await self._finish(
                updater, updater.complete, moved, f"change {record.change_id} CONFIRMED"
            )

    async def _rollback(
        self,
        updater: TaskUpdater,
        record: ChangeRecord,
        fab: mcp_client.Fabric | None,
        reason: str,
        **fields,
    ) -> None:
        record = records.move(
            self.root, record, State.ROLLING_BACK, reason=reason[:REASON_LIMIT], **fields
        )
        end, detail = await self._cancel(fab, record.change_id)
        words = await self._explain(record, fab)
        moved = records.move(
            self.root,
            record,
            end,
            explanation=words,
            reason=f"{reason}; {detail}"[:REASON_LIMIT] if detail else record.reason,
        )
        await self._finish(
            updater, updater.failed, moved, f"change {record.change_id} {end}: {words}"
        )

    async def _cancel(self, fab: mcp_client.Fabric | None, change_id: str) -> tuple[State, str]:
        """Cancel what fabric-rw still holds; its apply.json says how the write side ended."""
        state = self._written(change_id)
        if state is None:
            return State.ROLLED_BACK, "nothing was written to a device"
        if state in ("APPLYING", "VERIFYING") and fab is not None:
            try:
                state = (await fab.acall("fabric-rw", "cancel_change", {"change_id": change_id}))[
                    "state"
                ]
            except mcp_client.McpError as e:
                log.warning("cancel of %s failed: %s", change_id, e)
                state = self._written(change_id)
        if state in ("ROLLED_BACK", "ROLLED_BACK_BY_DEVICE"):
            return State.ROLLED_BACK, ""
        return State.NEEDS_ATTENTION, (
            f"fabric-rw holds it as {state}; commits not confirmed roll back when the window ends"
        )

    def _written(self, change_id: str) -> str | None:
        """fabric-rw's state for the change (apply.json), or None when it never applied it."""
        path = plans.change_dir(self.root, change_id) / "apply.json"
        try:
            return str(json.loads(path.read_text()).get("state"))
        except FileNotFoundError:
            return None
        except ValueError:
            return "unreadable"

    async def _explain(self, record: ChangeRecord, fab: mcp_client.Fabric | None) -> str:
        brain: Brain = ScriptedBrain(self.root)
        if record.brain == "claude" and fab is not None:
            with contextlib.suppress(BrainRefused, mcp_client.McpError):
                brain = await self._brain("claude", fab)
        return await brain.explain(record.model_dump(mode="json"))

    # Expiry, status, restarts

    async def _expire(self, change_id: str, after: float) -> None:
        try:
            await asyncio.sleep(after)
            async with self._lock(change_id):
                record = records.load(self.root, change_id)
                if record.state != State.AWAITING_APPROVAL:
                    return
                moved = records.move(
                    self.root, record, State.EXPIRED, reason=f"no answer in {after:g} s"
                )
                await self._cancel_task(moved)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("expiring change %s failed", change_id)
        finally:
            if self.timers.get(change_id) is asyncio.current_task():
                del self.timers[change_id]

    def _disarm(self, change_id: str) -> None:
        timer = self.timers.pop(change_id, None)
        if timer is not None:
            timer.cancel()

    async def _cancel_task(self, record: ChangeRecord) -> None:
        """a2a has no EXPIRED state: the waiting task becomes CANCELED with the reason."""
        call = ServerCallContext()
        task = await self.store.get(record.task_id, call)
        if task is None or task.status.state != TaskState.TASK_STATE_INPUT_REQUIRED:
            return
        note = Message(
            role=Role.ROLE_AGENT,
            message_id=str(uuid.uuid4()),
            task_id=task.id,
            context_id=task.context_id,
            parts=[new_text_part(f"change {record.change_id} EXPIRED: {record.reason}")],
        )
        task.status.CopyFrom(TaskStatus(state=TaskState.TASK_STATE_CANCELED, message=note))
        await self.store.save(task, call)

    async def _status(self, updater: TaskUpdater) -> None:
        try:
            services = sorted(sot.load(self.root).services)
        except sot.SotError as e:
            await updater.failed(_say(updater, str(e)[:REASON_LIMIT]))
            return
        changes = [
            {
                "change_id": r.change_id,
                "state": r.state,
                "request": r.request,
                "updated": max(r.timestamps.values()),
            }
            for r in records.all_records(self.root)[-20:]
        ]
        await updater.add_artifact(
            [new_data_part({"changes": changes, "services": services})], name="status"
        )
        await updater.complete()

    async def _reconcile(self) -> None:
        """Settle changes in APPLYING, VERIFYING or CONFIRMING that no task here is working on."""
        for found in records.all_records(self.root):
            if found.state not in IN_FLIGHT or found.change_id in self.active:
                continue
            async with self._lock(found.change_id):  # another task may be settling it too
                record = records.load(self.root, found.change_id)
                if record.state not in IN_FLIGHT or record.change_id in self.active:
                    continue
                try:
                    async with self._fabric({}) as fab:
                        await self._settle(record, fab)
                except (mcp_client.McpError, records.RecordError) as e:
                    log.warning("change %s stays %s for now: %s", record.change_id, record.state, e)

    async def _settle(self, record: ChangeRecord, fab: mcp_client.Fabric) -> None:
        change_id, written = record.change_id, self._written(record.change_id)
        if written in ("APPLYING", "VERIFYING"):  # fabric-rw still holds it: ask the devices
            devices = sorted({op["device"] for op in record.changeset})
            pending = False
            for device in devices:
                found = await fab.acall("fabric-ro", "pending_commits", {"device": device})
                pending |= any(c.get("persist_id") == change_id for c in found["pending"])
            if pending:
                end, detail = await self._cancel(fab, change_id)
                record = records.move(
                    self.root,
                    record,
                    State.ROLLING_BACK,
                    reason="a commit was still pending at restart",
                )
                records.move(
                    self.root, record, end, reason=f"{record.reason}; {detail}".rstrip("; ")
                )
                return
            diff = await fab.acall("fabric-ro", "diff_changeset", {"change_id": change_id})
            with contextlib.suppress(mcp_client.McpError):  # lets fabric-rw drop its lock
                await fab.acall("fabric-rw", "cancel_change", {"change_id": change_id})
            if len(diff["differences"]) == len(record.changeset):
                records.move(
                    self.root,
                    record,
                    State.ROLLED_BACK_BY_DEVICE,
                    reason=(
                        "no pending commit at restart and the running config is back to before"
                    ),
                )
            else:
                records.move(
                    self.root,
                    record,
                    State.NEEDS_ATTENTION,
                    reason=(
                        "no pending commit at restart, but the running config holds part of "
                        "the change"
                    ),
                )
            return
        if written == "CONFIRMED" and record.state == State.CONFIRMING:
            await self._confirmed(None, record)
            return
        if written in (None, "ROLLED_BACK", "ROLLED_BACK_BY_DEVICE"):
            end = State.ROLLED_BACK_BY_DEVICE if written == "ROLLED_BACK_BY_DEVICE" else None
            if end:
                records.move(self.root, record, end, reason="fabric-rw found it rolled back")
                return
            record = records.move(
                self.root,
                record,
                State.ROLLING_BACK,
                reason="the agent stopped before the change finished",
            )
            records.move(
                self.root,
                record,
                State.ROLLED_BACK,
                reason=(
                    f"{record.reason}; "
                    + ("nothing was written" if written is None else "fabric-rw rolled it back")
                ),
            )
            return
        records.move(
            self.root,
            record,
            State.NEEDS_ATTENTION,
            reason=f"after a restart fabric-rw holds it as {written}",
        )

    # Helpers

    def _lock(self, change_id: str) -> asyncio.Lock:
        return self.locks.setdefault(change_id, asyncio.Lock())

    def _fabric(self, carrier: dict[str, str]) -> mcp_client.Fabric:
        found = mcp_client.clients(self.root, CLIENT_ID, ["fabric-ro"], carrier, self.urls)
        found |= mcp_client.clients(
            self.root, CLIENT_ID, ["fabric-rw"], carrier, self.urls, timeout=WRITE_TIMEOUT
        )
        return mcp_client.Fabric(found, timeout=WRITE_TIMEOUT)

    async def _brain(self, name: str, fab: mcp_client.Fabric) -> Brain:
        if name != "claude":
            return ScriptedBrain(self.root)
        tools = [
            {
                "name": t.name,
                "description": t.description or t.title or t.name,
                "input_schema": t.input_schema,
            }
            for t in await fab.tools("fabric-ro")
            if t.name in READ_ONLY
        ]

        async def lookup(tool: str, arguments: dict) -> dict:
            return await fab.acall("fabric-ro", tool, arguments)

        return ClaudeBrain.from_root(self.root, tools, lookup)

    async def _move(
        self, updater: TaskUpdater, record: ChangeRecord, to: State, **fields
    ) -> ChangeRecord:
        moved = records.move(self.root, record, to, **fields)
        await updater.update_status(TaskState.TASK_STATE_WORKING, message=_say(updater, str(to)))
        return moved

    async def _reject(
        self, updater: TaskUpdater, record: ChangeRecord, reason: str, **fields
    ) -> None:
        moved = records.move(
            self.root, record, State.REJECTED, reason=reason[:REASON_LIMIT], **fields
        )
        await self._finish(updater, updater.reject, moved, reason)

    async def _finish(self, updater: TaskUpdater, end, record: ChangeRecord, text: str) -> None:
        """The record as the task's artifact, then the final state with one line of text."""
        await updater.add_artifact(
            [new_data_part(record.model_dump(mode="json")), new_text_part(text[:REASON_LIMIT])],
            name="change-record",
        )
        await end(_say(updater, text[:REASON_LIMIT]))
