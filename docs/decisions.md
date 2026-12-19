# Decisions

Rows 1 to 16 come from Appendix C of PROJECT_SPEC.md. Rows 17 onward were made while building; each names the
phase, what was decided, why, and what it costs if it turns out wrong.

## Design decisions (Appendix C)

| # | Decision | Why | Rejected alternative |
|---|---|---|---|
| 1 | SR Linux | Free container image, full gNMI and JSON-RPC, Commit Confirmed, EVPN; matches your Nokia DCF cert | FRR-only fabric (no gNMI write path); Arista cEOS (registration needed) |
| 2 | Agents and MCP servers on the WSL host | Saves memory for five SR Linux nodes; mirrors a NOC automation server | Containers for every agent |
| 3 | Generated gNMI stubs | Needed for the Commit extension | pygnmi (no extension); shelling out to gnmic (harder to test, kept as a cross-check) |
| 4 | gNMI for writes, JSON-RPC for `validate` and `diff` | gNMI is the standard write path; `validate` and `diff` are device-native dry runs that gNMI lacks | JSON-RPC for everything (less standard) |
| 5 | Commit Confirmed on every write | The device rolls back even if every process dies | Client-side rollback only |
| 6 | Model proposes, code disposes | Deterministic, testable config; the model's worst case is a rejected plan | Letting the model call write tools or write config |
| 7 | Separate verifier agent with read-only credentials | Separation of duties, enforced by the switch | Checks inside the change agent |
| 8 | Approval bound to a plan hash, through A2A `INPUT_REQUIRED` | No approving one plan and applying another; standard A2A state | Approve by change id only |
| 9 | Diff-scope guard from device `diff` | Catches renderer bugs that are valid config | Trusting the renderer |
| 10 | Blast radius by snapshot comparison | Detects collateral damage cheaply | No collateral check |
| 11 | eBGP underlay, iBGP EVPN overlay with spine RRs | The design taught in the SR Linux tutorials and common in data centers | OSPF underlay; eBGP overlay |
| 12 | Static bearer tokens via the SDK's `TokenVerifier` | Real scope checks without running an authorization server | No auth; full OAuth |
| 13 | YAML source of truth in git | Reviewable, diffable, zero services to run | NetBox (more memory, a stretch for later) |
| 14 | Simulator for CI | Tests the workflow on every push without Docker | Lab-only testing |
| 15 | Scripted brain for the corpus | Results measure the system, not model mood | LLM-only |
| 16 | Python 3.14, uv 0.13.15 | Same toolchain as your first project; all packages ship 3.14 wheels | Mixing versions between projects |

## Build decisions

| # | Phase | Decision | Why | Cost if wrong |
|---|---|---|---|---|
| 17 | 0 | The preflight skills check looks for `skills/<name>/SKILL.md` under `~/.claude/skills` and `~/.claude/plugins/synced`, not only `ls ~/.claude/skills` (task 9) | Claude Code loads Hank's skills from synced plugins; `~/.claude/skills` holds only the sync folder, so the literal check would always warn. `.trash` and `cache` are skipped because they are not loaded | A skill loaded from another place would show as a false WARN |
| 18 | 0 | WSL memory raised to `memory=12GB` in `.wslconfig` (11.7 GiB total in WSL, 10.9 GiB available, Memory now PASS); Windows has 15.8 GB. Phase 2 measures real per-node memory with `docker stats` | The full profile needs about 10 GiB available; the first preflight run warned at 9.0 GiB under `memory=10GB` | Windows keeps under 4 GB, so it may slow down while the full lab runs; the mini profile is the fallback |
| 19 | 1 | `src/vca/device/_gen/__init__.py` is tracked; every other file in `_gen/` is ignored | Section 8.2 and Phase 1 task 6 track that one file so the package exists before generation. CLAUDE.md hard rule 1 ("never commit `src/vca/device/_gen/`") is read as covering the generated stubs, not this empty file | None found: the file is empty |
| 20 | 1 | Build backend `uv_build>=0.13.15,<0.14`, with `module-name = "vca"` | Section 4.2 names no backend, but the `vca-*` scripts need an installed package. This is uv's own backend, in the same range Agent-Traffic-Gateway uses | One extra build-time package outside Section 4.2 |
| 21 | 1 | All Section 4.2 runtime and dev packages are pinned and locked in Phase 1, but each `[project.scripts]` entry is added in the phase that creates its module | One resolution, done once, matches "no upgrades mid-build". An entry point to a module that does not exist yet would install a command that fails | None found |
| 22 | 1 | CI and `make ci` run Section 6.3 steps 1 to 6 for now; steps 7 (`pytest -m e2e_sim`) and 8 (corpus) are added in the phase that builds them | pytest exits 5 when no test is selected, and `vca-corpus` does not exist yet, so CI would fail on code that is not due | None found: the steps come back with their code |
| 23 | 1 | `tests/conftest.py` adds the marker named by a test's folder (`tests/unit` adds `unit`, and so on) | A test file without a marker would never run under `-m "unit or sim"` and nobody would notice | None found |
| 24 | 1 | `exclude-newer = "2026-12-18T00:00:00Z"` in `[tool.uv]` | A fresh resolve on December 19 picked starlette 1.11.1, but Section 4.2 locked 1.10.0. Resolving as of the day after the verify date reproduces the verified set | Any package added later also resolves as of that date, so a newer release would need this date moved, as a recorded change |
| 25 | 2 | Measured on the full lab, December 19: each SR Linux node uses 1.79 to 1.88 GiB (cgroup `memory.current`; `docker stats` shows 0B for them), hosts 3 to 10 MiB, wan1 32 MiB. The full lab takes about 9.1 GiB, leaving 2.0 GiB free under `memory=12GB` | Section 1.6 asked for the real number | The full lab fits with little headroom; the mini profile is the fallback |
| 26 | 2 | The preflight memory item adds back the memory the running vca lab already uses | Otherwise `make check-p0` fails whenever the lab is up, although the laptop can run it | The figure includes page cache, so it reads slightly high |
| 27 | 2 | The Phase 2 container check counts `clab-vca-<node>` names and ignores Containerlab's `-netns` helpers | Containerlab 0.83 labels those helpers `containerlab=vca` too | None found |
| 28 | 2 | The fabric file is `sot/fabric.yaml` (Section 4.1 and Phase 2 task 1), not `lab/fabric.yaml` as Section 3.4 says | Two sections disagree; the repo layout and the phase task agree with each other | None found |
| 29 | 3 | `pathparse.to_string` writes keys sorted by name; string round trips are exact for that canonical form, Path round trips always | Python protobuf maps do not keep insertion order (1 of 200 tries kept it) | A path printed for a person may list keys in another order than written |
| 30 | 3 | `vca-ro` cannot run JSON-RPC `diff` or `validate` on 26.7.2 (tested December 19). Phase 7 uses the Section 3.12 rule 7 fallback for `diff_changeset`: a diff computed in code from a gNMI Get | Answers the Phase 7 [verify] item; fabric-ro stays read-only | The in-code diff must match what the device would compute |
| 31 | 3 | The JSON-RPC `cli` method is refused for `vca-rw` (no `cli` service). The Phase 10 reset needs another way to revert to `clab-initial` | Found in Phase 3; the decision belongs to Phase 10 | Phase 10 design |
| 32 | 3 | `vca-dev paths check-yang` (a MAY) is not built | Every pattern is proven on the live node by `vca-dev paths verify` and the Phase 3 check | A pattern typo is caught on the lab, not in CI |
| 33 | 3 | `sot.switch_roles` is the one place that says which switch is a spine or a leaf (side a or b of underlay links); the renderer and the lab tests use it | Three copies of the same rule existed | None found |
| 34 | 4 | [verify] answered: SR Linux 26.7.2 refuses a second commit request and a plain Set while a confirmed commit is pending with `ABORTED` "Cannot commit transaction (commit confirmed in progress)", not `FAILED_PRECONDITION`. Both codes map to `AbortedError`; the simulator answers `ABORTED` like the device | Phase 4 check 7, December 19, 2026 | None while the client maps both codes the same way |
| 35 | 4 | [verify] answered: a gNMI commit-confirmed Set shows in `/system/configuration/commit` with `status unconfirmed` and `persist-id` equal to our commit id; `complete` after confirm, `failed` after cancel or timer expiry. Reconciliation matches on `persist-id` and decides on the config before and after, the status only breaks a tie | Measured on leaf1; better than matching on start time | A device that loses its commit list ends in NEEDS_ATTENTION |
| 36 | 4 | [verify] answered: `vca-rw` may run `confirmed-accept` and `confirmed-reject` (JSON-RPC `set` with `"datastore": "tools"`) although its role only reads `/system`. No RBAC rule added | Fallback check on leaf1 | None |
| 37 | 4 | `set_rollback_duration` restarts the timer from the call (a 10 s window extended to 20 s at 5 s reverted at 25.5 s); with nothing pending it is `ABORTED` "reset-timeout command ignored". `extend_all` allows one extension of at most 300 s | Measured on leaf1 | None |
| 38 | 4 | Measured on the lab: a 30 s window reverted 29.9 s after the last Set returned; cancel took 0.1 s; after `kill -9` the devices reverted 30.2 s after apply | Phase 4 checks 1, 3 and 5 | None |
| 39 | 4 | Reconciliation also settles `ROLLING_BACK`, cancels a commit still pending at restart (`ROLLED_BACK`), does nothing while a live process holds the fabric lock (its commits may be pending), and flags a record whose folder is not a change id as NEEDS_ATTENTION without asking any device | Records must not stay stuck in flight; a running change belongs to its process | None found |
| 40 | 4 | Check 7's plain Set deletes the ethernet-1/2 description, which is absent on the baseline, so it changes nothing even if a device accepted it (hard rule 4) | The spec's check needs a plain Set that the device refuses | None |
| 41 | 4 | The JSON-RPC fallback is chosen by the Device that `connect` returns (`JsonRpcDevice`); it cannot name its commit or move the timer, so `extend` is refused and status means any pending commit. Default stays gNMI; the setting is wired where connect is built (Phase 7) | No caller in Phase 4 | Reconciliation on the fallback relies on config alone |
| 42 | 4 | The simulator serves TLS with a throwaway CA and certificate made by the `openssl` CLI, so the client keeps verifying TLS in CI with no new dependency | Hard rule 5; Section 4.2 pins | CI runner needs `openssl` (present on ubuntu-24.04) |
