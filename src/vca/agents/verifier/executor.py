"""The verifier's A2A executor: one data part in, one verdict artifact out (Section 3.13).

A request that does not fit its contract ends REJECTED before any MCP call. A fabric-ro or probe
server that cannot be reached ends the task FAILED. Otherwise the task COMPLETES with the verdict,
PASS or FAIL, and a one-line summary. Each request is one span, continuing the caller's
`traceparent`, and that trace context goes into every MCP call.
"""

import asyncio
import logging
import os
from pathlib import Path

from a2a.helpers import get_data_parts, new_data_part, new_task, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.tasks import TaskUpdater
from a2a.types import TaskState
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from vca import sot
from vca.agents import mcp_client
from vca.agents.verifier import checks, fabric

log = logging.getLogger(__name__)
PROPAGATOR = TraceContextTextMapPropagator()
TRACER = TracerProvider().get_tracer("vca.verifier")


def summary(verdict: checks.Verdict) -> str:
    failed = [c for c in verdict.checks if c.status == "fail"]
    if not failed:
        return f"PASS: {', '.join(c.id for c in verdict.checks if c.status == 'pass')} passed"
    return f"FAIL: {failed[0].id} {failed[0].summary}"[:300]


def request_of(context: RequestContext) -> checks.Request:
    data = get_data_parts(context.message.parts) if context.message else []
    if len(data) != 1:
        raise checks.RequestError(f"send exactly one data part, got {len(data)}")
    return checks.parse_request(data[0])


class VerifierExecutor(AgentExecutor):
    def __init__(self, root: Path, urls: dict[str, str] | None = None, profile: str | None = None):
        self.root, self.urls = Path(root), urls
        self.profile = profile or os.environ.get("VCA_PROFILE", "full")

    async def execute(self, context: RequestContext, event_queue) -> None:
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task(
                    context.task_id,
                    context.context_id,
                    TaskState.TASK_STATE_SUBMITTED,
                    history=[context.message] if context.message else [],
                )  # fmt: skip
            )
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)

        async def say(end, text: str) -> None:
            await end(updater.new_agent_message([new_text_part(text)]))

        try:
            req = request_of(context)
        except checks.RequestError as e:
            await say(updater.reject, str(e))
            return
        await updater.start_work()
        headers = context.call_context.state.get("headers", {}) if context.call_context else {}
        with TRACER.start_as_current_span(f"verifier.{req.kind}",
                                          context=PROPAGATOR.extract(headers)) as span:  # fmt: skip
            carrier: dict[str, str] = {}
            PROPAGATOR.inject(carrier)
            try:
                verdict = await self.run(req, carrier)
            except checks.RequestError as e:
                await say(updater.reject, str(e))
                return
            except (mcp_client.McpError, sot.SotError) as e:
                await say(updater.failed, str(e)[:300])
                return
            except Exception:  # details stay in the log; the caller gets no internals
                log.exception("verifier %s for %s failed", req.kind, getattr(req, "change_id", "-"))
                await say(updater.failed, f"the verifier failed on {req.kind}; see its log")
                return
        verdict.evidence["trace_id"] = format(span.get_span_context().trace_id, "032x")
        await updater.add_artifact(
            [new_data_part(verdict.model_dump(mode="json")), new_text_part(summary(verdict))],
            name="verdict",
        )
        await updater.complete()

    async def run(self, req, headers: dict[str, str]) -> checks.Verdict:
        current = sot.load(self.root)
        servers = ["fabric-ro", "probe"] if req.kind == "postcheck" else ["fabric-ro"]
        clients = mcp_client.clients(self.root, fabric.CLIENT_ID, servers, headers, self.urls)
        async with mcp_client.Fabric(clients) as fab:
            if req.kind == "drift":
                return checks.drift(await fab.acall("fabric-ro", "find_drift",
                                                    {"profile": self.profile}))  # fmt: skip
            reader = fabric.McpReader(fab.call)
            if req.kind == "precheck":
                profiles = current.fabric["profiles"]
                if self.profile not in profiles:
                    raise mcp_client.McpError(f"no profile named {self.profile}")
                nodes = list(sot.switch_roles(current.fabric, profiles[self.profile]))
                return await asyncio.to_thread(
                    checks.precheck, req, self.root, current, reader, nodes
                )
            return await asyncio.to_thread(
                checks.postcheck, req, self.root, current, reader, fabric.McpProber(fab.call),
                fab.call,
            )  # fmt: skip

    async def cancel(self, context: RequestContext, event_queue) -> None:
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.cancel()
