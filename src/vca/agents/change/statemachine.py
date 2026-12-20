"""The change states of Section 3.11 and the only moves between them.

Every write to a change record goes through `check`, so a record can never jump a step (for
example from AWAITING_APPROVAL straight to CONFIRMED) whatever the executor does.
"""

from enum import StrEnum


class State(StrEnum):
    RECEIVED = "RECEIVED"
    PLANNING = "PLANNING"
    PRECHECK = "PRECHECK"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPLYING = "APPLYING"
    VERIFYING = "VERIFYING"
    CONFIRMING = "CONFIRMING"
    ROLLING_BACK = "ROLLING_BACK"
    CONFIRMED = "CONFIRMED"
    ROLLED_BACK = "ROLLED_BACK"
    ROLLED_BACK_BY_DEVICE = "ROLLED_BACK_BY_DEVICE"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    NEEDS_ATTENTION = "NEEDS_ATTENTION"  # a confirm or cancel failed part way: a person must look


# Reconciliation after a crash may settle any state that can have commits on the devices.
_SETTLED = {State.ROLLED_BACK_BY_DEVICE, State.NEEDS_ATTENTION}
_MOVES = {
    State.RECEIVED: {State.PLANNING, State.REJECTED},  # REJECTED: the brain refused the sentence
    State.PLANNING: {State.PRECHECK, State.REJECTED},
    State.PRECHECK: {State.AWAITING_APPROVAL, State.REJECTED},
    State.AWAITING_APPROVAL: {State.APPLYING, State.REJECTED, State.EXPIRED},
    State.APPLYING: {State.VERIFYING, State.ROLLING_BACK, *_SETTLED},
    State.VERIFYING: {State.CONFIRMING, State.ROLLING_BACK, *_SETTLED},
    State.CONFIRMING: {State.CONFIRMED, State.ROLLING_BACK, *_SETTLED},
    State.ROLLING_BACK: {State.ROLLED_BACK, State.NEEDS_ATTENTION},
}
TRANSITIONS: dict[State, frozenset[State]] = {s: frozenset(_MOVES.get(s, ())) for s in State}
FINAL: frozenset[State] = frozenset(s for s in State if not TRANSITIONS[s])


class TransitionError(ValueError):
    pass


def check(frm: State, to: State) -> None:
    if to not in TRANSITIONS[frm]:
        raise TransitionError(f"{frm} cannot move to {to}")
