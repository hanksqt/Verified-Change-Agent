"""probe (127.0.0.1:8203, scope probe:run): pings between lab hosts with `docker exec`.

Every host and target is checked against the allow-list from sot/fabric.yaml before anything runs
(checks/probe.py). A continuous ping runs in the background, stops on its own after `duration_s`,
and is killed if it overstays; at most 4 run at once and only the newest finished runs are kept.
"""

import re
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from vca import sot
from vca.checks.probe import COUNTS, MAX_CONTINUOUS, ProbeError, Prober
from vca.mcp_servers import catalog, fabric_common
from vca.mcp_servers.fabric_common import root

server, verifier = fabric_common.make_server(
    "probe",
    "Probe",
    "Pings between lab hosts with docker exec, only for hosts and addresses in sot/fabric.yaml. "
    "Continuous pings stop on their own.",
)

MAX_RUNNING = 4
KEEP_FINISHED = 32
GRACE = 15.0  # seconds past duration_s before a run is killed
SEQ = re.compile(r"icmp_seq=(\d+)")

_run = subprocess.run
_LOCK = threading.Lock()
_PINGS = threading.BoundedSemaphore(MAX_RUNNING)  # one-shot pings each hold a docker exec

Host = Annotated[str, Field(description="The lab host that pings, h1 to h4.")]
Target = Annotated[str, Field(description="An IPv4 address of a lab host or a segment gateway.")]


def _popen(argv: list[str], **kwargs) -> subprocess.Popen:
    return subprocess.Popen(argv, **kwargs)  # noqa: S603 - argv is a list built from the allow-list


def _prober() -> Prober:
    return Prober(sot.load(root()).fabric, run=_run)


def _tool(name: str) -> dict:
    return {
        "name": name,
        "title": catalog.spec(name).title,
        "annotations": catalog.annotations(name),
    }


class PingAnswer(BaseModel):
    host: str
    target: str
    sent: int
    received: int
    ok: bool


@server.tool(**_tool("ping"))
def ping(
    host: Host,
    target: Target,
    large: Annotated[
        bool, Field(description="Send one 1472-byte ping with don't-fragment instead of three.")
    ] = False,
) -> PingAnswer:
    """Three pings from a lab host (ok at 2 replies), or one large one (ok when answered)."""
    if not _PINGS.acquire(blocking=False):
        raise ToolError(f"{MAX_RUNNING} pings are already running")
    try:
        prober = _prober()
        got = prober.ping_large(host, target) if large else prober.ping(host, target)
    except ProbeError as e:
        raise ToolError(str(e)[: fabric_common.REASON_LIMIT]) from None
    finally:
        _PINGS.release()
    return PingAnswer(host=got.host, target=got.target, sent=got.sent, received=got.received,
                      ok=got.received >= (1 if large else 2))  # fmt: skip


@dataclass
class Run:
    handle: str
    host: str
    target: str
    duration: int
    process: subprocess.Popen
    deadline: float
    done: threading.Event = field(default_factory=threading.Event)
    sent: int = 0
    received: int = 0
    final: tuple[int, int] | None = None
    output: str = ""


RUNS: dict[str, Run] = {}


def _drain(run: Run) -> None:
    """Read the one pipe to the end (a full pipe would stall ping), counting as it goes. The run
    finishes even if reading fails, so it never holds one of the four slots for good."""
    tail: deque[str] = deque(maxlen=4)
    try:
        for line in run.process.stdout:
            found = SEQ.search(line)
            if found:
                run.sent = max(run.sent, int(found[1]))
            if " bytes from " in line:
                run.received += 1
            tail.append(line)
    except OSError, ValueError:  # a broken pipe or undecodable bytes
        run.process.kill()
    finally:
        run.process.wait()
        summary = COUNTS.search("".join(tail))
        run.final = (int(summary[1]), int(summary[2])) if summary else None
        run.output = "".join(tail).strip()[-fabric_common.REASON_LIMIT :]
        run.done.set()


def _tidy() -> None:
    """Kill runs that overstay, then forget the oldest finished runs beyond KEEP_FINISHED."""
    now = time.monotonic()
    for run in RUNS.values():
        if not run.done.is_set() and now > run.deadline:
            run.process.kill()
    finished = [h for h, r in RUNS.items() if r.done.is_set()]
    for handle in finished[: max(0, len(finished) - KEEP_FINISHED)]:
        del RUNS[handle]


class RunStarted(BaseModel):
    handle: str
    host: str
    target: str
    duration_s: int


@server.tool(**_tool("continuous_ping"))
def continuous_ping(
    host: Host,
    target: Target,
    duration_s: Annotated[
        int, Field(ge=1, le=MAX_CONTINUOUS, description="How long to ping, 1 to 600 s.")
    ],
) -> RunStarted:
    """Start a background ping every 100 ms for duration_s and return its handle."""
    with _LOCK:
        _tidy()
        if sum(not r.done.is_set() for r in RUNS.values()) >= MAX_RUNNING:
            raise ToolError(f"{MAX_RUNNING} continuous pings are already running")
        try:
            argv = _prober().continuous_argv(host, target, duration_s)
        except ProbeError as e:
            raise ToolError(str(e)[: fabric_common.REASON_LIMIT]) from None
        process = _popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
        )
        run = Run(handle=uuid.uuid4().hex, host=host, target=argv[-1], duration=duration_s,
                  process=process, deadline=time.monotonic() + duration_s + GRACE)  # fmt: skip
        RUNS[run.handle] = run
        threading.Thread(target=_drain, args=(run,), daemon=True).start()
    return RunStarted(handle=run.handle, host=host, target=run.target, duration_s=duration_s)


class RunResult(BaseModel):
    handle: str
    host: str
    target: str
    running: bool
    sent: int
    received: int
    lost: int


@server.tool(**_tool("ping_result"))
def ping_result(
    handle: Annotated[str, Field(description="The handle continuous_ping returned.")],
) -> RunResult:
    """Sent, received and lost counts of a continuous ping, so far or final."""
    with _LOCK:
        _tidy()
        run = RUNS.get(handle)
    if run is None:
        raise ToolError(f"no continuous ping with handle {handle[:40]}")
    running = not run.done.is_set()
    if running:
        sent, received = run.sent, run.received
    elif run.final is None:
        raise ToolError(f"ping from {run.host} did not run: {run.output}")
    else:
        sent, received = run.final
    return RunResult(handle=handle, host=run.host, target=run.target, running=running, sent=sent,
                     received=received, lost=max(sent - received, 0))  # fmt: skip


def main() -> None:
    fabric_common.serve(server, verifier, "probe")


if __name__ == "__main__":
    main()
