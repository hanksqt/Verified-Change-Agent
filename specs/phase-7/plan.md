# Phase 7 plan: MCP servers

Goal: the three MCP servers of Section 3.12 (fabric-ro 8202, fabric-rw 8201, probe 8203) with scoped
bearer tokens, a static tool surface whose titles and hints come from one catalog, and the approval-token
rule on `apply_change`.

Spec: PROJECT_SPEC.md Section 3.12 (tools, rules 1 to 7), 3.14 (secrets), 3.16 (timeouts), Phase 7 in
Section 5 (tasks, watch outs, check).

Constraints:
- mcp 2.3.0, httpx2 (the MCP client's HTTP library, already installed with mcp), uvicorn 0.58.0. No new
  dependencies.
- Servers bind 127.0.0.1 only, `TransportSecuritySettings(allowed_hosts=["127.0.0.1", "127.0.0.1:*"])`.
- `AuthSettings`: `issuer_url` = `http://127.0.0.1:<port>`, `resource_server_url` = `http://127.0.0.1:<port>/mcp`,
  `required_scopes` = the server's scope, `validate_token_resource=True`.
- Every tool: top-level decorator, `title=` and `ToolAnnotations` (title and four hints) from the catalog,
  a one-line docstring, `Annotated[..., Field(description=...)]` on every argument, a pydantic return model.
- Expected failures raise `ToolError` with a short reason. Never a password, token, approval key or raw
  device output in a result or an error.
- Clients set a 30 s timeout (60 s for `apply_change`).
- Unit and sim tests need no Docker, lab or API key.

Review focus:
1. A token for one server sent to another is 401; a token with the wrong scope is 403; a missing or
   unknown token is 401. The compare is constant time and checks every entry.
2. `apply_change` with a wrong, missing or reused approval token, or for a plan whose P1 or P2 failed,
   is refused before any device is touched.
3. `get_state` with any pattern not in `paths.py`, including a near miss or extra keys, is a tool error.
4. `confirm_change` and `cancel_change` called twice return the same record and send nothing the
   second time; after a server restart they still answer from the record.
5. `continuous_ping` refuses a fifth run, a duration outside 1 to 600 s, and any host or target outside
   the allow-list; finished runs do not pile up in memory forever.

Decisions:
- One id: `plan_change` creates the change id (UUIDv7) and that is the plan id. The plan is stored as
  `run/changes/<change_id>/plan.json` (intent, ops, plan hash, P1, P2, diffs).
- fabric-rw records the write-side state (`APPLYING`, `VERIFYING`, `CONFIRMED`, `ROLLED_BACK`,
  `NEEDS_ATTENTION`) in `run/changes/<change_id>/record.json`, where Phase 4's `reconcile` already reads
  it, and runs `reconcile` at startup. How the change agent adds its fields is Phase 8's call.
- The approval token is `hmac_sha256(approval_key, f"{change_id}|{plan_hash}")` in hex. Sign and verify
  live in `mcp_servers/auth.py`; Phase 8's change agent signs with the same function.
- `.secrets/mcp_tokens.json` is `{"tokens": [{client_id, server, scopes, token}]}`, created by
  `vca-lab secrets` (mode 600, never overwritten): change-agent for fabric-ro and fabric-rw, verifier for
  fabric-ro and probe, claude-code for fabric-ro. A token's resource is its server's URL.
- `diff_changeset` uses the decision 30 fallback: the C1 comparison of each op with a gNMI CONFIG Get as
  `vca-ro`, factored out of `checks/postcheck.py` so both use one function.
- `continuous_ping` follows Section 3.12: 100 ms interval, 1 to 600 s. `Prober.continuous_ping` changes
  to match.

### Task 1: MCP tokens in make secrets
Files: `src/vca/cli/vca_lab.py`, test `tests/unit/test_vca_lab.py`
Consumes: `ensure_secrets`
Produces: `.secrets/mcp_tokens.json` with five tokens, `CLIENTS` table
Tests: a fresh run writes five entries with the right server and scope, mode 600, 64 hex chars each and
all different; a second run leaves the file unchanged.
Verify: `uv run pytest tests/unit/test_vca_lab.py -q`
Commit: `feat(lab): MCP tokens in make secrets`

### Task 2: Token verifier and approval tokens
Files: create `src/vca/mcp_servers/__init__.py`, `src/vca/mcp_servers/auth.py`, test `tests/unit/test_mcp_auth.py`
Consumes: Task 1's file shape
Produces: `SERVERS` (name to port and scope), `url(server, port=None)`, `StaticTokenVerifier(entries)`,
`load_tokens(path)`, `auth_settings(server, port=None)`, `sign(key, change_id, plan_hash)`,
`verify(key, change_id, plan_hash, token) -> bool`
Tests: a known token gives its client id, scopes and its server's URL as resource; an unknown or empty
token gives None; a malformed file is an error naming the file; sign is stable and verify refuses a
changed id, hash or token.
Verify: `uv run pytest tests/unit/test_mcp_auth.py -q`
Commit: `feat(mcp): bearer tokens per server and approval tokens`

### Task 3: Catalog and the metadata test
Files: create `src/vca/mcp_servers/catalog.py`, test `tests/unit/test_mcp_tool_metadata.py`
Consumes: nothing
Produces: `CATALOG` (server, name, title, four hints), `annotations(name) -> ToolAnnotations`,
`tools_of(server)`
Tests: the Phase 7 task 5 tests (wire dump per server, no read-only plus destructive, every argument
described, the `ast` scan); they fail until Tasks 5 to 7 add the servers.
Verify: `uv run pytest tests/unit/test_mcp_tool_metadata.py -q` (expected to fail on missing servers)
Commit: `feat(mcp): tool catalog`

### Task 4: Shared server code
Files: create `src/vca/mcp_servers/fabric_common.py`; move the op comparison out of `checks/postcheck.py`
Consumes: Task 2
Produces: `make_server(server, title, instructions, verifier, port=None) -> MCPServer`,
`app(server_obj, server, port=None)`, `serve(...)`, `device_errors()` (DeviceError, JsonRpcError and
OSError to ToolError with a short reason), `pattern(name_or_pattern) -> PathSpec`,
`postcheck.op_differences(changeset, reader) -> list[str]`
Tests: `device_errors` keeps the reason and never the password; `pattern` refuses an unknown pattern;
C1 tests still pass.
Verify: `uv run pytest tests/unit/test_checks_postcheck.py tests/unit/test_mcp_common.py -q`
Commit: `feat(mcp): shared server code`

### Task 5: fabric-ro
Files: create `src/vca/mcp_servers/fabric_ro.py`, test `tests/unit/test_mcp_fabric_ro.py`
Consumes: Tasks 3 and 4, `checks/` readers and snapshot
Produces: the eight fabric-ro tools
Tests: through an in-process client on recorded fixtures: `list_devices`, `get_state` refuses a pattern
outside `paths.py`, `bgp_summary`, `pending_commits`, `diff_changeset` of a stored plan.
Verify: `uv run pytest tests/unit/test_mcp_fabric_ro.py -q`
Commit: `feat(mcp): fabric-ro server`

### Task 6: fabric-rw
Files: create `src/vca/mcp_servers/fabric_rw.py`, test `tests/unit/test_mcp_fabric_rw.py`
Consumes: Tasks 2 to 4, `tx.Transaction`, `tx.reconcile`
Produces: `plan_change`, `apply_change`, `confirm_change`, `cancel_change`, `extend_change`
Tests: with a fake device layer: a wrong, missing or reused approval token is refused with no device
call; a plan with P1 failed is refused; confirm and cancel twice return the same record and send once;
extend twice is refused; a record already `ROLLED_BACK_BY_DEVICE` is returned unchanged.
Verify: `uv run pytest tests/unit/test_mcp_fabric_rw.py -q`
Commit: `feat(mcp): fabric-rw server`

### Task 7: probe server
Files: create `src/vca/mcp_servers/probe.py`, test `tests/unit/test_mcp_probe.py`; `checks/probe.py`
Consumes: `checks/probe.py`
Produces: `ping`, `continuous_ping`, `ping_result`
Tests: a fifth run is refused; 0 and 601 s are refused; a finished run reports the summary counts; a
running one reports counts so far; finished runs beyond a bound are dropped oldest first.
Verify: `uv run pytest tests/unit/test_mcp_probe.py tests/unit/test_checks_probe.py -q`
Commit: `feat(mcp): probe server`

### Task 8: HTTP, auth and tool errors over a real session
Files: test `tests/sim/test_mcp_tools.py`
Consumes: Tasks 2 to 7
Produces: sim tests with servers on 127.0.0.1 in a thread
Tests: no token 401; another server's token 401; a fabric-rw token with only `fabric:read` 403 (from a
test fixture); a wrong Host 421; `tools/list` over HTTP matches the catalog; `get_state` with a bad
pattern and `apply_change` with a bad token come back as `isError` results.
Verify: `uv run pytest -m sim tests/sim/test_mcp_tools.py -q`
Commit: `test(sim): MCP auth and tool errors over HTTP`

### Task 9: services-up, services-down
Files: `src/vca/cli/vca_lab.py`, Makefile, test `tests/unit/test_vca_lab.py`
Consumes: Tasks 5 to 7
Produces: `vca-lab services up|down` (pid files and logs under `run/logs/`), `make services-up` and
`services-down`
Tests: up refuses to start a server whose pid file names a live process; down removes stale pid files.
Verify: `uv run pytest tests/unit/test_vca_lab.py -q`
Commit: `feat(lab): services up and down`

### Task 10: Lab check
Files: create `tests/lab/test_p7_mcp.py`, Makefile `check-p7`
Consumes: everything above
Produces: Phase 7 checks 1 to 6
Tests: the six checks of the spec; anything applied is cancelled; the module ends with `vca_lab.reset`.
Verify: `make check-p7`
Commit: `test(lab): phase 7 checks`
