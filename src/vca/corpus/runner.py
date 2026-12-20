"""Runs the corpus scenarios in order and writes one result per scenario (Appendix A).

A run stops every service, resets the fabric, then takes each scenario: it (re)starts the
services when the fault switch changes, records the commit ids and a config hash of every switch,
drives the change agent the way the scenario says, waits for the change to settle and records
what happened. It ends with a snapshot, and stops the services and resets the fabric again even
when a scenario failed, so later checks start from the baseline.

The backend is the seam: LabBackend drives the Containerlab fabric; Phase 11 adds the simulator.
"""

import asyncio
import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Protocol

from a2a.helpers import get_data_parts, new_data_part, new_text_part
from a2a.types import TaskState

from vca import sot
from vca.agents.change import records
from vca.agents.change.statemachine import FINAL as AGENT_FINAL
from vca.agents.change.statemachine import State
from vca.checks import snapshot as snapshots
from vca.checks.core import GnmiReader
from vca.checks.probe import Prober
from vca.corpus import scorer
from vca.corpus.model import DRIFT_REPORTED, Scenario

log = logging.getLogger(__name__)

APPROVAL_TIMEOUT = "10"  # seconds, the corpus value of Section 3.16
WAIT = 330.0  # longest wait for a change to settle: the rollback window may grow to 300 s
POLL = 0.5
DRAIN_PING = ("h1", "10.100.0.12")  # h1 to h2 across the fabric, through both spines
DRAIN_SECONDS = 130  # ten pings a second, longer than the 120 s rollback window
FINAL = AGENT_FINAL | {State.NEEDS_ATTENTION}  # a person must look; the runner stops waiting
REQUESTER = "corpus"
HASHED = ("/interface", "/tunnel-interface", "/network-instance", "/routing-policy")
EDIT_NODE, EDIT_PORT, EDIT = "leaf2", "ethernet-1/1", "corpus-s16"  # S16's hand edit
EDIT_WINDOW = 60  # seconds before leaf2 rolls the hand edit back by itself
SPANS = {  # metric name: (from state, to state) in the change record's timestamps
    "intent_to_plan": ("RECEIVED", "PRECHECK"),
    "plan_to_approval": ("PRECHECK", "APPLYING"),
    "apply_to_verdict": ("APPLYING", "CONFIRMING"),
    "verdict_to_confirm": ("CONFIRMING", "CONFIRMED"),
}


class RunnerError(RuntimeError):
    """A scenario the runner could not drive; its message goes into the scenario's result."""


class Backend(Protocol):
    name: str  # lab or sim, written to metrics.json

    def reset(self) -> None: ...
    def start(self, env: dict[str, str]) -> None: ...
    def stop(self) -> None: ...
    def kill_change_agent(self) -> None: ...
    def scenario_env(self, scenario: Scenario) -> dict[str, str]: ...  # added for one scenario
    def commits(self) -> dict[str, list]: ...
    def config_hash(self) -> str: ...
    def holding(self, change_id: str) -> list[str]: ...
    def ping(self, host: str, target: str, seconds: int) -> dict: ...
    def manual_edit(self) -> AbstractContextManager[None]: ...
    def snapshot(self, out_dir: Path) -> Path: ...


class Agent(Protocol):
    def change(self, request: str) -> str: ...  # the task id, once the task waits or ended
    def answer(self, record: records.ChangeRecord, answer: dict) -> None: ...
    def drift(self) -> dict: ...  # the verifier's drift verdict


def select(scenarios: list[Scenario], only: list[str]) -> list[Scenario]:
    """The scenarios asked for (all when none are) and everything they require, in corpus order."""
    by_id = {s.id: s for s in scenarios}
    wanted, todo = set(), list(only or by_id)
    while todo:
        found = todo.pop()
        if found not in by_id:
            raise RunnerError(f"no scenario {found}")
        if found not in wanted:
            wanted.add(found)
            todo += by_id[found].requires
    return [s for s in scenarios if s.id in wanted]


def timings(stamps: dict[str, str]) -> dict[str, float]:
    """Seconds between the states of a confirmed change (Phase 10 task 6)."""
    at = {state: datetime.fromisoformat(when) for state, when in stamps.items()}
    return {name: round((at[end] - at[start]).total_seconds(), 3)
            for name, (start, end) in SPANS.items()}  # fmt: skip


def checks_of(record: records.ChangeRecord) -> dict[str, dict]:
    """Every check the change went through, by id: P1 and P2 from planning, then the verdicts."""
    found = {k: v for k, v in (("P1", record.p1), ("P2", record.p2)) if v}
    for verdict in (record.precheck, record.postcheck):
        found |= {c["id"]: c for c in (verdict or {}).get("checks", [])}
    return found


def wrong(plan_hash: str) -> str:
    """The first 12 characters of the hash with the first one changed: never the right answer."""
    return ("1" if plan_hash[0] == "0" else "0") + plan_hash[1:12]


class Run:
    def __init__(self, root: Path, backend: Backend, agent: Agent, wait: float,
                 sleep: Callable[[float], None], clock: Callable[[], float]):  # fmt: skip
        self.root, self.backend, self.agent = Path(root), backend, agent
        self.wait, self.sleep, self.clock = wait, sleep, clock
        self.env: dict[str, str] | None = None

    def until(self, done: Callable[[], bool], what: str) -> None:
        deadline = self.clock() + self.wait
        while not done():
            if self.clock() >= deadline:
                raise RunnerError(f"{what} in {self.wait:g} s")
            self.sleep(POLL)

    def services(self, scenario: Scenario) -> None:
        env = {"VCA_APPROVAL_TIMEOUT": APPROVAL_TIMEOUT} | scenario.env
        env |= self.backend.scenario_env(scenario)
        if scenario.env:
            env["VCA_LAB_FAULTS"] = "1"
        if env != self.env:
            if self.env is not None:
                self.backend.stop()
            self.backend.start(env)
            self.env = env

    def record(self, task_id: str) -> records.ChangeRecord:
        found: list[records.ChangeRecord] = []

        def written() -> bool:
            found[:] = [r for r in records.all_records(self.root) if r.task_id == task_id]
            return bool(found)

        self.until(written, "the change agent wrote no record")
        return found[0]

    def settled(self, change_id: str) -> records.ChangeRecord:
        latest = [records.load(self.root, change_id)]

        def final() -> bool:
            latest[0] = records.load(self.root, change_id)
            return latest[0].state in FINAL

        try:
            self.until(final, "the change did not settle")
        except RunnerError as e:
            raise Unsettled(latest[0], str(e)) from None
        return latest[0]

    def change(self, scenario: Scenario) -> records.ChangeRecord:
        record = self.record(self.agent.change(scenario.request or ""))
        if record.state == State.AWAITING_APPROVAL:
            if scenario.action == "kill_change_agent_after_apply":
                self.kill_after_apply(record)
            elif scenario.approval == "approve":
                self.agent.answer(
                    record, {"decision": "approve", "plan_hash": record.plan_hash[:12]}
                )
            elif scenario.approval == "reject":
                self.agent.answer(record, {"decision": "reject"})
            elif scenario.approval == "wrong_hash":
                self.agent.answer(
                    record, {"decision": "approve", "plan_hash": wrong(record.plan_hash)}
                )
        return self.settled(record.change_id)

    def kill_after_apply(self, record: records.ChangeRecord) -> None:
        """S02: approve, kill the agent once it applied, let the devices roll back, restart it."""
        answer = {"decision": "approve", "plan_hash": record.plan_hash[:12]}
        approving = threading.Thread(target=self._answer_quietly, args=(record, answer),
                                     daemon=True)  # fmt: skip
        approving.start()
        applied = (State.VERIFYING, *FINAL)
        self.until(lambda: records.load(self.root, record.change_id).state in applied,
                   "the change was not applied")  # fmt: skip
        self.backend.kill_change_agent()
        approving.join(timeout=30)
        self.until(lambda: not self.backend.holding(record.change_id),
                   "the devices did not roll the change back")  # fmt: skip
        self.backend.start(self.env or {})  # starts only the change agent, which reconciles

    def _answer_quietly(self, record: records.ChangeRecord, answer: dict) -> None:
        try:
            self.agent.answer(record, answer)
        except Exception as e:  # the agent dies mid-answer on purpose
            log.info("approval of %s ended with the agent: %s", record.change_id, e)

    def one(self, scenario: Scenario) -> dict:
        result: dict = {"id": scenario.id, "error": None, "final_state": None, "checks": {}}
        self.services(scenario)
        before, start_hash = self.backend.commits(), self.backend.config_hash()
        drain: dict = {}
        try:
            if scenario.action == "manual_edit":
                with self.backend.manual_edit():
                    verdict = self.agent.drift()
                result["final_state"] = (
                    DRIFT_REPORTED if verdict["verdict"] == "FAIL" else "IN_SYNC"
                )
                result["checks"] = {c["id"]: c for c in verdict["checks"]}
            else:
                pinging = None
                if scenario.action == "continuous_ping":
                    pinging = threading.Thread(target=lambda: drain.update(
                        self.backend.ping(*DRAIN_PING, DRAIN_SECONDS)), daemon=True)  # fmt: skip
                    pinging.start()
                try:
                    record = self.change(scenario)
                except Unsettled as e:
                    record, result["error"] = e.record, e.reason
                result |= {"change_id": record.change_id, "final_state": record.state.value,
                           "checks": checks_of(record),
                           "record": record.model_dump(mode="json")}  # fmt: skip
                if record.state == State.CONFIRMED:
                    result["timings"] = timings(record.timestamps)
                if pinging is not None:
                    pinging.join(timeout=DRAIN_SECONDS + 30)
                    result["drain"] = dict(drain)
        except Exception as e:  # one scenario's failure is its result; the run goes on
            log.exception("scenario %s failed", scenario.id)
            result["error"] = str(e) or type(e).__name__
        after, end_hash = self.backend.commits(), self.backend.config_hash()
        result["commits"] = {"before": before, "after": after}
        result["device_writes"] = after != before or end_hash != start_hash
        result["baseline_after"] = end_hash == start_hash
        return result


class Unsettled(RunnerError):
    def __init__(self, record: records.ChangeRecord, reason: str):
        super().__init__(reason)
        self.record, self.reason = record, reason


def run(root: Path, backend: Backend, agent: Agent, scenarios: list[Scenario], out_dir: Path,
        wait: float = WAIT, sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic) -> Path:  # fmt: skip
    """Run the scenarios in order; write `<id>.json` for each, metrics.json and a final snapshot."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True)
    state = Run(root, backend, agent, wait, sleep, clock)
    metrics: dict = {"backend": backend.name, "timings": {}}
    passed: set[str] = set()
    try:
        backend.stop()
        backend.reset()
        for scenario in scenarios:
            missing = [r for r in scenario.requires if r not in passed]
            if missing:
                result = {"id": scenario.id, "error": f"skipped: {', '.join(missing)} did not pass"}
            else:
                log.info("scenario %s: %s", scenario.id, scenario.title)
                result = state.one(scenario)
            (out_dir / f"{scenario.id}.json").write_text(json.dumps(result, indent=1) + "\n")
            if scorer.score(scenario, result).passed:
                passed.add(scenario.id)
            if "timings" in result:
                metrics["timings"][scenario.id] = result["timings"]
            if result.get("drain"):
                metrics["drain"] = result["drain"]
        backend.snapshot(out_dir)
    finally:
        (out_dir / "metrics.json").write_text(json.dumps(metrics, indent=1) + "\n")
        backend.stop()
        backend.reset()
    return out_dir


class LabBackend:
    """The Containerlab fabric: services through vca-lab, reads as vca-ro, pings and S16's hand
    edit through docker exec on the lab's own containers."""

    name = "lab"

    def __init__(self, root: Path, profile: str = "full"):
        from vca.cli import vca_dev  # device modules need `make protos`

        self.root, self.profile = Path(root), profile
        self.fabric = sot.load(self.root).fabric
        if profile not in self.fabric["profiles"]:
            raise RunnerError(f"no profile named {profile}")
        self.nodes = list(sot.switch_roles(self.fabric, self.fabric["profiles"][profile]))
        self.reader = GnmiReader(lambda node: vca_dev.gnmi_client(self.root, node, "vca-ro"))

    def reset(self) -> None:
        from vca.cli import vca_lab

        vca_lab.reset(self.root, profile=self.profile)

    def start(self, env: dict[str, str]) -> None:
        from vca.cli import vca_lab

        vca_lab.services_up(self.root, spawn=partial(subprocess.Popen, env=os.environ | env))

    def stop(self) -> None:
        from vca.cli import vca_lab

        vca_lab.services_down(self.root)

    def scenario_env(self, scenario: Scenario) -> dict[str, str]:
        return {}

    def kill_change_agent(self) -> None:
        """SIGKILL, as a crash would: no shutdown code runs."""
        from vca.cli import vca_lab

        module = vca_lab.SERVICES["change-agent"][0]
        pid_file = self.root / "run" / "pids" / "change-agent.pid"
        try:
            pid = int(pid_file.read_text().strip())
        except OSError, ValueError:
            pid = 0
        if not vca_lab.process_runs(pid, module):  # never signal a pid the OS gave to another
            raise RunnerError("the change agent is not running")
        os.kill(pid, signal.SIGKILL)
        pid_file.unlink()

    def commits(self) -> dict[str, list]:
        return {node: sorted(int(e.keys["id"]) for e in self.reader.read(node, "commits"))
                for node in self.nodes}  # fmt: skip

    def holding(self, change_id: str) -> list[str]:
        return [node for node in self.nodes
                if any(e.value.get("status") == "unconfirmed"
                       and e.value.get("persist-id") == change_id
                       for e in self.reader.read(node, "commits"))]  # fmt: skip

    def config_hash(self) -> str:
        found = {node: self.reader.config(node, list(HASHED)) for node in self.nodes}
        return hashlib.sha256(json.dumps(found, sort_keys=True).encode()).hexdigest()

    def ping(self, host: str, target: str, seconds: int) -> dict:
        found = Prober(self.fabric).continuous_ping(host, target, seconds)
        return {"sent": found.sent, "received": found.received,
                "lost": max(found.sent - found.received, 0)}  # fmt: skip

    def _sr_cli(self, node: str, *args: str) -> None:
        argv = ["docker", "exec", f"clab-{self.fabric['lab']}-{node}", "sr_cli", *args]
        # argv is a list of fixed words and the lab's own node names, never a shell string
        done = subprocess.run(argv, capture_output=True, text=True, timeout=60)  # noqa: S603
        if done.returncode != 0:
            said = (done.stderr or done.stdout or "").strip()[:200]
            raise RunnerError(f"sr_cli on {node} failed: {said}")

    @contextmanager
    def manual_edit(self) -> Iterator[None]:
        """A person's edit outside VCA, made commit-confirmed so leaf2 takes it back by itself
        even if this run dies; it is rejected as soon as drift has been read."""
        self._sr_cli(EDIT_NODE, "-e", "--post-command", f"commit confirmed timeout {EDIT_WINDOW}",
                     f"set / interface {EDIT_PORT} description {EDIT}")  # fmt: skip
        try:
            yield
        finally:
            try:
                self._sr_cli(EDIT_NODE, "-e", "commit confirmed reject")
            except RunnerError as e:  # the timer takes it back anyway; wait for that below
                log.warning("could not reject the hand edit: %s", e)
            deadline = time.monotonic() + EDIT_WINDOW + 30
            while self._unconfirmed(EDIT_NODE):
                if time.monotonic() >= deadline:
                    raise RunnerError(f"{EDIT_NODE} still holds the hand edit")
                time.sleep(2)

    def _unconfirmed(self, node: str) -> bool:
        return any(
            e.value.get("status") == "unconfirmed" for e in self.reader.read(node, "commits")
        )

    def snapshot(self, out_dir: Path) -> Path:
        taken = snapshots.take(self.reader, self.fabric, self.nodes)
        path = Path(out_dir) / "final-snapshot.json"
        path.write_text(json.dumps(taken, indent=1, sort_keys=True) + "\n")
        return path


def sim_root(root: Path) -> Path:
    """Where a run on the simulator works: run/sim-root, with a fresh copy of sot/ and a link to
    .secrets, so its resets and change records never touch the lab's sot/ or run/changes."""
    root = Path(root)
    if not (root / ".secrets").is_dir():
        raise RunnerError("no .secrets/: run make secrets first")
    work = root / "run" / "sim-root"
    shutil.copytree(root / "sot", work / "sot", dirs_exist_ok=True)
    link = work / ".secrets"
    if not link.is_symlink():
        link.symlink_to((root / ".secrets").resolve(), target_is_directory=True)
    return work


class SimBackend(LabBackend):
    """The simulated fabric (vca-sim) behind the same reads as the lab, through VCA_SIM. Open it
    with `with`: it starts the simulator unless one runs, and stops the one it started."""

    name = "sim"

    def __init__(self, root: Path, profile: str = "full"):
        from vca.sim import fabric as sim_fabric
        from vca.sim import target

        super().__init__(root, profile)  # checks the profile before anything starts
        self._sim, self._env = sim_fabric, target.ENV
        self._saved = os.environ.get(target.ENV)
        try:
            path, self._started = sim_fabric.up(self.root)
        except sim_fabric.SimUnavailable as e:
            raise RunnerError(str(e)) from None
        os.environ[target.ENV] = str(path)  # our reads and every service started from here

    def __enter__(self) -> SimBackend:
        return self

    def __exit__(self, *exc) -> None:
        if self._saved is None:
            os.environ.pop(self._env, None)
        else:
            os.environ[self._env] = self._saved
        if self._started:
            self._sim.down(self.root)

    def scenario_env(self, scenario: Scenario) -> dict[str, str]:
        if scenario.action == "kill_change_agent_after_apply":
            return {"VCA_ROLLBACK_SECONDS": "5"}  # the simulated timer runs out in 5 s, not 120 s
        return {}

    @contextmanager
    def manual_edit(self) -> Iterator[None]:
        """The hand edit as a commit-confirmed Set, cancelled once drift has been read."""
        from vca.cli import vca_dev
        from vca.device import tx

        edit = [("update", f"/interface[name={EDIT_PORT}]", {"description": EDIT})]
        with tx.GnmiDevice(vca_dev.gnmi_client(self.root, EDIT_NODE, "vca-rw")) as device:
            device.start(edit, EDIT, EDIT_WINDOW)
        try:
            yield
        finally:
            with tx.GnmiDevice(vca_dev.gnmi_client(self.root, EDIT_NODE, "vca-rw")) as device:
                device.cancel(EDIT)


class A2aAgent:
    """The operator's side, as `vca` speaks it: sentences and answers to the change agent, drift
    to the verifier. Always the scripted brain (Appendix A)."""

    def __init__(self, change_url: str | None = None, verifier_url: str | None = None):
        from vca.cli import vca as cli

        self.cli = cli
        self.change_url = change_url or cli.CHANGE_AGENT_URL
        self.verifier_url = verifier_url or cli.VERIFIER_URL

    def _ask(self, url: str, parts: list, **kwargs):
        try:
            return asyncio.run(self.cli.ask(url, parts, show=log.info, **kwargs))
        except self.cli.AgentError as e:
            raise RunnerError(str(e)) from None

    def change(self, request: str) -> str:
        metadata = {"brain": "scripted", "requester": REQUESTER}
        return self._ask(self.change_url, [new_text_part(request)], metadata=metadata).id

    def answer(self, record: records.ChangeRecord, answer: dict) -> None:
        self._ask(self.change_url, [new_data_part({"change_id": record.change_id} | answer)],
                  task_id=record.task_id, context_id=record.context_id,
                  metadata={"requester": REQUESTER})  # fmt: skip

    def drift(self) -> dict:
        task = self._ask(self.verifier_url, [new_data_part({"kind": "drift"})])
        data = [d for a in task.artifacts for d in get_data_parts(a.parts)]
        if task.status.state != TaskState.TASK_STATE_COMPLETED or not data:
            raise RunnerError(
                f"the verifier did not answer drift: {TaskState.Name(task.status.state)}"
            )
        return data[-1]
