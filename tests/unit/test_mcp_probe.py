import asyncio
import subprocess
import threading
import time
from pathlib import Path

import pytest
from mcp import Client

from vca.mcp_servers import probe

REPO = Path(__file__).resolve().parents[2]
PINGS = REPO / "tests" / "fixtures" / "ping"  # recorded from clab-vca-h1 (iputils ping)
CONTINUOUS = (PINGS / "continuous.txt").read_text().splitlines(keepends=True)


class Process:
    """Stands in for `docker exec ... ping`: yields recorded lines, holding at `hold` until the
    gate opens."""

    def __init__(self, argv, lines, hold=None, gate=None):
        self.argv, self.lines, self.hold, self.gate = argv, lines, hold, gate
        self.killed, self.returncode = False, None
        self.stdout = self._lines()

    def _lines(self):
        for i, line in enumerate(self.lines):
            if i == self.hold:
                self.gate.wait(5)
            yield line

    def wait(self, timeout=None):
        self.returncode = 0
        return 0

    def kill(self):
        self.killed = True
        if self.gate:
            self.gate.set()


class Popen:
    def __init__(self, lines=CONTINUOUS, hold=None):
        self.lines, self.hold, self.started, self.gate = lines, hold, [], threading.Event()

    def __call__(self, argv, **kwargs):
        assert kwargs["stderr"] is subprocess.STDOUT  # one pipe, drained by one thread
        process = Process(argv, self.lines, self.hold, self.gate)
        self.started.append(process)
        return process


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.chdir(REPO)
    monkeypatch.setattr(probe, "RUNS", {})
    fake = Popen()
    monkeypatch.setattr(probe, "_popen", fake)
    yield fake
    fake.gate.set()


def call(name, **args):
    async def run():
        async with Client(probe.server, read_timeout_seconds=30) as client:
            return await client.call_tool(name, args)

    return asyncio.run(run())


def ok(name, **args):
    result = call(name, **args)
    assert not result.is_error, result.content[0].text
    return result.structured_content


def refused(name, **args) -> str:
    result = call(name, **args)
    assert result.is_error
    return result.content[0].text


def finished(handle, seconds=5):
    deadline = time.monotonic() + seconds
    while (result := ok("ping_result", handle=handle))["running"]:
        assert time.monotonic() < deadline, "the run did not finish"
        time.sleep(0.01)
    return result


def test_ping_counts_replies_from_the_recorded_output(monkeypatch):
    out = (PINGS / "ok.txt").read_text()
    monkeypatch.setattr(
        probe, "_run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, out, "")
    )
    monkeypatch.chdir(REPO)
    assert ok("ping", host="h1", target="10.100.0.12") == {
        "host": "h1", "target": "10.100.0.12", "sent": 3, "received": 3, "ok": True,
    }  # fmt: skip


@pytest.mark.parametrize(
    ("host", "target", "reason"),
    [("wan1", "10.100.0.12", "wan1 is not a lab host"),
     ("h1", "10.0.0.1", "not in the probe allow-list"),
     ("h1", "10.100.0.12; id", "not an IPv4 address")],
)  # fmt: skip
def test_probes_outside_the_allow_list_are_refused_before_anything_runs(lab, host, target, reason):
    assert reason in refused("ping", host=host, target=target)
    assert reason in refused("continuous_ping", host=host, target=target, duration_s=5)
    assert lab.started == []


def test_a_finished_continuous_ping_reports_the_summary_counts(lab):
    started = ok("continuous_ping", host="h1", target="10.100.0.12", duration_s=30)
    assert lab.started[0].argv == [
        "docker", "exec", "clab-vca-h1", "ping", "-i", "0.1", "-O", "-W", "1", "-w", "30",
        "10.100.0.12",
    ]  # fmt: skip
    result = finished(started["handle"])
    assert (result["sent"], result["received"], result["lost"]) == (10, 10, 0)


def test_a_running_continuous_ping_reports_counts_so_far(lab, monkeypatch):
    lost = ["no answer yet for icmp_seq=3\n", "no answer yet for icmp_seq=4\n"]
    lines = [*CONTINUOUS[:3], *lost, "wait\n"]
    fake = Popen(lines, hold=5)
    monkeypatch.setattr(probe, "_popen", fake)
    handle = ok("continuous_ping", host="h1", target="10.100.0.12", duration_s=60)["handle"]
    deadline = time.monotonic() + 5
    while (now := ok("ping_result", handle=handle))["sent"] < 4:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert (now["running"], now["sent"], now["received"], now["lost"]) == (True, 4, 2, 2)
    fake.gate.set()


def test_a_fifth_run_is_refused_while_four_are_running(lab, monkeypatch):
    fake = Popen(hold=1)
    monkeypatch.setattr(probe, "_popen", fake)
    for _ in range(4):
        ok("continuous_ping", host="h1", target="10.100.0.12", duration_s=60)
    assert "4 continuous pings are already running" in refused(
        "continuous_ping", host="h2", target="10.100.0.11", duration_s=60
    )
    assert len(fake.started) == 4
    fake.gate.set()


@pytest.mark.parametrize("seconds", [0, 601])
def test_a_duration_outside_1_to_600_seconds_is_refused(lab, seconds):
    assert call("continuous_ping", host="h1", target="10.100.0.12", duration_s=seconds).is_error
    assert lab.started == []


def test_a_run_past_its_deadline_is_killed(lab, monkeypatch):
    fake = Popen(hold=1)
    monkeypatch.setattr(probe, "_popen", fake)
    monkeypatch.setattr(probe, "GRACE", -61.0)  # the 60 s run is already 1 s late
    handle = ok("continuous_ping", host="h1", target="10.100.0.12", duration_s=60)["handle"]
    ok("ping_result", handle=handle)
    assert fake.started[0].killed


def test_finished_runs_beyond_the_bound_are_dropped_oldest_first(lab, monkeypatch):
    monkeypatch.setattr(probe, "KEEP_FINISHED", 2)
    handles = []
    for _ in range(3):
        handles.append(
            ok("continuous_ping", host="h1", target="10.100.0.12", duration_s=1)["handle"]
        )
        finished(handles[-1])
    ok("continuous_ping", host="h1", target="10.100.0.12", duration_s=1)
    assert "no continuous ping with handle" in refused("ping_result", handle=handles[0])
    assert ok("ping_result", handle=handles[2])["running"] is False


def test_a_ping_that_never_ran_is_a_tool_error_with_its_output(lab, monkeypatch):
    fake = Popen(["Error response from daemon: container clab-vca-h1 is not running\n"])
    monkeypatch.setattr(probe, "_popen", fake)
    handle = ok("continuous_ping", host="h1", target="10.100.0.12", duration_s=5)["handle"]
    deadline = time.monotonic() + 5
    while not (result := call("ping_result", handle=handle)).is_error:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert "did not run" in result.content[0].text and "is not running" in result.content[0].text


def test_pings_beyond_four_at_once_are_refused(monkeypatch):
    gate, entered = threading.Event(), []

    def slow(argv, **kw):
        entered.append(argv)
        gate.wait(5)
        return subprocess.CompletedProcess(argv, 0, (PINGS / "ok.txt").read_text(), "")

    monkeypatch.chdir(REPO)
    monkeypatch.setattr(probe, "_run", slow)
    workers = [threading.Thread(target=call, args=("ping",), kwargs={"host": "h1",
               "target": "10.100.0.12"}) for _ in range(4)]  # fmt: skip
    for w in workers:
        w.start()
    deadline = time.monotonic() + 5
    while len(entered) < 4:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert "4 pings are already running" in refused("ping", host="h2", target="10.100.0.11")
    gate.set()
    for w in workers:
        w.join(5)
    assert ok("ping", host="h1", target="10.100.0.12")["received"] == 3


def test_a_run_whose_output_cannot_be_read_still_finishes(lab, monkeypatch):
    class Broken(Process):
        def _lines(self):
            yield CONTINUOUS[0]
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    def spawn(argv, **kwargs):
        assert kwargs.get("errors") == "replace"
        return Broken(argv, [])

    monkeypatch.setattr(probe, "_popen", spawn)
    handle = ok("continuous_ping", host="h1", target="10.100.0.12", duration_s=5)["handle"]
    deadline = time.monotonic() + 5
    while not (result := call("ping_result", handle=handle)).is_error:
        assert time.monotonic() < deadline, "the run never finished"
        time.sleep(0.01)
    assert "did not run" in result.content[0].text


def test_a_large_ping_sends_one_1472_byte_packet_with_dont_fragment(monkeypatch):
    ran = []

    def fake(argv, **kw):
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 0, (PINGS / "large-ok.txt").read_text(), "")

    monkeypatch.setattr(probe, "_run", fake)
    monkeypatch.chdir(REPO)
    assert ok("ping", host="h1", target="10.100.0.12", large=True) == {
        "host": "h1", "target": "10.100.0.12", "sent": 1, "received": 1, "ok": True,
    }  # fmt: skip
    assert ran[0][-10:] == ["ping", "-c", "1", "-W", "1", "-M", "do", "-s", "1472", "10.100.0.12"]
