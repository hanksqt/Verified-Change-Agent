# Phase 6 plan: verification engine and probes

Goal: P1, P3, P4, P5 and C1 to C7 as deterministic functions that return a verdict plus evidence, run from
`vca verify pre|post` before any agent exists.
Spec: PROJECT_SPEC.md Phase 6, Sections 3.9, 3.10, 3.16, Appendix A (S09 to S11, S16).
Constraints: Python 3.14, pinned deps only (no new packages); checks read devices as `vca-ro` over gNMI;
every lab write is commit confirmed (hard rule 4), including the "manual" description change of check 4;
unit and sim tests need no Docker or lab (hard rule 7); polling interval 2 s, budget 45 s.

Decisions:
- One result type: `CheckResult(id, status: pass|fail|skip, summary, evidence: dict)`; P1 also puts its
  reason codes in `evidence["reasons"]` and starts the summary with the first code.
- Device reads go through `Reader.read(node, pattern, config=False) -> list[Entry]`; `GnmiReader(root)`
  is the lab one, tests use recorded fixtures. Phase 8 swaps in fabric-mcp ro behind the same protocol.
- P3 checks the plan's own `device_diffs` (produced as `vca-rw` by the planner); `vca-ro` cannot run the
  JSON-RPC diff (decision 30). C1 is the decision 30 in-code diff: each ChangeSet op against a Get.
- C7 has two parts: commits on any switch after the change start that are not this change, and config
  hash per network instance on members, excluding the instances the intent touches.
- Expectations per intent type live in one table (`EXPECT` in `postcheck.py`), never in scattered ifs.
- P4 = every expected BGP session established plus C3 for every service in the SoT.

Review focus:
1. A probe call with a host or IP outside the allow-list (including shell text) must be refused before
   `docker exec` runs.
2. A session that flapped during the change but is established again must fail C7 (last-established).
3. Delete and detach intents must pass when reachability is gone, and fail when it is still there.
4. An unreachable switch during a check gives `fail` with the error as evidence, not a crash.
5. `vca verify post` with a snapshot from another fabric or a missing file gives a clear error.

### Task 1: Record service fixtures
Files: `src/vca/cli/vca_dev.py` (`record` gains `--out DIR` and `--nodes`), fixtures in
`tests/fixtures/srl-26.7.2/services/`
Consumes: `apply_raw`, `vca_lab.reset`
Produces: gNMI fixtures for leaf1, leaf2, leaf3, spine1 with web, app and tenant-a applied, and
`spine1-drained-bgp_neighbors.json` from leaf1 with spine1 drained
Tests: `record` writes one file per catalog pattern per node into the given folder (unit, fake client).
Verify: `uv run pytest tests/unit/test_vca_dev.py -q`
Commit: `test(fixtures): record gNMI answers with services applied`

### Task 2: Check result, reader, time and polling helpers
Files: create `src/vca/checks/__init__.py`, `src/vca/checks/core.py`, test `tests/unit/test_checks_core.py`
Consumes: `vca.device.values.entries`
Produces: `CheckResult`, `Reader` protocol, `GnmiReader(root, user="vca-ro")`,
`parse_time(value: str) -> datetime` (RFC 3339, the gNMI form of date-and-time-delta),
`poll(check, interval=2.0, budget=45.0, clock=time.monotonic, sleep=time.sleep) -> CheckResult`
Tests: parse_time on recorded `last-established` and commit `started` values; poll returns the first pass,
returns the last fail when the budget ends, and never sleeps past the budget (injected clock).
Verify: `uv run pytest tests/unit/test_checks_core.py -q`
Commit: `feat(checks): result type, reader, time and polling helpers`

### Task 3: Probes with an allow-list
Files: create `src/vca/checks/probe.py`, test `tests/unit/test_checks_probe.py`; `vca_dev.ping` uses it
Consumes: `sot.load`
Produces: `allow_list(fabric) -> (hosts, targets)`, `Prober(root, run=subprocess.run)` with
`ping(host, ip)`, `ping_large(host, ip)`, `continuous_ping(host, ip, seconds)` returning
`PingResult(sent, received, ok)`; `ProbeError` for anything outside the allow-list
Tests: argv for each probe is exact; recorded ping outputs parse to sent and received; a host not in the
list, a switch, an IP not in the list and `h2; rm -r /` are refused with nothing run.
Verify: `uv run pytest tests/unit/test_checks_probe.py tests/unit/test_vca_dev.py -q`
Commit: `feat(checks): probes behind an allow-list`

### Task 4: P1 policy
Files: create `src/vca/checks/policy.py`, test `tests/unit/test_checks_policy.py`
Consumes: `intent.parse_intent`, `Sot`, `Reader`, `FabricLock`
Produces: `check_p1(raw_intent: dict, sot, reader, lock_path) -> CheckResult` with reason codes
`invalid_intent`, `not_a_leaf`, `uplink_port`, `not_a_host_port`, `vlan_in_use`, `vni_in_use`,
`rt_in_use`, `name_in_use`, `no_such_service`, `too_many_devices`, `locked`
Tests: S09 `vlan_in_use`, S10 `not_a_leaf`, S11 `uplink_port`; a VNI on a device but not in the SoT is
`vni_in_use`; a held lock is `locked`; a valid intent passes with evidence of what was compared.
Verify: `uv run pytest tests/unit/test_checks_policy.py -q`
Commit: `feat(checks): P1 schema and policy with reason codes`

### Task 5: Fabric snapshot
Files: create `src/vca/checks/snapshot.py`, test `tests/unit/test_checks_snapshot.py`
Consumes: `Reader`, `sot`
Produces: `take(reader, fabric, nodes) -> dict` (sessions with last-established, IMET counts per VNI, MAC
table sizes per MAC-VRF, route counts per network instance, config hash per network instance, commit ids),
`save(snapshot, run_dir) -> Path` writing `run/snapshots/<id>.json`, `load(path) -> dict`
Tests: from the service fixtures: counts and hashes are the literal values in the fixture; save then load
round-trips; load of a missing or foreign file raises SnapshotError.
Verify: `uv run pytest tests/unit/test_checks_snapshot.py -q`
Commit: `feat(checks): fabric snapshot`

### Task 6: Pre-checks
Files: create `src/vca/checks/precheck.py`, test `tests/unit/test_checks_precheck.py`
Consumes: `check_p1`, `scope.check_scope`, `snapshot.take`
Produces: `expected_sessions(fabric, node)`, `run_pre(raw_intent, sot, device_diffs, reader, run_dir)
-> list[CheckResult]` for P1, P3, P4, P5
Tests: baseline fixtures pass P4; one session not established fails P4 naming it; touch_underlay diffs fail
P3 with `out_of_scope`; an unreadable switch fails P5.
Verify: `uv run pytest tests/unit/test_checks_precheck.py -q`
Commit: `feat(checks): pre-checks P1, P3, P4 and P5`

### Task 7: Post-checks
Files: create `src/vca/checks/postcheck.py`, test `tests/unit/test_checks_postcheck.py`
Consumes: `CheckResult`, `poll`, `Prober`, snapshots
Produces: `EXPECT` table, `run_post(intent, changeset, sot, reader, prober, baseline, change_id, started)
-> list[CheckResult]` for C1 to C7 (C4 before C5; C6 only for tenant intents)
Tests: service fixtures pass C1 to C7 for web create; rt_mismatch-style IMET count 0 fails C3 with the count
as evidence; delete expects no IMET and failed pings; a foreign commit on leaf3 fails C7 naming leaf3; a
newer last-established on an untouched session fails C7.
Verify: `uv run pytest tests/unit/test_checks_postcheck.py -q`
Commit: `feat(checks): post-checks C1 to C7`

### Task 8: `vca verify` CLI
Files: create `src/vca/cli/vca.py`, add `vca` to `[project.scripts]`, test `tests/unit/test_vca_cli.py`
Consumes: `run_pre`, `run_post`, `snapshot.load`
Produces: `vca verify pre <intent.yaml>`, `vca verify post <intent.yaml> --baseline <snapshot>
[--change-id ID --started TIME]`, a table of id, status, summary; exit 1 when any check fails
Tests: the table renders each status; a missing snapshot file exits 1 with a clear message.
Verify: `uv run pytest tests/unit/test_vca_cli.py -q`
Commit: `feat(cli): vca verify pre and post`

### Task 9: Lab check
Files: create `tests/lab/test_p6_checks.py`, Makefile `check-p6`
Consumes: everything above
Produces: Phase 6 checks 1 to 5
Tests: the five checks of the spec; module ends with `vca_lab.reset`.
Verify: `make check-p6`
Commit: `test(lab): phase 6 checks`
