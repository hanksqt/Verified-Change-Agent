# Phase 8 plan: Verifier agent (A2A)

Goal: an independent A2A agent on 127.0.0.1:8302 that answers pre-check and post-check requests
with a verdict and evidence, reading the fabric only through fabric-ro and probe.
Spec: PROJECT_SPEC.md Section 5 Phase 8, with Sections 3.10, 3.11, 3.12, 3.13 and 3.16.
Constraints: a2a-sdk[http-server] 1.4.1, mcp 2.3.0, opentelemetry-sdk 1.46.2 (all locked already,
nothing new). Python 3.14, ruff, pydantic. MCP client call timeout 30 s (Section 3.16). The verifier
never loads `vca.device.tx` or `vca.mcp_servers.fabric_rw`, not even through another module. Unit
and sim tests need no Docker, lab or API key.

Review focus:
1. A data part carries every number as a double (a2a `get_data_parts`): `vlan: 100` arrives as
   100.0. Whole floats become ints before validation; a fractional one stays and fails.
2. A pre-check must judge the plan the operator will approve: the hash in the message has to match
   the stored plan, recomputed from its intent, ops and diffs. A mismatch is refused, never checked.
3. `changeset_ref` and `baseline_snapshot_id` name files: only `run/changes/<change_id>/plan.json`
   and a canonical UUIDv7 snapshot id pass, so no message can make the verifier read another path.
4. A fabric-ro or probe failure mid-check makes that check FAIL with the reason as evidence; it
   never crashes the task or leaks a token.
5. A request it cannot parse ends the task REJECTED with one line saying why, before any MCP call.

### Task 1: Keep the read side free of tx
Files: create `src/vca/device/lock.py`, `src/vca/plans.py`; change `src/vca/device/tx.py`,
`src/vca/device/gnmi.py`, `src/vca/checks/core.py`, `src/vca/checks/policy.py`,
`src/vca/mcp_servers/fabric_common.py` and their callers; test `tests/unit/test_read_side.py`
Consumes: nothing
Produces: `vca.device.lock.FabricLock`, `LockedError`; `vca.device.gnmi.Snapshot`,
`gnmi.read_config(client, paths) -> Snapshot`; `vca.plans.Plan`, `PlanError(ValueError)`,
`change_dir`, `save`, `load`. fabric_common keeps `load_plan`, `save_plan`, `change_dir` as thin
wrappers that turn PlanError into ToolError.
Tests: importing vca.checks.{policy,precheck,postcheck,snapshot,probe} and vca.plans in a fresh
interpreter loads neither vca.device.tx nor vca.mcp_servers.fabric_rw; the existing tx, policy,
plan and fabric tests pass unchanged (behavior pin).
Verify: `uv run pytest -m "unit or sim" -q`, expected all passed
Commit: `refactor: keep the check and plan code free of tx`

### Task 2: probe ping can send the large packet
Files: change `src/vca/mcp_servers/probe.py`, test `tests/unit/test_mcp_probe.py`
Consumes: nothing
Produces: `ping(host, target, large: bool = False)`; large runs `Prober.ping_large` (one 1472-byte
ping with don't-fragment) and answers sent 1 and received 0 or 1, ok when it was answered.
Tests: large=True runs `-c 1 -W 1 -M do -s 1472`; the metadata test still passes.
Verify: `uv run pytest tests/unit/test_mcp_probe.py tests/unit/test_mcp_tool_metadata.py -q`
Commit: `feat(mcp): probe ping can send the 1472-byte packet`

### Task 3: C1 takes its differences from a caller
Files: change `src/vca/checks/postcheck.py`, test `tests/unit/test_checks_postcheck.py`
Consumes: nothing
Produces: `run_post(..., differences: Callable[[], list[str]] | None = None)` passed to
`check_c1(changeset, reader, differences=None)`; None keeps `op_differences(changeset, reader)`.
Tests: a differences callable returning one line makes C1 fail with that line and never calls
reader.config; without it C1 is as before.
Verify: `uv run pytest tests/unit/test_checks_postcheck.py -q`
Commit: `feat(checks): C1 can take its differences from diff_changeset`

### Task 4: MCP adapters for the checks
Files: create `src/vca/agents/__init__.py`, `src/vca/agents/verifier/__init__.py`,
`src/vca/agents/verifier/fabric.py`; test `tests/unit/test_verifier_fabric.py`
Consumes: Task 1 (no tx), Task 2 (`large`)
Produces: `Call = Callable[[str, str, dict], dict]` (server, tool, arguments to structured
content); `McpError(DeviceError)`; `McpReader(call)` (`read` through get_state; `config` raises
McpError); `McpProber(call)` (`ping`, `ping_large`; a refused probe raises ProbeError);
`Fabric` (async context manager opening one MCP session per server with the verifier's token and
extra headers, and a thread-safe `call` for sync check code).
Tests: McpReader over a fake call returns the same entries FixtureReader does; a tool error
raises McpError with its text; McpProber maps sent and received and raises ProbeError on refusal.
Verify: `uv run pytest tests/unit/test_verifier_fabric.py -q`
Commit: `feat(verifier): MCP adapters for the checks`

### Task 5: Pre-check and post-check verdicts
Files: create `src/vca/agents/verifier/checks.py`; test `tests/unit/test_verifier_checks.py`
Consumes: Tasks 1, 3, 4
Produces: `RequestError(ValueError)`; `Precheck`, `Postcheck` request models;
`parse_request(data) -> Precheck | Postcheck` (whole floats to ints, extra keys refused);
`Verdict(kind, change_id, verdict, checks, baseline_snapshot_id, evidence)`;
`precheck(req, root, reader, nodes) -> Verdict`; `postcheck(req, root, reader, prober, call) ->
Verdict`. PASS when no check failed.
Tests: precheck of a stored plan on the recorded fabric gives P1, P3, P4, P5 and the snapshot id;
a plan hash that does not match is refused; a changeset_ref other than the change's own plan is
refused; a spine member fails P1 not_a_leaf; postcheck refuses expectations that do not match the
plan and a snapshot id that is not a UUIDv7; vlan 100.0 parses as 100.
Verify: `uv run pytest tests/unit/test_verifier_checks.py -q`
Commit: `feat(verifier): pre-check and post-check verdicts`

### Task 6: A2A server, executor and trace context
Files: create `src/vca/agents/verifier/executor.py`, `src/vca/agents/verifier/app.py`; tests
`tests/unit/test_verifier_boundary.py`, `tests/sim/test_verifier.py`
Consumes: Tasks 4, 5
Produces: `VerifierExecutor`; `card() -> AgentCard` ("VCA Verifier", skills precheck and
postcheck, JSONRPC 1.0 at http://127.0.0.1:8302/); `app() -> Starlette`; `main()`.
Tests: the boundary test (fresh interpreter imports vca.agents.verifier.app; neither tx nor
fabric_rw in sys.modules); over HTTP with fake fabric-ro and probe servers: the card, a spine
member pre-check COMPLETED with FAIL and P1 not_a_leaf, the verifier's bearer token and a
traceparent with the caller's trace id and a new span id reach the MCP server, a bad request ends
REJECTED with no MCP call, a Host other than 127.0.0.1 is refused.
Verify: `uv run pytest tests/unit/test_verifier_boundary.py -q && uv run pytest -m sim tests/sim/test_verifier.py -q`
Commit: `feat(verifier): A2A server with trace context`

### Task 7: services up starts the verifier
Files: change `src/vca/cli/vca_lab.py`, test `tests/unit/test_vca_lab.py`
Consumes: Task 6
Produces: SERVICES maps each name to (module, port); the verifier on 8302 starts after the MCP
servers.
Tests: services up starts four processes in order; the port check covers 8302.
Verify: `uv run pytest tests/unit/test_vca_lab.py -q`
Commit: `feat(lab): services up starts the verifier`

### Task 8: Phase 8 lab check
Files: create `tests/lab/test_p8_verifier.py`; change `Makefile` (check-p8)
Consumes: Tasks 1 to 7
Produces: checks 1 to 5 of Phase 8 on the lab; nothing left applied; ends with vca-lab reset.
Verify: `make check-p8`, expected every stage passed
Commit: `test(lab): phase 8 checks`

## Decisions
1. The verifier reads the stored plan (`run/changes/<id>/plan.json`) for intent, ops and diffs:
   the pre-check message names it as `changeset_ref`, the post-check finds it by change id. It
   reads the file directly; plans are not secret and no MCP tool returns them.
2. C1 comes from fabric-ro `diff_changeset`, which runs the decision 30 in-code diff as vca-ro;
   every other check reads through `get_state` and `ping`.
3. Section 3.10 C4 needs a 1472-byte don't-fragment ping through probe-mcp, but the 3.12 `ping`
   only sends three. `ping` gains `large: bool = False` (same hints, same tool count).
4. `expectations` in a post-check is the post-check kind the change agent expects, such as
   `l2_segment:create`; given and different from the stored plan's, the request is refused.
5. The `drift` skill is left off the Phase 8 card. The in-code diff only checks that rendered
   values are present, so a description added by hand (S16) would never show; drift needs an
   exact comparison and is built and tested in Phase 10.
6. The A2A endpoint has no auth (the 3.13 card has none) but answers only Host 127.0.0.1.
