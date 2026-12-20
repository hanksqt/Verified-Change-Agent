import subprocess
from pathlib import Path

import pytest

from vca import sot
from vca.checks.probe import PingResult, ProbeError, Prober, allow_list

REPO = Path(__file__).resolve().parents[2]
PINGS = REPO / "tests" / "fixtures" / "ping"  # recorded from clab-vca-h1 (iputils ping)
FABRIC = sot.load(REPO).fabric
PING3 = ["ping", "-c", "3", "-W", "1", "10.100.0.12"]


class Runner:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.argv, self.answer = [], (stdout, returncode, stderr)

    def __call__(self, argv, **kwargs):
        self.argv.append(argv)
        stdout, code, stderr = self.answer
        return subprocess.CompletedProcess(argv, code, stdout, stderr)


def recorded(name, code=0):
    return Runner((PINGS / f"{name}.txt").read_text(), code)


def test_the_allow_list_is_the_lab_hosts_and_the_addresses_in_fabric_yaml():
    hosts, targets = allow_list(FABRIC)
    assert hosts == {"h1", "h2", "h3", "h4"}
    assert targets == {
        "10.100.0.11", "10.100.0.12", "10.200.0.13", "10.200.0.14", "10.100.0.1", "10.200.0.1",
    }  # fmt: skip


@pytest.mark.parametrize(
    ("probe", "args", "fixture", "argv_tail", "want"),
    [
        ("ping", ("h1", "10.100.0.12"), "ok", PING3, (3, 3)),
        ("ping", ("h1", "10.100.0.12"), "no-reply", PING3, (3, 0)),
        ("ping_large", ("h1", "10.100.0.12"), "large-ok",
         ["ping", "-c", "1", "-W", "1", "-M", "do", "-s", "1472", "10.100.0.12"], (1, 1)),
        ("continuous_ping", ("h1", "10.100.0.12", 2), "continuous",
         ["ping", "-i", "0.1", "-O", "-W", "1", "-w", "2", "10.100.0.12"], (10, 10)),
    ],
)  # fmt: skip
def test_each_probe_runs_exactly_this_command_and_counts_replies(
    probe, args, fixture, argv_tail, want
):
    run = recorded(fixture, 0 if want[1] else 1)
    result = getattr(Prober(FABRIC, run), probe)(*args)
    assert run.argv == [["docker", "exec", "clab-vca-h1", *argv_tail]]
    assert result == PingResult(host="h1", target="10.100.0.12", sent=want[0], received=want[1])


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("h9", "10.100.0.12"), "h9 is not a lab host"),
        (("leaf1", "10.100.0.12"), "leaf1 is not a lab host"),
        (("h1", "10.0.0.1"), "10.0.0.1 is not in the probe allow-list"),
        (("h1", "10.100.0.12; rm -r /"), "not an IPv4 address"),
        (("h1", "h2"), "not an IPv4 address"),
    ],
)
def test_a_host_or_target_outside_the_allow_list_is_refused_before_anything_runs(args, message):
    run = recorded("ok")
    with pytest.raises(ProbeError, match=message):
        Prober(FABRIC, run).ping(*args)
    assert run.argv == []


@pytest.mark.parametrize("seconds", [0, 601, 2.5, True])
def test_a_continuous_ping_takes_1_to_600_whole_seconds(seconds):  # Section 3.12
    run = recorded("continuous")
    with pytest.raises(ProbeError, match="1 to 600"):
        Prober(FABRIC, run).continuous_ping("h1", "10.100.0.12", seconds)
    assert run.argv == []


def test_a_docker_failure_is_an_error_not_zero_replies():
    run = Runner("", 1, "Error response from daemon: No such container: clab-vca-h1\n")
    with pytest.raises(ProbeError, match="No such container"):
        Prober(FABRIC, run).ping("h1", "10.100.0.12")


def test_a_ping_that_hangs_is_an_error_not_a_crash():
    def hang(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    with pytest.raises(ProbeError, match="ping from h1 to 10.100.0.12 timed out after 15 s"):
        Prober(FABRIC, run=hang).ping("h1", "10.100.0.12")


def test_the_continuous_argv_is_checked_before_it_is_built():
    prober = Prober(FABRIC, recorded("continuous"))
    assert prober.continuous_argv("h1", "10.100.0.12", 600) == [
        "docker", "exec", "clab-vca-h1", "ping", "-i", "0.1", "-O", "-W", "1", "-w", "600",
        "10.100.0.12",
    ]  # fmt: skip
    with pytest.raises(ProbeError, match="not in the probe allow-list"):
        prober.continuous_argv("h1", "10.0.0.1", 5)
