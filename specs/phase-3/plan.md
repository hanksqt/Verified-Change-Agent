# Phase 3 plan: Device layer: gNMI, JSON-RPC and the path catalog

Goal: a small, tested client for everything the agents need, and a pinned list of the exact paths the checks read.
Spec: PROJECT_SPEC.md, Section 5 Phase 3, with Sections 2.4, 2.5 and 3.10.

Constraints:
- Shapes come from the live 26.7.2 lab (December 19, docs/srl-notes.md): a gNMI Get with wildcards answers with
  one update whose path is the deepest concrete prefix and whose JSON_IETF value holds the whole subtree; list
  members carry their key leaves; member names may be module-qualified.
- JSON-RPC: `{"jsonrpc": "2.0", "id", "method", "params": {"commands": [...]}}`; `diff` takes
  `"output-format": "text"` and answers CLI-style lines with `+` and `-`; errors come back as
  `{"error": {"code", "message"}}` with HTTP 200.
- Credentials only in gRPC metadata or HTTP basic auth; never in exception messages, logs or argv.
- No new dependency: property tests use a seeded `random`, JSON-RPC unit tests use `httpx.MockTransport`.

Review focus:
1. A key value with `]`, `/`, `=` or spaces round-trips through `parse` and `to_string`.
2. A Get that returns nothing for a pattern (no MAC-VRF yet) gives zero entries, not an error.
3. A wrong CA, a wrong password and an unreachable node each raise the matching exception without the password.
4. A JSON-RPC error with HTTP 200 raises with the device's message.
5. `vca-dev record` run twice overwrites fixtures with the same shape and never writes credentials.

### Task 1: Path parser
Files: create `src/vca/device/pathparse.py`, test `tests/unit/test_pathparse.py`
Consumes: generated `gnmi_pb2`
Produces: `parse(path: str) -> gnmi_pb2.Path`, `to_string(path: gnmi_pb2.Path) -> str`, `elements(path: str) -> list[tuple[str, dict[str, str]]]`
Tests: `ethernet-1/1` keys, multi-key elements, escaped `]` and `\`, 2000 seeded random paths round-trip, malformed input raises ValueError
Verify: `uv run pytest tests/unit/test_pathparse.py -q`
Commit: `feat(device): gNMI path parser`

### Task 2: Entry extraction and value helpers
Files: create `src/vca/device/values.py`, fixtures `tests/fixtures/srl-26.7.2/gnmi/*.json`, test `tests/unit/test_parse_fixtures.py`
Consumes: Task 1 `elements`
Produces: `entries(updates: list[tuple[str, object]], pattern: str) -> list[Entry]` with `Entry(keys: dict, value)`, `strip_modules(value)`, `parse_date_and_time(text) -> datetime`
Tests: on recorded leaf1 fixtures: 4 BGP neighbors with keys and states, interface glob, route five-key wildcard, commit history, an empty answer gives []; `2026-12-19T05:22:16.089Z` parses to an aware UTC datetime
Verify: `uv run pytest tests/unit/test_parse_fixtures.py -q`
Commit: `feat(device): extract entries from gNMI values`

### Task 3: gNMI client
Files: create `src/vca/device/gnmi.py`, test `tests/unit/test_gnmi_client.py`
Consumes: Task 1 `parse`, `to_string`
Produces: `GnmiClient(target, ca_file, username, password, timeout=10.0)` with `capabilities()`, `get(paths, type="ALL", encoding="JSON_IETF") -> list[tuple[str, object]]`, `set(ops, commit=None)`, `subscribe_once(paths)`, `subscribe_stream(paths, on_change, stop)`; errors `DeviceError` > `AuthError`, `NotFoundError`, `InvalidError`, `UnavailableError`, `AbortedError`
Tests: status code mapping table; error text never holds the password; SetRequest built from ops with a commit extension
Verify: `uv run pytest tests/unit/test_gnmi_client.py -q`
Commit: `feat(device): gNMI client`

### Task 4: JSON-RPC client
Files: create `src/vca/device/jsonrpc.py`, fixtures `tests/fixtures/srl-26.7.2/jsonrpc/*.json`, test `tests/unit/test_jsonrpc.py`
Consumes: nothing
Produces: `JsonRpcClient(host, ca_file, username, password, timeout=10.0, transport=None)` with `get`, `validate`, `diff`, `set(ops, confirm_timeout=None)`, `cli`; `JsonRpcError`
Tests: request bodies; recorded validate error raises with the device message; recorded diff returns text; HTTP 401 raises without the password
Verify: `uv run pytest tests/unit/test_jsonrpc.py -q`
Commit: `feat(device): JSON-RPC client`

### Task 5: Path catalog, vca-dev and the lab check
Files: create `src/vca/paths.py`, `src/vca/cli/vca_dev.py`, `tests/unit/test_paths.py`, `tests/lab/test_p3_device.py`; modify `pyproject.toml` (`vca-dev`), `Makefile` (`check-p3`), `docs/srl-notes.md`
Consumes: Tasks 2 to 4
Produces: `PATHS: list[PathSpec]`, `vca-dev paths verify`, `vca-dev record`
Tests: every pattern parses and names its release; the six Phase 3 checks on the lab
Verify: `make check-p3`
Commit: `feat(dev): path catalog, verify and record`
