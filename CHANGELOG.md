# Changelog

## 1.0.0 (2026-12-20)

### Phase 12: Docs and release
- `README.md` follows Section 7.2: summary, demo image, architecture and lifecycle diagrams, topology,
  checks, the MCP tool table, results, quick start, design decisions, limits and related work.
- `docs/architecture.md` (components, lifecycle, states, MCP tools, A2A contracts), `docs/runbook.md`
  (start, stop, reset, the simulator, logs, NEEDS_ATTENTION, after a WSL restart) and `docs/demo.md`
  (D1 to D10).
- `vca-report docs` writes the MCP tool table from `catalog.py` and the state diagram from
  `statemachine.py` into the docs; a test fails if they fall behind. Generated blocks use named markers.
- `vca-report build` also fills the README's results block. `vca-report image` draws
  `docs/img/demo.svg` from a lab run's records. `vca-report links` checks every relative link.
- `vca show` lists a change's states in the order they happened. It used to sort them by name.
- `make check-p12`. Version 1.0.0.

### Phase 11: Simulator, CI end-to-end and report
- `vca-sim up` and `vca-sim down` run a simulated fabric in one process: five switches with gNMI
  (Get, Set, Commit Confirmed) and JSON-RPC (validate, diff) on 127.0.0.1 behind a throwaway CA, and
  a fabric model that derives BGP sessions, IMET destinations, MACs, routes and pings from their
  config. The baseline config was recorded from the lab without /system.
- `VCA_SIM=run/sim/fabric.json` points the device clients and the probe at it. Without it nothing
  changes.
- `vca-corpus run --backend sim` runs the 16 scenarios on the simulator in `run/sim-root`, so the
  lab's `sot/` and change records stay as they are. S02's rollback window is 5 s there, and only there.
- `tests/e2e_sim`: the Phase 9 flow and S02 and S16 on the simulator, with every process checked
  gone at teardown. A parity test compares the simulator's answers with the recorded lab fixtures.
- `vca-report build` writes the generated section of `docs/results.md` and `run/report/index.html`.
  Corpus runs now record their backend in `metrics.json`.
- `make ci` adds the end-to-end tests and the sim corpus, and CI runs both. `make check-p11`.

### Phase 10: Failure scenarios, drain, drift and the corpus on the lab
- The 16 Appendix A scenarios as `corpus/scenarios/S01..S16-*.yaml`.
- `vca-corpus run --backend lab` runs them in order through the change agent and writes one result per
  scenario, `metrics.json` (drain loss, timings) and a final snapshot to `run/corpus/<UTC time>/`. It resets
  the fabric before and after, even when a scenario fails.
- `vca-corpus score [--require-all]` prints PASS or FAIL per scenario with what differed.
- Drift: fabric-ro `find_drift` compares every switch with the source of truth leaf by leaf, and
  `vca drift` reports the switch and path of anything added, changed or removed by hand.
- A confirmed drain is kept in `sot/drained.yaml` until the undrain, so P4 and the post-checks of later
  changes expect that spine's sessions down. Before, no change could follow a drain, the undrain included.
- P2's reason is now `device_validation`, as Appendix A names it.
- `make check-p10` and `make corpus`.

### Phase 9: Change agent, approvals, operator CLI and brains
- VCA Change Agent on 127.0.0.1:8301 (A2A, streaming) runs the 3.11 state machine: brain, `plan_change`,
  the verifier's pre-check, then a wait for an approval that quotes the plan hash before apply, post-check
  and confirm or cancel. Every move goes to `run/changes/<id>/record.json`, with one trace id per change.
- No answer within `VCA_APPROVAL_TIMEOUT` (300 s, 10 s in the corpus) expires the change. Before it takes
  new work, the agent settles any change a stopped agent left in flight.
- The scripted brain reads the Appendix A.3 sentences. The Claude brain (`claude-haiku-5-5`) gets only the
  read-only fabric-ro tools and a forced `submit_intent`, and logs token use to `run/usage.jsonl`.
- `vca change`, `approve`, `reject`, `status`, `show`, `list` and `drift`.
- `make services-up` also starts the change agent, and `make secrets` creates an empty
  `.secrets/anthropic_api_key`. fabric-rw's write state moved to `apply.json`.

### Phase 8: Verifier agent (A2A)
- VCA Verifier on 127.0.0.1:8302 (a2a-sdk, JSONRPC 1.0) answers pre-check and post-check requests with one
  verdict artifact, reading the fabric only through fabric-ro and probe.
- A pre-check is refused unless its plan hash matches the stored plan and the plan still hashes to it.
- The verifier never loads the write-side code; a unit test checks that in a fresh interpreter.
- probe `ping` can send the 1472-byte don't-fragment packet C4 needs; `make services-up` also starts the
  verifier.

### Phase 7: MCP servers
- fabric-ro (8202), fabric-rw (8201) and probe (8203) on 127.0.0.1, each refusing a token issued for
  another server (401) or without its scope (403), and any Host but 127.0.0.1 (421).
- Every tool takes its title and all four hints from `mcp_servers/catalog.py`, and a test checks what
  `tools/list` sends against it.
- `apply_change` needs the approval token for the plan hash, works once, and refuses a plan that failed P1
  or P2 or was edited after it was hashed. Every write is commit confirmed.
- `make secrets` also writes `.secrets/mcp_tokens.json`; `make services-up` and `services-down` start and
  stop the servers.

### Phase 6: Verification engine and probes
- `checks/policy.py` is P1: the intent against the SoT and what the leaves really hold, with reason codes.
- `checks/snapshot.py` saves the fabric before a change (sessions, IMET, MAC and route counts, a config hash
  per network instance, the last commit id and the SoT services) to `run/snapshots/<id>.json`.
- `checks/precheck.py` runs P1, P3, P4 and P5; `checks/postcheck.py` runs C1 to C7 inside the rollback
  window, polled every 2 s for up to 45 s, with one table of expectations per intent type.
- `checks/probe.py` pings only lab hosts and addresses from `sot/fabric.yaml`.
- `vca verify pre <intent.yaml>` and `vca verify post <intent.yaml> --baseline <snapshot>`.

### Phase 5: Intent models, renderer and the diff-scope guard
- `intent.py` models the seven intent types (pydantic, discriminated on `type`); `schemas/intent.schema.json`
  is generated from them.
- `render/services.py` turns an intent and the SoT into a ChangeSet of gNMI ops; `changeset.py` sorts it and
  hashes the plan with RFC 8785 JSON.
- `render/scope.py` reads each device's own diff and refuses any line outside what the intent may change.
- `vca-dev render` and `vca-dev apply-raw` (commit confirmed, ping, then confirm or cancel). On the lab, web,
  app and tenant-a work end to end, and draining spine1 leaves one next hop.
- `vca-lab reset` takes the fabric back to the baseline in one confirmed change as `vca-rw`.

### Phase 4: Confirmed transactions and crash safety
- `device/tx.py` writes a change to several devices as gNMI commit-confirmed Sets named by the change id,
  cancels the ones already written when one fails, and holds a PID lock file so only one change runs.
- Reconciliation at start settles changes left in flight after a crash, from each device's commit list
  and its config before and after the change.
- A JSON-RPC confirm-timeout fallback, off by default.
- `sim/gnmi_server.py`, a small TLS gNMI simulator that answers commit confirmed the way SR Linux 26.7.2
  did on the lab. Measured there: a 30 s window reverted after 29.9 s, and after `kill -9` the devices
  reverted on their own.

### Phase 3: Device layer
- gNMI client (Get, Set, Subscribe) and JSON-RPC client (get, validate, diff, set) with TLS verified
  against the lab CA.
- `src/vca/paths.py` lists every SR Linux path the code reads; `vca-dev paths verify` reads them all on
  the lab and `vca-dev record` saves fixtures for the unit tests.

### Phase 2: Source of truth and baseline fabric
- `sot/` describes the fabric; `vca-lab secrets` and `vca-lab startup` render startup configs from it.
- `make lab-up` deploys five SR Linux switches, four hosts and an FRR WAN router with an EVPN-VXLAN
  underlay and overlay that come up healthy.

### Phase 1: Python project, tooling, CI and gNMI stubs
- Locked project on Python 3.14 and uv 0.13.15, with every version from Section 4.2 of the spec.
- gNMI protos vendored from openconfig/gnmi v0.14.1; `make protos` generates stubs that carry the Commit
  Confirmed extension.
- Unit tests for the stubs and for repo hygiene, ruff, and GitHub Actions CI.

### Phase 0: Preflight and repo bootstrap
- `scripts/preflight.sh` checks the laptop for the lab and only reports.
- `.gitignore` keeps CLAUDE.md, secrets and generated files out of git.
