# Phase 10 plan: failure scenarios, drain, drift and the corpus on the lab

Goal: run the 16 Appendix A scenarios on the lab through the change agent and score them, with drift
detection, drain loss and timings.
Spec: PROJECT_SPEC.md Phase 10, Appendix A, Sections 3.10 to 3.16.
Constraints: versions of Section 4.2, no new dependency (a new console script `vca-corpus` is not one).
Hard rules 3 to 7 of CLAUDE.md. Unit tests use recorded fixtures only. The corpus approval timeout is
10 s (VCA_APPROVAL_TIMEOUT=10). Faults need VCA_FAULT and VCA_LAB_FAULTS=1 in fabric-rw's environment.
Review focus:
1. Drift right after S03 to S08 must find nothing on any switch; only the hand-set description on S16.
2. S02 kills the change agent between apply and post-check; restarting it must end ROLLED_BACK_BY_DEVICE
   and free fabric-rw's lock, with no commit left pending.
3. "Device writes: no" must hold for S09 to S15 by commit list and by config hash.
4. A run that fails half way must still reset the fabric, clear sot/services/ and stop the services it
   started, or every later phase check fails.
5. S16's manual edit is the only plain write in the project; it happens only in the lab backend.

## Decisions
1. Drift compares in code, not with JSON-RPC diff: vca-ro may not run diff (decision 30) and the
   verifier holds no fabric-rw token. A gNMI Get returns only configured leaves (reset relies on it),
   so both sides flatten to leaf paths and compare exactly, both ways.
2. The expected side is the baseline (host ports `admin-state enable`, `vlan-tagging true`; every
   default BGP group enabled; no other network instance, no vxlan1, no irb0) plus every service in
   sot/services/ rendered as a create, segments before tenants. Drains are not in sot/, so a drained
   spine is drift until undrained.
3. Read scope per switch: each host port, irb0, tunnel-interface vxlan1, every network instance but
   default and mgmt, and the default BGP groups' admin-state. Nothing under mgmt or /system.
4. fabric-ro gets a read-only `find_drift` tool (catalog entry with title and hints); the verifier's
   `drift` kind calls it and answers one check per switch (id = switch, summary = the paths).
5. The drain ping runs through checks/probe.Prober in a thread of the runner (the runner already has
   Docker), not through the probe server: no client of the runner holds a probe token.
6. Timings per confirmed change from the record: intent to plan RECEIVED to PRECHECK, plan to approval
   PRECHECK to APPLYING, apply to verdict APPLYING to CONFIRMING, verdict to confirm CONFIRMING to
   CONFIRMED.
7. Device writes: the commit list of every switch before and after, and a hash of the config under
   /interface, /tunnel-interface, /network-instance and /routing-policy. Baseline after: the hash
   after equals the hash before the scenario.
8. S02 restarts only the change agent (services up starts only what is not running), so fabric-rw
   keeps its transaction and frees its lock on the agent's cancel_change.
9. The stretch l3_out (X01) is not built.

### Task 1: Drift comparison
Files: create `src/vca/checks/drift.py`, test `tests/unit/test_drift.py`, fixture
`tests/fixtures/srl-26.7.2/drift/<node>.json` recorded on the lab with web, app and tenant-a applied
by `vca-dev apply-raw`, then `vca-lab reset`.
Produces: `reads(fabric, node, instances) -> list[str]`, `expected(sot, node) -> dict[str, object]`,
`running(snapshot) -> dict[str, object]`, `compare(node, expected, running) -> list[Finding]`,
Finding(device, path, change: added|removed|changed, expected, running).
Tests: the recorded fabric with its SoT has no finding on any switch; the baseline SoT against the
reset reads has none; a description on leaf2 ethernet-1/1 is one `added` finding at
`/interface[name=ethernet-1/1]/description`; a changed vlan id is `changed`; a missing subinterface is
`removed`; a disabled spine BGP group is `changed`; reads never name mgmt.
Commit: `feat(checks): drift against the source of truth`

### Task 2: find_drift on fabric-ro and the verifier's drift kind
Files: change `src/vca/mcp_servers/{catalog,fabric_ro}.py`, `src/vca/agents/verifier/{executor,app}.py`;
tests `tests/unit/test_mcp_fabric_ro.py`, `tests/unit/test_mcp_tool_metadata.py`,
`tests/unit/test_brain_claude.py`, `tests/sim/test_verifier.py`.
Produces: fabric-ro `find_drift() -> Drift(findings, in_sync)`; verifier `{kind: drift}` completes
with PASS or FAIL and one check per switch; the card lists the drift skill.
Commit: `feat(verifier): drift`

### Task 3: Scenario files
Files: create `corpus/scenarios/S01..S16-*.yaml`, `src/vca/corpus/{__init__,scenarios}.py`, test
`tests/unit/test_corpus_scenarios.py`.
Produces: `Scenario` (id, title, request, env, approval, action, requires, expect: final_state,
checks {id: pass|fail}, reasons, device_writes true|false|null, baseline_after, drift), `load_all(folder)`.
Tests: 16 in order S01 to S16; counts 6 confirmed, 2 rolled back, 7 rejected or expired, 1 drift;
every request parses with the scripted brain; env holds only known faults; requires names earlier ids.
Commit: `feat(corpus): the 16 scenarios`

### Task 4: Scorer
Files: create `src/vca/corpus/scorer.py`, test `tests/unit/test_corpus_scorer.py`.
Produces: `score(scenario, result) -> Score(id, passed, problems)`, `score_run(run_dir) -> list[Score]`.
Tests: each expectation field makes a mismatching result fail with a named problem; a matching result
passes; a missing result fails.
Commit: `feat(corpus): scorer`

### Task 5: Runner and lab backend
Files: create `src/vca/corpus/runner.py`, test `tests/unit/test_corpus_runner.py`.
Produces: `run(root, backend, scenarios, out_dir, agent) -> Path` writing `<id>.json` per scenario and
`metrics.json`; `LabBackend`; `timings(record) -> dict`.
Tests (fake backend and agent): scenarios run in order; services restart only when env changes;
approve, reject, wrong_hash then none, and none each send what they should; S02 kills after apply and
restarts; S06 records loss; S16 edits then asks for drift; a failure still resets and stops services.
Commit: `feat(corpus): runner`

### Task 6: vca-corpus command
Files: create `src/vca/corpus/cli.py`, change `pyproject.toml`, test `tests/unit/test_corpus_cli.py`.
Produces: `vca-corpus run --backend lab [--only ID]`, `vca-corpus score [--run DIR] [--require-all]`.
Commit: `feat(corpus): vca-corpus`

### Task 7: Phase 10 lab check
Files: create `tests/lab/test_p10_corpus.py`; change `Makefile` (check-p10).
Check: 16 of 16 match, the 7 rejected show zero writes, the 2 rolled back end at baseline, metrics.json
holds the drain loss and the timings.
Commit: `test(lab): phase 10 checks`
