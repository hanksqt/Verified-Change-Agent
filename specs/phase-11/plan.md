# Phase 11 plan: simulator, CI end-to-end and report

Goal: the same agents, MCP servers and corpus run on a GitHub runner against a simulated fabric, and
the results become a report (PROJECT_SPEC.md Section 5, Phase 11; Section 6).
Spec: PROJECT_SPEC.md Phase 11, Sections 6.1 to 6.4, Appendix A.
Constraints: Python 3.14, pinned versions only (Section 4.2), no new dependencies. No test in CI may
need an API key, Docker or the lab. Never --skip-verify: the simulator has its own throwaway CA, and
the lab keeps lab/clab-vca/.tls/ca/ca.pem. Every simulated write is still Commit Confirmed. Kill every
subprocess on teardown, even after a failure.

Decisions:
1. One seam, `VCA_SIM`: when it names a file (run/sim/fabric.json, written by the simulator), the
   device clients and the probe use its addresses and CA; otherwise nothing changes. The file holds,
   per switch, a gNMI and a JSON-RPC address on 127.0.0.1, plus the CA path and the control URL.
2. The simulator's baseline config is recorded once from the lab: the config of /interface,
   /network-instance, /tunnel-interface and /routing-policy per switch, as vca-ro, saved under
   src/vca/sim/baseline/<node>.json (package data, so CI has it). /system is never recorded, so no
   password hash is ever in the repo.
3. `sim/fabric_model.py` is pure: configs of all five switches plus the SoT plus a small memory
   (learnt MACs, session history) in, catalog-format state out. It models what Phases 5 and 6 saw:
   sessions up unless a spine's groups are disabled; IMET destinations are the other leaves holding
   the VNI with a matching route target; MACs appear after a ping; IP-VRF routes are the subnets of the
   segments the tenant joins; a ping works when both ends share a working segment, or a working tenant,
   and at least one spine is up.
4. JSON-RPC in the simulator: validate (a few real rules, the VNI range message as recorded on 26.7.2),
   diff (SR Linux CLI text that render/scope.diff_changes parses to the same paths), set with
   confirm-timeout, tools confirmed-accept and confirmed-reject. Only what the code calls.
5. One process, `python -m vca.sim` (`vca-sim up` and `vca-sim down`, pid file in run/pids/), serves
   all five switches and a control endpoint (ping, hand edit) for the probe helper and the corpus.
6. Pings in the simulator run `python -m vca.sim.ping`, which prints the lines real ping prints
   ("64 bytes from", "no answer yet for icmp_seq=N", "N packets transmitted, M received"), so the probe
   server and Prober parse it unchanged.
7. The sim's rollback window is 5 s for S02 (`VCA_ROLLBACK_SECONDS`, honored only with VCA_SIM).
8. `vca-report build` writes the generated section of docs/results.md and one self-contained
   run/report/index.html from the newest corpus run.

Review focus:
1. A sim run leaves no process behind, even when a test fails halfway.
2. Without VCA_SIM, every device call still goes to the lab with the lab CA (no silent fallback).
3. S01 (route targets differ) fails C3 and C4 in the sim for the same reason it fails on the lab.
4. S02 in the sim: the change agent is killed, the 5 s timer expires, the restart reports
   ROLLED_BACK_BY_DEVICE and frees the lock.
5. The sim's diff text gives P3 the same token paths as the lab's recorded diffs (diffs.json).

### Task 1: The VCA_SIM seam
Files: change `src/vca/cli/vca_dev.py`, `src/vca/checks/probe.py`; create `src/vca/sim/target.py`; test
`tests/unit/test_sim_target.py`.
Produces: `target.load(env) -> SimTarget | None`; gnmi_client, jsonrpc_client, lab_ca and Prober argv
follow it.
Tests: no VCA_SIM gives the lab address and lab CA; VCA_SIM gives the sim addresses and CA; a VCA_SIM
file that is missing or malformed is an error, never a fallback to the lab.
Commit: `feat(sim): VCA_SIM seam`

### Task 2: Baseline config and fabric model
Files: create `src/vca/sim/baseline/*.json`, `src/vca/sim/fabric_model.py`; test
`tests/unit/test_fabric_model.py`.
Produces: `state(configs, fabric, memory) -> {node: {catalog name: updates}}`, `ping(...) -> bool`.
Tests: baseline sessions all established; a drained spine's sessions are down with a new transition on
undrain; web on leaf1 and leaf2 gives 1 IMET destination each; rt_mismatch gives 0; MACs only after a
ping; tenant routes; h1 to h2 works only with web, through either spine, not with both drained.
Commit: `feat(sim): fabric model`

### Task 3: Simulated switches over gNMI and JSON-RPC, one process
Files: change `src/vca/sim/gnmi_server.py`; create `src/vca/sim/jsonrpc_server.py`,
`src/vca/sim/__main__.py`, `src/vca/sim/ping.py`; test `tests/sim/test_sim_fabric.py`.
Tests: Get of every catalog pattern parses with values.entries; validate refuses VNI 16777216 with the
recorded message; diff of each diffs.json intent parses to the same diff_changes as the recording;
confirm-timeout set then reject restores the config; ping helper output parses with COUNTS; `vca-sim
down` kills the process.
Commit: `feat(sim): simulated fabric`

### Task 4: Fixture parity
Files: test `tests/sim/test_fixture_parity.py`.
Tests: for every baseline catalog pattern recorded in tests/fixtures/srl-26.7.2/gnmi, the simulator's
answer has the same entry keys and every leaf the catalog names that the recording has.
Commit: `test(sim): fixture parity`

### Task 5: Corpus on the simulator
Files: change `src/vca/corpus/runner.py`, `src/vca/corpus/cli.py`, `src/vca/mcp_servers/fabric_rw.py`;
test `tests/unit/test_corpus_runner.py`, `tests/e2e_sim/test_corpus_sim.py`.
Produces: `vca-corpus run --backend sim`.
Tests: SimBackend starts and stops the simulator; S02 waits for the 5 s timer; 16 of 16 in the sim.
Commit: `feat(corpus): sim backend`

### Task 6: End-to-end flow on the simulator
Files: create `tests/e2e_sim/conftest.py`, `tests/e2e_sim/test_flow.py`.
Tests: the Phase 9 flow (show the plan, reject, expire, approve with the shown hash and ping) against
the simulator, every process killed at teardown.
Commit: `test(e2e): phase 9 flow on the simulator`

### Task 7: Report
Files: create `src/vca/report/__init__.py`, `src/vca/report/build.py`, `docs/results.md`; change
`pyproject.toml`; test `tests/unit/test_report.py`.
Produces: `vca-report build [--run DIR]`.
Tests: matrix, timings and drain from a recorded run; the generated section is replaced, the rest of
docs/results.md kept; index.html has no external reference.
Commit: `feat(report): vca-report build`

### Task 8: CI and the phase check
Files: change `Makefile` (ci, check-p11), `.github/workflows/ci.yml`, README, CHANGELOG,
docs/decisions.md.
Check: `make ci` runs lint, protos, unit and sim, e2e_sim and the sim corpus with --require-all;
`make check-p11` runs make ci with Docker stopped, then vca-report build.
Commit: `ci: e2e and corpus on the simulator`
