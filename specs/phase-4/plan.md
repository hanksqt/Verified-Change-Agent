# Phase 4 plan: confirmed transactions and crash safety

Goal: every device write is a gNMI Set with the Commit Confirmed extension, across several devices, with
proof that the devices roll back by themselves.
Spec: PROJECT_SPEC.md Phase 4, Sections 3.8 (ChangeSet ops), 3.11 (states, record), 3.13 (limits).

Constraints: Python 3.14, pinned deps only (Section 4.2), no new dependency. Unit and sim tests need no
Docker, lab or API key. Lab writes only to `/interface[name=ethernet-1/2]/description` on leaf1 and
leaf2, plus the invalid VNI that the device refuses; every one with a commit-confirmed window.

Device behavior measured on leaf1 (SR Linux 26.7.2, December 19, 2026) that the simulator copies:
1. A commit-confirmed Set shows in `/system/configuration/commit` with `persist-id` = our commit id and
   `status unconfirmed`; after confirm `complete`; after cancel or timer expiry `failed`.
2. A second commit request, or a plain Set, while one is pending: `ABORTED`, "Cannot commit transaction
   (commit confirmed in progress)". Not `FAILED_PRECONDITION`.
3. Confirm or cancel with another id: `ABORTED`, "Commit confirmed was started for candidate '...' with
   persist-id 'A' (cannot reject commit using persist-id 'B')". With nothing pending: `ABORTED`,
   "Commit confirmed confirm command ignored (no commit confirmed in progress)" (reject for cancel).
4. A schema error (VNI 16777216): `INVALID_ARGUMENT`, and no commit is left pending.
5. A Get of an unset leaf answers with no updates. A 10 s window reverted in 10 s.
6. `vca-rw` may run `tools system configuration confirmed-accept` and `confirmed-reject` over JSON-RPC
   `set` with `"datastore": "tools"`, though `/system` is read only for its role.

Review focus:
1. The process dies between two device Sets: the record must not end up CONFIRMED.
2. Two transactions in one process or two processes: the second gets a clear "locked by" error.
3. A confirm fails on the second of three devices: no retry, the rest cancelled, NEEDS_ATTENTION.
4. A change whose values already equal running (before == after): reconciliation must still decide.
5. A stale lock from a killed process must not block the next change after reconciliation.

### Task 1: gNMI commit helpers
Files: `src/vca/device/gnmi.py`, test `tests/unit/test_gnmi_client.py`
Consumes: `set_request`, `GnmiClient`
Produces: `commit_start(commit_id, seconds) -> Commit`, `GnmiClient.confirm(id)`, `.cancel(id)`,
`.set_rollback_duration(id, seconds)`; confirm and cancel are SetRequests with only the extension.
Tests: request shapes (id, oneof action, Duration seconds and nanos); seconds must be positive.
Verify: `uv run pytest tests/unit/test_gnmi_client.py -q`
Commit: `feat(device): commit confirmed requests`

### Task 2: minimal gNMI simulator
Files: `src/vca/sim/__init__.py`, `src/vca/sim/gnmi_server.py`, test `tests/sim/test_gnmi_sim.py`
Consumes: generated stubs, `pathparse`
Produces: `SimDevice(name, users, config)`, `make_tls(directory) -> Path` (openssl CLI, CA plus a
server certificate for 127.0.0.1), `serve(devices, tls_dir) -> SimFabric` with `.address[name]` and
`.stop()`. Set (update, replace, delete; one transaction), Get (concrete paths and `*` keys), Commit
extension with a rollback timer and the measured codes above, the commit list, username and password
check, the VNI range rule.
Tests: through `GnmiClient` over TLS: apply then timer revert, confirm keeps, cancel reverts, second
commit and plain Set ABORTED, wrong id ABORTED, nothing pending ABORTED, invalid VNI INVALID_ARGUMENT
with nothing pending, wrong password UNAUTHENTICATED, commit list statuses.
Verify: `uv run pytest -m sim tests/sim/test_gnmi_sim.py -q`
Commit: `feat(sim): minimal gNMI simulator with commit confirmed`

### Task 3: multi-device transaction and fabric lock
Files: `src/vca/device/tx.py`, test `tests/sim/test_tx.py`
Consumes: Task 1, Task 2
Produces: `FabricLock(path)` (`acquire`, `release`, `clear_stale`), `LockedError`, `TxError`,
`GnmiDevice(client)`, `Transaction(change_id, ops, connect, run_dir, rollback_seconds=120)` with
`apply()`, `confirm_all()`, `cancel_all()`, `extend_all(seconds)`, `status()`. Writes
`run_dir/changes/<id>/tx.log` (JSON line per step) and `devices.json` (before and after config of the
op paths per device). Ops are Section 3.8 mappings `{device, op, path, value}`; devices in name order.
Tests: two devices apply then confirm; second device invalid cancels the first and nothing remains;
cancel_all reverts; extend only once and at most 300 s; the lock refuses a second transaction and is
released after confirm, cancel or a failed apply; change ids must be UUIDv7; a confirm failing on the
second device cancels the rest and raises with NEEDS_ATTENTION.
Verify: `uv run pytest -m sim tests/sim/test_tx.py -q`
Commit: `feat(device): multi-device confirmed transaction`

### Task 4: reconciliation at start
Files: `src/vca/device/tx.py`, test `tests/sim/test_tx.py`
Consumes: Task 3
Produces: `reconcile(run_dir, connect) -> dict[change_id, state]`: clears a stale lock; for records in
APPLYING, VERIFYING, CONFIRMING (and ROLLING_BACK) cancels any pending commit of that change, compares
running with before and after, and writes ROLLED_BACK_BY_DEVICE, ROLLED_BACK, CONFIRMED or
NEEDS_ATTENTION into `record.json` with a reason.
Tests: crash after apply then timer: ROLLED_BACK_BY_DEVICE; crash after confirm: CONFIRMED; restart
inside the window: cancelled, ROLLED_BACK; config changed by someone else: NEEDS_ATTENTION; before ==
after uses the commit status; final records untouched; stale lock cleared, live lock kept.
Verify: `uv run pytest -m sim tests/sim/test_tx.py -q`
Commit: `feat(device): reconcile unfinished changes at start`

### Task 5: JSON-RPC fallback
Files: `src/vca/device/jsonrpc.py`, `src/vca/device/tx.py`, test `tests/unit/test_jsonrpc.py`
Consumes: Task 3
Produces: `JsonRpcClient.tools(path)`, `JsonRpcDevice(client)` with the same methods as `GnmiDevice`;
`extend` is refused (JSON-RPC has no way to change the timer).
Tests: recorded replies through MockTransport: start sends confirm-timeout, confirm and cancel send the
tools datastore paths.
Verify: `uv run pytest tests/unit/test_jsonrpc.py -q`
Commit: `feat(device): JSON-RPC confirm-timeout fallback`

### Task 6: lab check
Files: `tests/lab/test_p4_commit.py`, `Makefile` (`check-p4`), `docs/decisions.md`, `docs/srl-notes.md`
Consumes: Tasks 1 to 5
Tests: the seven checks of Phase 4, plus the JSON-RPC fallback once.
Verify: `make check-p4`
Commit: `test(lab): phase 4 commit confirmed checks`
