"""Section 3.11 as a table: every pair of states is either an allowed move or refused."""

import itertools

import pytest

from vca.agents.change import statemachine as sm

pytestmark = pytest.mark.unit

# From the 3.11 "Leaves to" column, plus the moves Phase 9 rules on: a sentence the brain refuses
# ends in RECEIVED, and reconciliation after a crash settles APPLYING, VERIFYING and CONFIRMING.
ALLOWED = {
    ("RECEIVED", "PLANNING"),
    ("RECEIVED", "REJECTED"),
    ("PLANNING", "PRECHECK"),
    ("PLANNING", "REJECTED"),
    ("PRECHECK", "AWAITING_APPROVAL"),
    ("PRECHECK", "REJECTED"),
    ("AWAITING_APPROVAL", "APPLYING"),
    ("AWAITING_APPROVAL", "REJECTED"),
    ("AWAITING_APPROVAL", "EXPIRED"),
    ("APPLYING", "VERIFYING"),
    ("APPLYING", "ROLLING_BACK"),
    ("APPLYING", "ROLLED_BACK_BY_DEVICE"),
    ("APPLYING", "NEEDS_ATTENTION"),
    ("VERIFYING", "CONFIRMING"),
    ("VERIFYING", "ROLLING_BACK"),
    ("VERIFYING", "ROLLED_BACK_BY_DEVICE"),
    ("VERIFYING", "NEEDS_ATTENTION"),
    ("CONFIRMING", "CONFIRMED"),
    ("CONFIRMING", "ROLLING_BACK"),
    ("CONFIRMING", "ROLLED_BACK_BY_DEVICE"),
    ("CONFIRMING", "NEEDS_ATTENTION"),
    ("ROLLING_BACK", "ROLLED_BACK"),
    ("ROLLING_BACK", "NEEDS_ATTENTION"),
}
FINAL = {
    "CONFIRMED",
    "ROLLED_BACK",
    "ROLLED_BACK_BY_DEVICE",
    "REJECTED",
    "EXPIRED",
    "NEEDS_ATTENTION",
}
NAMES = ["RECEIVED", "PLANNING", "PRECHECK", "AWAITING_APPROVAL", "APPLYING", "VERIFYING",
         "CONFIRMING", "ROLLING_BACK", *sorted(FINAL)]  # fmt: skip


def test_the_states_are_those_of_section_3_11():
    assert sorted(s.value for s in sm.State) == sorted(NAMES)
    assert {s.value for s in sm.FINAL} == FINAL


@pytest.mark.parametrize(("frm", "to"), sorted(ALLOWED))
def test_an_allowed_move_passes(frm, to):
    sm.check(sm.State(frm), sm.State(to))


@pytest.mark.parametrize(
    ("frm", "to"), [p for p in itertools.product(NAMES, NAMES) if p not in ALLOWED]
)
def test_every_other_move_is_refused(frm, to):
    with pytest.raises(sm.TransitionError, match=f"{frm} cannot move to {to}"):
        sm.check(sm.State(frm), sm.State(to))


def test_a_final_state_leads_nowhere():
    assert all(not sm.TRANSITIONS[s] for s in sm.FINAL)
