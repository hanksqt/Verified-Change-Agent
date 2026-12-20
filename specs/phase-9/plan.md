# Phase 9 plan: Change agent, approvals, operator CLI and brains

Goal: the full loop from a sentence to a confirmed or rolled-back change, with a human approval
bound to the plan hash.
Spec: PROJECT_SPEC.md Section 5 Phase 9, with Sections 3.11, 3.13, 3.15, 3.16 and Appendix A.3.
Constraints: a2a-sdk 1.4.1, mcp 2.3.0, anthropic 2.22.0, opentelemetry-sdk 1.46.2 (all locked;
nothing new). The LLM never gets a write tool; writes happen only in the state machine after an
approval whose hash matches. Unit and sim tests need no Docker, lab or API key. Timeouts: MCP calls
30 s (apply 60 s), approval 300 s (10 s in the corpus, `VCA_APPROVAL_TIMEOUT`).

Review focus:
1. An approval with the wrong hash leaves the task in INPUT_REQUIRED and the record in
   AWAITING_APPROVAL; nothing is minted or applied.
2. A message for a change that already finished (CONFIRMED, REJECTED, EXPIRED...) changes nothing
   and says why; a2a still hands such messages to the executor, so the executor must refuse them.
3. A post-check that cannot run (verifier down, timeout) is a FAIL: the change is cancelled, never
   confirmed.
4. The change agent restarting after a crash settles every change it left in flight before it
   takes a new task (S02: ROLLED_BACK_BY_DEVICE when the devices rolled back on their own).
5. No log line, record or error carries the approval key, a token or the API key.

## Design (code-architecture)
Two shapes were compared for the state machine:
A. A transition table (`TRANSITIONS: dict[State, frozenset[State]]`) plus `advance(record, to)`,
   with the executor as plain sequential code that calls `advance` at each step.
B. A state object per state with handlers that return the next event, driven by a loop.
A is chosen: the flow is a straight line with a few exits, one module owns the allowed moves, the
table is the thing the tests enumerate, and the executor reads top to bottom. B spreads the same
flow over handlers and adds an event type nobody else needs.

### Task 1: fabric-rw keeps its write state in apply.json
Files: change `src/vca/mcp_servers/fabric_rw.py`, `src/vca/device/tx.py` (reconcile), tests that
write record.json for tx (`tests/sim/test_tx.py`, `tests/lab/test_p4_commit.py`,
`tests/unit/test_mcp_fabric_rw.py`)
Produces: fabric-rw and `tx.reconcile` read and write `run/changes/<id>/apply.json`; record.json
is the change agent's alone.
Tests: the existing fabric-rw and tx tests, pointed at apply.json, pass; apply_change no longer
refuses when record.json exists.
Commit: `refactor: fabric-rw keeps its write state in apply.json`

### Task 2: State machine
Files: create `src/vca/agents/change/statemachine.py`, test `tests/unit/test_statemachine.py`
Produces: `State` (the 13 states of 3.11, with NEEDS_ATTENTION), `FINAL`, `TRANSITIONS`,
`TransitionError`, `check(frm, to)`.
Tests: every allowed transition passes and every other pair is refused; final states lead nowhere.
Commit: `feat(change): state machine`

### Task 3: Change records
Files: create `src/vca/agents/change/records.py`, test `tests/unit/test_records.py`
Produces: `ChangeRecord` (3.11 fields plus task and context ids), `new(...)`, `load`, `save`
(temp file then rename), `move(record, to, **fields)` (checks the table, stamps the time, saves),
`all_records(root)`.
Tests: a forbidden move raises and writes nothing; every move adds its timestamp; the file is
replaced, never half written.
Commit: `feat(change): change records`

### Task 4: Scripted brain
Files: create `src/vca/agents/brains/__init__.py`, `src/vca/agents/brains/scripted.py`, test
`tests/unit/test_brain_scripted.py`
Produces: `Brain` protocol (`intent(text) -> dict`, `summary(intent, plan) -> str`,
`explain(record) -> str`); `ScriptedBrain` with every A.3 form; `BrainRefused`.
Tests: each sentence of A.1 parses to its intent; case and spacing do not matter; anything else is
refused with "I can only parse the documented commands".
Commit: `feat(brains): scripted brain`

### Task 5: Claude brain
Files: create `src/vca/agents/brains/claude.py`, test `tests/unit/test_brain_claude.py`
Produces: `ClaudeBrain(key, tools, client=None)`: `claude-haiku-5-5`, temperature 0, at most 4
rounds; rounds before the last let the model call read-only fabric tools or `submit_intent`
(`tool_choice` any), the last forces `submit_intent`; usage lines to `run/usage.jsonl`.
Tests (fake client): the tool list holds only read-only tools and submit_intent; the last round
forces submit_intent; a reply without submit_intent is refused; usage is written; the key is never
in a message or log.
Commit: `feat(brains): Claude brain`

### Task 6: Change agent executor and server
Files: create `src/vca/agents/change/{__init__,clients,executor,app}.py`, test
`tests/sim/test_change_agent.py`
Produces: the 3.11 flow over fabric-rw, fabric-ro and the verifier; card "VCA Change Agent" on
127.0.0.1:8301 (streaming, skills fabric-change and fabric-status); approval continuation with
hash check; expiry timer; reconciliation before serving; one span per change with the trace id in
the record.
Tests (fakes for MCP and the verifier): approve with the hash ends CONFIRMED; reject ends REJECTED
with no apply; a wrong hash stays INPUT_REQUIRED; silence ends EXPIRED; a failed post-check
cancels; P1 failure ends REJECTED with no apply; a message to a finished change is refused;
reconcile settles an in-flight record.
Commit: `feat(change): change agent`

### Task 7: Operator CLI
Files: change `src/vca/cli/vca.py`, test `tests/unit/test_cli_vca.py`
Produces: `vca change "<text>" [--brain]`, `vca approve <change_id> <hash>`, `vca reject
<change_id>`, `vca status`, `vca show <change_id>`, `vca list`, `vca drift`.
Commit: `feat(cli): operator commands`

### Task 8: services up starts the change agent; make secrets makes the key file
Files: change `src/vca/cli/vca_lab.py`, test `tests/unit/test_vca_lab.py`
Commit: `feat(lab): services up starts the change agent`

### Task 9: Phase 9 lab check
Files: create `tests/lab/test_p9_flow.py`; change `Makefile` (check-p9)
Commit: `test(lab): phase 9 checks`

## Decisions
1. record.json belongs to the change agent (3.11); fabric-rw's write state moves to apply.json,
   which tx.reconcile reads. fabric-rw creates apply.json exclusively, which spends the token.
2. The A2A task for an expired change is set to CANCELED in the task store with the text
   "expired"; the record says EXPIRED. a2a has no EXPIRED state.
3. The Claude brain may look things up for up to 3 rounds (tool_choice any) and the 4th round
   forces submit_intent, which reconciles "forced submit_intent" with "read-only tools first".
4. `make secrets` creates an empty `.secrets/anthropic_api_key` (mode 600) and never overwrites
   it; the Claude brain refuses while it is empty.
5. The ollama brain is not built (optional in 3.15).
6. Change agent reconciliation: for each record in APPLYING, VERIFYING or CONFIRMING, ask fabric-ro
   for pending commits on its devices. None left for this change: ROLLED_BACK_BY_DEVICE, then
   cancel_change so fabric-rw drops its lock. One still pending: cancel_change, ROLLED_BACK.
