"""The change agent's pure helpers: the approval timeout from the environment and intent intake."""

from pathlib import Path

import pytest
import yaml

from vca.agents.brains import BrainRefused
from vca.agents.change import executor

pytestmark = pytest.mark.unit

WEB = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / "tests/fixtures/intents/web-create.yaml").read_text()
)


@pytest.mark.parametrize(("raw", "seconds"), [(None, 300.0), ("10", 10.0), ("2.5", 2.5)])
def test_the_approval_timeout_is_300_s_unless_the_environment_says_otherwise(
    monkeypatch, raw, seconds
):
    if raw is None:
        monkeypatch.delenv("VCA_APPROVAL_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("VCA_APPROVAL_TIMEOUT", raw)
    assert executor.timeout_from_env() == seconds


@pytest.mark.parametrize("raw", ["0", "-5", "ten", "7200", "nan"])
def test_an_approval_timeout_out_of_range_stops_the_agent_with_the_rule(monkeypatch, raw):
    monkeypatch.setenv("VCA_APPROVAL_TIMEOUT", raw)
    with pytest.raises(ValueError, match="VCA_APPROVAL_TIMEOUT must be 1 to 3600 seconds"):
        executor.timeout_from_env()


def test_an_intent_keeps_what_was_sent_and_loses_the_change_id_and_requester():
    sent = WEB | {"change_id": "01a29200-0000-7000-8000-000000000001", "requested_by": "x"}
    assert executor._intent(sent) == WEB


@pytest.mark.parametrize(
    ("raw", "reason"),
    [(None, "the brain gave no intent"), (WEB | {"vlan": 9999}, "not a valid intent: .*vlan")],
)
def test_an_intent_that_does_not_validate_is_refused_with_where(raw, reason):
    with pytest.raises(BrainRefused, match=reason):
        executor._intent(raw)
