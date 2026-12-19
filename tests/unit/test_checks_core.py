import pytest
from pydantic import ValidationError

from vca import paths
from vca.checks.core import CheckResult, GnmiReader, poll, safe
from vca.device.gnmi import NotFoundError, UnavailableError


class Clock:
    def __init__(self):
        self.t, self.sleeps = 0.0, []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


def result(status):
    return CheckResult(id="C3", status=status, summary=status, evidence={})


def test_poll_returns_the_first_pass_and_counts_attempts():
    answers, clock = iter(["fail", "fail", "pass", "fail"]), Clock()
    got = poll(lambda: result(next(answers)), clock=clock.now, sleep=clock.sleep)
    assert (got.status, got.evidence["attempts"], clock.sleeps) == ("pass", 3, [2.0, 2.0])


def test_poll_returns_the_last_fail_when_the_budget_ends_and_never_sleeps_past_it():
    clock, tried_at = Clock(), []

    def check():
        tried_at.append(clock.t)
        return result("fail")

    got = poll(check, interval=2.0, budget=5.0, clock=clock.now, sleep=clock.sleep)
    assert (got.status, got.evidence["attempts"]) == ("fail", 4)
    assert (tried_at, clock.sleeps) == ([0.0, 2.0, 4.0, 5.0], [2.0, 2.0, 1.0])


def test_a_skip_ends_polling_like_a_pass():
    clock = Clock()
    assert poll(lambda: result("skip"), clock=clock.now, sleep=clock.sleep).status == "skip"
    assert clock.sleeps == []


def test_safe_turns_a_device_error_into_a_fail_with_the_error_as_evidence():
    def unreachable():
        raise UnavailableError("clab-vca-leaf3:57400: connection refused")

    assert safe("C2", unreachable) == CheckResult(
        id="C2",
        status="fail",
        summary="C2 could not read the fabric: clab-vca-leaf3:57400: connection refused",
        evidence={"error": "clab-vca-leaf3:57400: connection refused"},
    )


def test_a_status_other_than_pass_fail_or_skip_is_refused():
    with pytest.raises(ValidationError):
        result("maybe")


class FakeClient:
    def __init__(self, node, calls, missing=()):
        self.node, self.calls, self.missing = node, calls, missing

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def close(self):
        return None

    def get(self, patterns, type="ALL"):
        self.calls.append((self.node, patterns[0], type))
        if patterns[0] in self.missing:
            raise NotFoundError("path not found")
        return [(patterns[0], {"admin-state": "enable"})]


def test_the_gnmi_reader_takes_catalog_names_only_and_reads_config_ones_as_config():
    calls = []
    reader = GnmiReader(lambda node: FakeClient(node, calls))
    reader.read("leaf1", "ni_config")
    reader.read("spine1", "commits")
    assert calls == [
        ("leaf1", paths.by_name("ni_config").pattern, "CONFIG"),
        ("spine1", paths.by_name("commits").pattern, "ALL"),
    ]
    with pytest.raises(KeyError):
        reader.read("leaf1", "/system/aaa/authentication")


def test_the_gnmi_reader_reads_given_config_paths_and_a_missing_one_is_empty():
    calls = []
    sub = "/interface[name=ethernet-1/1]/subinterface[index=100]"
    gone = "/network-instance[name=mac-web]"
    reader = GnmiReader(lambda node: FakeClient(node, calls, missing=(gone,)))
    assert reader.config("leaf1", [sub, gone]) == {
        sub: [[sub, {"admin-state": "enable"}]],
        gone: [],
    }
    assert {t for _, _, t in calls} == {"CONFIG"}
