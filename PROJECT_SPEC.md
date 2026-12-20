# PROJECT_SPEC.md: Verified-Change-Agent

An AI change agent that runs a Nokia SR Linux EVPN-VXLAN fabric through MCP, coordinates with an independent verifier agent over A2A, writes to the devices with gNMI commit-confirmed transactions, and only keeps a change once pre-checks, live post-checks and a blast-radius check all pass.

| Field | Value |
|---|---|
| Owner | Hank (github.com/hanksqt) |
| Repo | `github.com/hanksqt/Verified-Change-Agent` |
| Local path | `~/code/Verified-Change-Agent` (WSL2 Ubuntu) |
| Spec date | December 17, 2026 |
| Spec type | Planning only. No prewritten code. Claude Code writes all code from this spec. |
| Lab name | `vca` (containers are named `clab-vca-<node>`) |
| Python package | `vca` |
| Language | Python 3.14 |
| Effort | About 27 part-time days, roughly 6 weeks (estimate, see Section 5) |

## How to use this spec with Claude Code

1. Put this file at the repo root as `PROJECT_SPEC.md`. Create the local `CLAUDE.md` from Section 8.1 first. It stays gitignored.
2. Work one phase at a time. Prompt pattern: "Implement Phase N of PROJECT_SPEC.md using my skills as Section 0 says. Run the phase check and show me the output."
3. A phase is done only when its check passes (`make check-pN`). Do not start Phase N+1 on a failing check. Commit after each passing check (`phase N: <title>`) and push.
4. Every version in Section 4.2 was verified on December 17, 2026 (PyPI, git tags of the upstream repos, vendor docs, a uv resolution run for Python 3.14, and an import and code generation test). Do not upgrade anything mid-build. If a pin stops installing, record the change in `docs/decisions.md`.
5. **[verify]** marks a device behavior that no document settles, so only a running node can answer it. After a second research pass on December 17, 2026, four remain, three in Phase 4 and one in Phase 7 (Appendix B.2). Claude Code tests each one where it appears, records the answer in `docs/decisions.md`, and uses the listed fallback if needed.
6. **[YANG 26.7.2]** marks a config or state path read from Nokia's official YANG models at tag v26.7.2 (github.com/nokia/srlinux-yang-models, rendered with `pyang -f tree`). Treat these as exact; the Phase 2 and Phase 3 checks still prove them on the live node.
7. **[verified by experiment]** marks something I ran during research (gNMI stub generation from the OpenConfig protos, a commit-confirmed SetRequest built with those stubs, SDK API names, the `AuthSettings` and `AccessToken` fields in mcp 2.3.0, dependency resolution).
8. MUST means required for the phase check. SHOULD means strongly recommended. MAY means optional.

## 0. Use the skills installed in Claude Code

Hank's skills are installed in Claude Code (WSL). Claude Code uses them automatically whenever they fit, without being asked. This table says when each one applies in this project.

| Skill | Use it in this project when | Phases |
|---|---|---|
| `spec-to-tickets` | At the start of each phase: cut that phase of this spec into a plan file of small tickets (`specs/phase-N/plan.md`). Keep the phase check as the final acceptance criterion | Every phase |
| `executing-plans` | Build the phase plan task by task, with its progress ledger, then the end-of-branch review and merge choice | Every phase |
| `test-first` | Every parser, renderer, guardrail, check and state machine transition gets a failing test first | 1 to 11 |
| `ponytail` | Keep each change as small as possible. Reuse the standard library, the generated gNMI stubs and the SDKs before adding code or dependencies | Every phase |
| `code-architecture` | Before writing code in Phase 1 (module boundaries), Phase 5 (service model and ChangeSet shape) and Phase 9 (change state machine) | 1, 5, 9 |
| `prove-it-works` | Before saying a phase is done: run the phase check, capture the output, and state what was and was not proven | Every phase |
| `bug-hunt` | Any failing check or flaky test: build one command that reproduces it first, then fix it and lock it with a test | Any |
| `diff-review` | Before every push and at the end of each phase branch | Every phase |
| `receiving-code-review` | When `diff-review` or Hank returns findings: verify each against the code, push back where wrong, fix one at a time | Any |
| `app-security-review` | Phase 7 (MCP servers with bearer tokens and device credentials), Phase 9 (API key, approvals), and before the v1.0.0 release | 7, 9, 12 |
| `security-scan` | After registering an MCP server in Claude Code (Phase 7, optional demo D10) and before making the repo public | 7, 12 |
| `network-bgp-diagnostics` | Only for the FRR side of the L3-out stretch (wan1). It parses Cisco IOS and FRR, not SR Linux, so for SR Linux BGP use the project's own checks | 10 |
| `session-handoff` | When a Claude Code session runs low on context in the middle of a phase | Any |
| `caveman-compress` | If `CLAUDE.md` grows past about 60 lines | Any |
| `humanizer` | README, docs prose, release notes, the resume bullets and talking points in Section 7 | 12 |
| `explain-codebase` | After release, to prepare to explain the design in interviews | After 12 |
| `plan-grill` | Only if Hank wants to change a decision in Appendix C before building | Before 1 |
| `llm-wiki` | Optional: keep SR Linux, EVPN and gNMI notes as a linked wiki while building | Optional |

Skills that do not apply here, so do not force them: `network-config-validation` and `cisco-ios-patterns` (Cisco IOS only), `netmiko-ssh-automation` (this project uses gNMI and JSON-RPC, never SSH screen scraping), `network-interface-health` (Cisco and Linux counters; SR Linux interface checks are part of this project's own verifier).

## Contents

1. Goal, problem, scope and non goals
2. Concept primer
3. Architecture, topology, addressing, services, agents, MCP tools, A2A contracts, checks and guardrails
4. Repo structure and verified stack
5. Build phases 0 to 12 (tasks, files, commands, watch outs, pass or fail check)
6. Test plan and GitHub Actions CI
7. Demo scenarios, README outline, resume bullets, interview talking points
8. Local `CLAUDE.md`, `.gitignore`
9. Appendix A: change scenario corpus
10. Appendix B: watch outs, research results and the four lab-only items, troubleshooting
11. Appendix C: decision log
12. Appendix D: cost estimate
13. Appendix E: references
14. Appendix F: spec acceptance checklist

## 1. Goal, problem, scope and non goals

### 1.1 Goal

Build an AI change agent that takes an operator's intent ("connect the web servers on leaf1 and leaf2 in VLAN 100"), turns it into a structured change, proves it is safe before touching the network, applies it to a live EVPN-VXLAN fabric with a device-side automatic rollback timer, proves it worked afterwards, and keeps it only if every check passes. A second, independent agent does the verification, so the agent that makes a change never grades its own work.

### 1.2 The problem

AI agents can now call network tools through MCP. Most published examples are read-only ("show me BGP neighbors") because write access is where the risk is. A model can misread an intent, a renderer can produce a config that is valid but wrong, and a change that passes device validation can still break forwarding or quietly hurt an unrelated service. NetOps teams already answer this for humans with change control: peer review, pre-checks, a maintenance window, commit-confirmed, post-checks and a rollback plan. This project gives an AI agent the same discipline, enforced in code rather than in the prompt:

1. The model proposes, the code disposes. The LLM turns language into a structured intent. It never writes device config and never calls a write tool directly. A deterministic renderer builds the config.
2. Separation of duties. The change agent and the verifier agent are separate processes with separate device credentials. The verifier's credentials are read-only.
3. Device-side safety net. Every write is a gNMI Set with the Commit Confirmed extension. If the agent crashes or the checks fail, SR Linux rolls the change back by itself.
4. Evidence. Every change produces a record: intent, plan, diffs, plan hash, approval, checks with their evidence, verdict.

### 1.3 What success looks like

| Outcome | Measure | Target |
|---|---|---|
| Safe changes land | Scenario corpus cases that should end CONFIRMED | 6 of 6 confirmed, with data-plane pings passing |
| Unsafe changes never touch a device | Cases that should end REJECTED or EXPIRED before apply | 7 of 7, zero device writes (checked in device commit history) |
| Bad changes are undone | S01 (fails verification) and S02 (change agent killed after apply) | 2 of 2 back to the baseline. S02's rollback is done by the devices themselves within the rollback window plus 10 s |
| No collateral damage | Blast-radius check on every confirmed change | Zero unrelated BGP session resets, zero changes to other services |
| Drift | S16: a manual edit on a switch | `vca drift` names the device and the path |
| Verification speed | Time from apply to verdict | Measured and published (a finding, not a target) |
| Maintenance safety | Spine drain with continuous ping | Packet loss measured and published |
| Reproducibility | CI runs lint, unit tests, a gNMI and JSON-RPC simulator and the whole scenario corpus with no Docker and no API key | Green on every push |

### 1.4 Scope (in)

1. A 10 node Containerlab lab: 2 SR Linux spines, 3 SR Linux leaves (one border leaf), 4 Linux hosts and 1 FRR WAN router (used only by the L3-out stretch).
2. A baseline fabric built from a YAML source of truth: eBGP underlay (IPv4 unicast, ECMP), iBGP EVPN overlay with both spines as route reflectors.
3. Five intent types: `l2_segment` (create, delete), `l3_tenant` (create, delete, symmetric IRB with an anycast gateway), `port_attach` and `port_detach`, `spine_drain` and `spine_undrain`, plus `l3_out` as a stretch.
4. A deterministic renderer from intent to SR Linux native YANG updates (a ChangeSet).
5. A device layer: gNMI (Capabilities, Get, Set with Commit Confirmed, Subscribe) from stubs generated from the OpenConfig protos, and SR Linux JSON-RPC (`validate`, `diff`, `get`, `cli`).
6. Guardrails: schema, policy, conflict, device validation and a diff-scope guard.
7. A verifier with pre-checks, post-checks (control plane, data plane, convergence) and a blast-radius check against a baseline snapshot.
8. Three MCP servers (fabric read-only, fabric read-write, data-plane probe) with scoped bearer tokens.
9. Two A2A agents (change agent, verifier agent) and an operator CLI. Human approval uses the A2A `INPUT_REQUIRED` state and is bound to a plan hash.
10. Brains for the change agent: scripted (deterministic, CI), Claude (`claude-haiku-5-5`), optional Ollama.
11. A 16 case scenario corpus, a scorer, timing metrics and a report.
12. CI with no Docker and no API key, using a fabric simulator that speaks gNMI and JSON-RPC.

### 1.5 Non goals

1. Production readiness, multi-user change scheduling, or a change advisory board workflow beyond one human approval.
2. MCP OAuth with a real authorization server. Bearer tokens are static lab tokens checked by the SDK's `TokenVerifier` hook.
3. Formal verification of the whole fabric (Batfish-style modelling). SR Linux is not a Batfish-supported platform; this project verifies on the live devices instead.
4. Multi-vendor support. SR Linux only (plus FRR as an external peer).
5. Building the fabric from zero with the agent. The baseline comes from startup configs; the agent manages services and maintenance on top.
6. The LLM writing device configuration. Ever.
7. IPv6 underlay, EVPN multihoming (ESI), and MPLS.
8. Telemetry dashboards (Prometheus or Grafana). Subscriptions feed the verifier only.

### 1.6 Constraints and assumptions

1. Windows laptop, WSL2 Ubuntu, Docker Engine inside WSL, Containerlab, no GPU. Same machine as Agent-Traffic-Gateway: bring that lab down first, because the two labs together will not fit in memory.
2. SR Linux needs roughly 1 to 2 GB of RAM per node (third-party estimate, measured in Phase 2). The full lab needs about 10 GB available to WSL. A `mini` profile (spine1, leaf1, leaf2, h1, h2) exists for machines with less.
3. Total Anthropic API spend under 1 USD with `claude-haiku-5-5` (Appendix D).
4. Fake data only. Tenant names and addresses are invented. Public example ranges: 198.51.100.0/24 (TEST-NET-2) for the WAN prefix.
5. The SR Linux container image is free to use with no registration or license, meant for learning, demo, test and CI.

### 1.7 How this builds on your repos instead of repeating them

| Your work | Reused | New here |
|---|---|---|
| Routing-Lab-as-Code | Containerlab topology as code, verifier script habits, BGP knowledge | EVPN-VXLAN overlay, SR Linux, gNMI instead of vtysh, automated change control |
| Network-Config-Compliance-Auditor | Golden baselines, drift | The golden config is rendered from intent and compared on the device with JSON-RPC `diff` |
| Agent-Traffic-Gateway | MCP 2026-07-28 and A2A 1.0 knowledge, trace context | Agents that write to a network, separation of duties, approvals through A2A `INPUT_REQUIRED` |
| Nokia DCF certification | SR Linux and data center fabric concepts | Hands-on gNMI, commit-confirmed and EVPN route verification |
| Zero One co-op (Palo Alto, XSOAR) | Change windows and playbooks | A playbook that verifies itself and rolls back on its own |

### 1.8 Closest existing projects and how this differs

| Project | What it does | How this differs |
|---|---|---|
| srl-labs/fcli | SR Linux fabric observability over gNMI with a web UI, CLI reports and an MCP server | Read-only reporting. This project writes changes, with commit-confirmed and independent verification |
| gNMIBuddy (Cisco DevNet code exchange) | Retrieves network information over gNMI and OpenConfig for LLMs through MCP | Read-only. No change workflow |
| gnmi-mcp-server (Go, built on gnmic) | Generic gNMI operations for AI assistants over MCP | Exposes raw gNMI to the model. Here the model never gets a raw write tool |
| Cisco Outshift multi-agent change validation (research and Cisco Live talks) | Agents plus a network digital twin validate changes before deployment | Open, lab scale, validates on the live devices with device-side rollback instead of a digital twin |
| Nokia EDA (commercial) | Intent-based, event-driven fabric automation | A small open project that shows the principles; not a competitor |

I am not sure whether fcli has added write operations since its current README; check before you claim it in an interview.

## 2. Concept primer

Read this before Phase 2. Every guardrail and check later depends on it.

### 2.1 The fabric: spine-leaf, underlay and overlay

1. **Underlay.** Plain IP routing between the switches. Each leaf has two /30 uplinks, one to each spine. eBGP runs on every uplink: both spines in AS 65100, each leaf in its own AS (65101, 65102, 65103). The only routes the underlay must carry are the loopbacks (`system0`) of every switch. ECMP over both spines gives two equal paths between any two leaves.
2. **VTEP.** On SR Linux the VXLAN tunnel endpoint address is the `system0.0` loopback. VXLAN packets between leaves are UDP (port 4789) from one leaf's `system0` to another's, routed by the underlay.
3. **Overlay.** EVPN (BGP address family L2VPN EVPN) carries the tenant information: which MACs, IPs and prefixes live behind which VTEP. It runs as iBGP in AS 65000 between the `system0` loopbacks, set with `local-as` on top of the eBGP underlay ASNs. Both spines are route reflectors, so each leaf has exactly two overlay sessions. Route reflectors do not change the BGP next hop, so the next hop of every EVPN route stays the originating leaf's VTEP.
4. **Why spines in one AS:** a path from leaf1 through spine1 can never be learned back through spine2, because eBGP loop prevention drops paths that contain the receiver's own AS. That prevents valley paths during failures.

### 2.2 EVPN-VXLAN building blocks

| Term | Meaning in this lab |
|---|---|
| VNI | 24-bit VXLAN segment id carried in every VXLAN packet. L2 VNIs: 10100 (web), 10200 (app). L3 VNI: 50001 (tenant-a) |
| EVI | EVPN instance id used to derive route distinguishers. web 100, app 200, tenant-a 501 |
| RD | Route distinguisher, makes routes unique. SR Linux derives it automatically from router id and EVI unless set |
| RT | Route target, decides which instances import a route. Set explicitly: `target:65000:<VNI>` |
| MAC-VRF | SR Linux `network-instance` of type `mac-vrf`: a bridge domain (one per L2 segment) |
| IP-VRF | `network-instance` of type `ip-vrf`: a tenant routing table |
| IRB | Integrated routing and bridging interface (`irb0.<n>`) that gives a MAC-VRF a gateway into an IP-VRF |
| Anycast gateway | The same gateway IP and MAC on every leaf, so hosts keep their gateway when they move |
| Symmetric IRB | Routed traffic between subnets crosses the fabric in the L3 VNI: ingress leaf routes, egress leaf routes again |

EVPN route types you will verify:

| Type | Name | Sent when | What the verifier checks |
|---|---|---|---|
| RT3 | Inclusive Multicast Ethernet Tag (IMET) | As soon as `bgp-evpn` is enabled in a MAC-VRF | Every participating leaf has a flooding destination (multicast destination) for every other participating leaf. Count = participants minus 1 |
| RT2 | MAC/IP Advertisement | When a leaf learns a host MAC (and IP with ARP learning) | After a probe ping, the remote host MAC appears in the local MAC table as an EVPN-learned entry pointing at the remote VTEP |
| RT5 | IP Prefix | When an IP-VRF has prefixes to advertise | Each leaf's tenant route table has the remote subnets and host routes with the L3 VNI |

If route targets do not match between leaves, nothing errors: the routes are simply not imported. The service looks configured and does not work. That is exactly the failure that device validation cannot catch and post-change verification must (scenario S14).

### 2.3 SR Linux configuration model

1. Everything is YANG. The CLI, gNMI and JSON-RPC all see the same tree.
2. Datastores: `running` (active config), `candidate` (edits before commit), `state` (config plus operational values), `tools` (operational commands such as checkpoints and commit confirmation).
3. Interfaces: `ethernet-1/1` in YANG, `e1-1` in Containerlab link names. Subinterfaces: `ethernet-1/1.100`. Host-facing subinterfaces are `type bridged` with a VLAN encapsulation; uplinks are routed.
4. A `network-instance` is a routing or bridging context: `default` (underlay), `mgmt` (management, never touched), `mac-web`, `mac-app` (MAC-VRFs), `ipvrf-tenant-a` (IP-VRF).
5. VXLAN: `tunnel-interface vxlan1` with `vxlan-interface <index>`, each with `type bridged` (L2 VNI) or `type routed` (L3 VNI) and `ingress vni <n>`.
6. EVPN per instance: `protocols bgp-evpn bgp-instance 1` (admin-state, vxlan-interface, evi, ecmp) and `protocols bgp-vpn bgp-instance 1 route-target` (import and export RT).
7. Checkpoints: Containerlab creates a checkpoint named `clab-initial` once the startup config is applied. Reverting to it restores the baseline. The corpus uses that to reset the fabric.
8. Commit confirmed: a commit that rolls itself back unless accepted in time. Available in the CLI, in JSON-RPC (`confirm-timeout`, then `tools` `/system/configuration/confirmed-accept`, available since 23.3.2) and in gNMI through the Commit Confirmed extension.

The exact YANG leaves for each element are in Section 3.5.1, read from Nokia's 26.7.2 YANG models. Phase 5 task 4 still builds each service by hand on the node once and captures `info`, because that output is the golden file the renderer must match.

### 2.4 gNMI

| RPC | Use here |
|---|---|
| Capabilities | Connectivity check, supported encodings and models |
| Get | Snapshots of config and state for checks and baselines |
| Set | Every write. Updates, replaces and deletes in one SetRequest are one transaction on SR Linux: all of it is applied or none of it |
| Subscribe | ONCE for snapshots, STREAM ON_CHANGE for BGP session state during a change window |

Details that matter:

1. Port 57400 with TLS on the `mgmt` gRPC server. Containerlab creates a CA and per-node certificates in `lab/clab-vca/.tls/` and a TLS profile named `clab-profile`. Verify with that CA. Never use the insecure server Containerlab adds on port 57401.
2. Encoding `JSON_IETF`. Paths use the native SR Linux model. SR Linux supports an origin extension (`openconfig`, `native`, `cli`); this project uses native and leaves origin empty.
3. Paths are lists of elements with optional keys: `/interface[name=ethernet-1/1]/subinterface[index=100]`. Key values can contain `/` (as in `ethernet-1/1`), so a path parser MUST NOT split on slashes inside brackets.
4. **Commit Confirmed extension** (gNMI `gnmi_ext.proto`, field `commit = 4`): a `Commit` message with an `id` and one action. SR Linux documents support for version 0.1.0 of this extension.

| Action | Effect |
|---|---|
| `commit` (`CommitRequest` with `rollback_duration`) | Sent with the SetRequest that carries the change. Starts a confirmed commit that rolls back after the duration |
| `confirm` (`CommitConfirm`) | Sent in an otherwise empty SetRequest with the same id. Keeps the change |
| `cancel` (`CommitCancel`) | Rolls the change back now |
| `set_rollback_duration` | Extends or shortens the window of an ongoing commit |

5. The popular `pygnmi` package (0.8.15, last release March 2025) ships older gNMI stubs without the Commit extension [verified by experiment: its `Extension` message only has registered_ext, master_arbitration and history]. This project therefore generates its own stubs from `openconfig/gnmi` v0.14.1 with `grpcio-tools` [verified by experiment].
6. `gnmic` (v0.50.0) supports the same extension with `--commit-id`, `--commit-request`, `--commit-confirm`, `--commit-cancel` and `--rollback-duration`. It is the operator's debugging tool and the cross-check for the Python client in Phase 4.

### 2.5 SR Linux JSON-RPC

Endpoint `https://<node>/jsonrpc` on port 443 (same certificate as gNMI). Methods used:

| Method | Use here |
|---|---|
| `get` | Quick reads where gNMI is awkward (`get` cannot read the `tools` datastore) |
| `validate` | Pre-check P2: the device checks the exact change without applying it |
| `diff` | Pre-check P3 and drift detection: the device returns what would change compared with running |
| `set` with `confirm-timeout` | Fallback write path if the gNMI extension misbehaves |
| `set` on the `tools` datastore, path `/system/configuration/confirmed-accept` (or `confirmed-reject`) | Accept or reject a JSON-RPC confirmed commit |
| `cli` | Checkpoint revert for the corpus reset (`tools system configuration checkpoint clab-initial revert`) |

Each JSON-RPC `set` builds a private candidate, applies all commands in the request and commits them as one transaction.

### 2.6 MCP and A2A in this project

MCP (2026-07-28, Streamable HTTP, stateless) connects each agent to its tools. A2A (1.0, JSON-RPC binding) connects the operator to the change agent and the change agent to the verifier. The protocol details are the same as in Agent-Traffic-Gateway; the parts that matter here:

1. MCP tool annotations: every tool declares all four hints (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) as explicit booleans, plus a title (Section 3.12). Each hint is optional in the MCP spec and its default is the cautious or permissive guess (read-only false, destructive true, idempotent false, open world true), so a missing hint misdescribes most tools, and MCP scanners and app directories flag or reject tools with any hint missing. The read-write server is the only one with destructive tools.
2. MCP bearer tokens: the SDK's `TokenVerifier` hook returns an `AccessToken` with `client_id`, `scopes` and `resource` (the server the token was issued for, as in RFC 8707). Each server requires its scope (`fabric:read`, `fabric:write`, `probe:run`) and, with `validate_token_resource`, refuses tokens issued for another server.
3. A2A task states drive the change lifecycle: `TASK_STATE_WORKING` while planning, `TASK_STATE_INPUT_REQUIRED` while waiting for approval (the SDK's `TaskUpdater.requires_input`), `TASK_STATE_COMPLETED` when confirmed, `TASK_STATE_FAILED` when rolled back, `TASK_STATE_REJECTED` when blocked by a guardrail or the operator.
4. The operator continues an `INPUT_REQUIRED` task by sending a new message with the same `taskId` and `contextId`.
5. One W3C trace id per change: the change agent starts a span for the change, the MCP SDK puts `traceparent` in `_meta` of every tool call, and A2A calls to the verifier carry the `traceparent` header. The change record stores the trace id.

### 2.7 The change lifecycle, end to end

```
operator (vca CLI)        change-agent (A2A)          fabric-mcp rw/ro        verifier-agent (A2A)       SR Linux
  | SendMessage "intent" ->|                             |                          |                     |
  |                        | brain: text -> Intent        |                          |                     |
  |                        | render -> ChangeSet          |                          |                     |
  |                        | plan_change --------------->| JSON-RPC validate, diff --------------------->  |
  |                        | <------------- plan (diffs, plan hash)                  |                     |
  |                        | SendMessage precheck -------------------------------->  | P1..P5 via fabric-mcp ro
  |                        | <----------------------------------- verdict PASS + baseline snapshot id       |
  |<- INPUT_REQUIRED (plan, hash)                        |                          |                     |
  | "approve <hash>" ----->|                             |                          |                     |
  |                        | apply_change -------------->| gNMI Set + Commit{id, rollback 120 s} -----> each leaf
  |                        | SendMessage postcheck ----------------------------->    | C1..C7 (+ probe pings)
  |                        | <------------------------------------- verdict PASS or FAIL                    |
  |                        | PASS: confirm_change ------>| gNMI Set Commit{id, confirm} ---------------> each leaf
  |                        | FAIL: cancel_change ------->| gNMI Set Commit{id, cancel} ----------------> each leaf
  |<- COMPLETED or FAILED + change record artifact       |                          |                     |
```

If the change agent dies after apply and before confirm, nothing is sent and every leaf rolls back by itself when the window ends.

### 2.8 What happens in the fabric when `web` is created (packet walk)

1. The change creates on leaf1 and leaf2: subinterface `ethernet-1/1.100` (bridged, VLAN 100), `vxlan1.100` (bridged, VNI 10100), MAC-VRF `mac-web` containing both, `bgp-evpn` with EVI 100 and RT `target:65000:10100`.
2. Each leaf immediately sends an IMET (RT3) route to both spines. The spines reflect it to the other leaf. Each leaf now has one multicast destination (the other leaf's VTEP) for VNI 10100.
3. h1 (10.100.0.11) pings h2 (10.100.0.12). h1's ARP broadcast enters leaf1 on VLAN 100, is flooded to leaf2 inside VXLAN VNI 10100 (outer source 10.0.0.1, destination 10.0.0.2, UDP 4789), and h2 answers.
4. Both leaves learn the local MACs and advertise them as RT2. Now each leaf has a unicast destination for the remote MAC, and later frames go point to point.
5. The verifier proves steps 2 to 4 from the outside: multicast destination counts, ping success, EVPN-learned MAC entries.

## 3. Architecture

### 3.1 Components

| Component | Runs where | Built with | Job |
|---|---|---|---|
| Fabric | Containerlab lab `vca` | SR Linux 26.7.2, FRR 10.7.1, Linux hosts | The network being changed |
| Source of truth | Repo files `sot/` | YAML, validated by JSON Schema | Fabric inventory, addressing, baseline, desired services |
| Renderer | Library `vca.render` | Pure Python | Intent plus source of truth to a ChangeSet of native YANG updates per device |
| Device layer | Library `vca.device` | Generated gNMI stubs, grpcio, httpx (JSON-RPC) | Get, Set with Commit Confirmed, Subscribe, validate, diff, checkpoint revert |
| Fabric MCP, read-only | WSL host, `127.0.0.1:8202` | MCP SDK 2.3.0 | Read tools for both agents. Device user `vca-ro` |
| Fabric MCP, read-write | WSL host, `127.0.0.1:8201` | MCP SDK 2.3.0 | Plan, apply, confirm, cancel. Device user `vca-rw`. Change agent only |
| Probe MCP | WSL host, `127.0.0.1:8203` | MCP SDK 2.3.0, `docker exec` | Data-plane probes from hosts h1 to h4. Verifier only |
| Change agent | WSL host, `127.0.0.1:8301` | a2a-sdk 1.4.1, a brain | Intent to plan, approval, apply, confirm or roll back, change records |
| Verifier agent | WSL host, `127.0.0.1:8302` | a2a-sdk 1.4.1, deterministic check engine | Pre-checks, post-checks, blast radius, verdicts with evidence |
| Operator CLI | WSL host | Typer, a2a-sdk client | `vca change`, `vca approve`, `vca reject`, `vca status`, `vca drift`, `vca reset` |
| Simulator (CI) | Local processes | Generated gNMI stubs (server side), Starlette (JSON-RPC) | A fake SR Linux fabric for tests without Docker |

All agents and MCP servers listen on 127.0.0.1 only. They run on the WSL host like a NOC automation server and reach the devices over the Containerlab management network.

### 3.2 Topology

```
spine1 (AS 65100, EVPN RR)                  spine2 (AS 65100, EVPN RR)
system0 10.0.1.1/32, mgmt 172.20.30.11      system0 10.0.1.2/32, mgmt 172.20.30.12

spine1 e1-1 192.168.11.2/30 ---- 192.168.11.1/30 e1-49 [leaf1] e1-50 192.168.21.1/30 ---- 192.168.21.2/30 e1-1 spine2
spine1 e1-2 192.168.12.2/30 ---- 192.168.12.1/30 e1-49 [leaf2] e1-50 192.168.22.1/30 ---- 192.168.22.2/30 e1-2 spine2
spine1 e1-3 192.168.13.2/30 ---- 192.168.13.1/30 e1-49 [leaf3] e1-50 192.168.23.1/30 ---- 192.168.23.2/30 e1-3 spine2

[leaf1] Server leaf, VTEP, AS 65101, system0 10.0.0.1/32, mgmt 172.20.30.21
    leaf1 e1-1 (trunk) ---- eth1 h1  eth1.100 10.100.0.11/24  (host, VLAN 100)
    leaf1 e1-2 (trunk) ---- eth1 h4  eth1.200 10.200.0.14/24  (host, VLAN 200)
[leaf2] Server leaf, VTEP, AS 65102, system0 10.0.0.2/32, mgmt 172.20.30.22
    leaf2 e1-1 (trunk) ---- eth1 h2  eth1.100 10.100.0.12/24  (host, VLAN 100)
[leaf3] Border leaf, VTEP, L3-out, AS 65103, system0 10.0.0.3/32, mgmt 172.20.30.23
    leaf3 e1-1 (trunk) ---- eth1 h3  eth1.200 10.200.0.13/24  (host, VLAN 200)
    leaf3 e1-10 172.16.10.1/30 ---- 172.16.10.2/30 eth1 wan1  (FRR, AS 65500, announces 198.51.100.0/24)

Management: every node's mgmt0 or eth0 is on Docker network vca-mgmt 172.20.30.0/24.
WSL host 172.20.30.1 runs the agents, MCP servers and CLI, and reaches gNMI :57400 and JSON-RPC :443.
```

### 3.3 Nodes

| Node | Container | Kind | Image | Role | ASN | Loopback (system0 or lo) | mgmt IPv4 (vca-mgmt) |
|---|---|---|---|---|---|---|---|
| spine1 | clab-vca-spine1 | `nokia_srlinux` | `ghcr.io/nokia/srlinux:26.7.2` | Spine, EVPN route reflector | 65100 | 10.0.1.1/32 | 172.20.30.11 |
| spine2 | clab-vca-spine2 | `nokia_srlinux` | `ghcr.io/nokia/srlinux:26.7.2` | Spine, EVPN route reflector | 65100 | 10.0.1.2/32 | 172.20.30.12 |
| leaf1 | clab-vca-leaf1 | `nokia_srlinux` | `ghcr.io/nokia/srlinux:26.7.2` | Server leaf, VTEP | 65101 | 10.0.0.1/32 | 172.20.30.21 |
| leaf2 | clab-vca-leaf2 | `nokia_srlinux` | `ghcr.io/nokia/srlinux:26.7.2` | Server leaf, VTEP | 65102 | 10.0.0.2/32 | 172.20.30.22 |
| leaf3 | clab-vca-leaf3 | `nokia_srlinux` | `ghcr.io/nokia/srlinux:26.7.2` | Border leaf, VTEP, L3-out | 65103 | 10.0.0.3/32 | 172.20.30.23 |
| wan1 | clab-vca-wan1 | `frr` | `quay.io/frrouting/frr:containerlab-10.7.1` | External WAN router (stretch) | 65500 | 198.51.100.1/32 | 172.20.30.31 |
| h1 | clab-vca-h1 | `linux` | `ghcr.io/srl-labs/network-multitool:v0.10.0` | Host, segment web | none | none | 172.20.30.41 |
| h2 | clab-vca-h2 | `linux` | `ghcr.io/srl-labs/network-multitool:v0.10.0` | Host, segment web | none | none | 172.20.30.42 |
| h3 | clab-vca-h3 | `linux` | `ghcr.io/srl-labs/network-multitool:v0.10.0` | Host, segment app | none | none | 172.20.30.43 |
| h4 | clab-vca-h4 | `linux` | `ghcr.io/srl-labs/network-multitool:v0.10.0` | Host, segment app | none | none | 172.20.30.44 |

VLANs, VNIs and ASNs live where they belong: ASNs on the switches (underlay eBGP per leaf, shared AS 65100 on the spines, overlay iBGP AS 65000 everywhere through `local-as`, AS 65500 on wan1). VLANs and VNIs exist only on host-facing links, and only after the agent creates a service. The baseline fabric has no tenant services at all.

### 3.4 Links

| Link | Endpoint A | A address | Endpoint B | B address | Subnet | VLAN / VNI | Purpose |
|---|---|---|---|---|---|---|---|
| L1 | spine1:e1-1 | 192.168.11.2/30 | leaf1:e1-49 | 192.168.11.1/30 | 192.168.11.0/30 | none (routed) | underlay |
| L2 | spine1:e1-2 | 192.168.12.2/30 | leaf2:e1-49 | 192.168.12.1/30 | 192.168.12.0/30 | none (routed) | underlay |
| L3 | spine1:e1-3 | 192.168.13.2/30 | leaf3:e1-49 | 192.168.13.1/30 | 192.168.13.0/30 | none (routed) | underlay |
| L4 | spine2:e1-1 | 192.168.21.2/30 | leaf1:e1-50 | 192.168.21.1/30 | 192.168.21.0/30 | none (routed) | underlay |
| L5 | spine2:e1-2 | 192.168.22.2/30 | leaf2:e1-50 | 192.168.22.1/30 | 192.168.22.0/30 | none (routed) | underlay |
| L6 | spine2:e1-3 | 192.168.23.2/30 | leaf3:e1-50 | 192.168.23.1/30 | 192.168.23.0/30 | none (routed) | underlay |
| L7 | leaf1:e1-1 | trunk | h1:eth1 | eth1.100 10.100.0.11/24 | 10.100.0.0/24 | VLAN 100, maps to L2 VNI 10100 once the `web` service exists | host, VLAN 100 |
| L8 | leaf2:e1-1 | trunk | h2:eth1 | eth1.100 10.100.0.12/24 | 10.100.0.0/24 | VLAN 100, maps to L2 VNI 10100 once the `web` service exists | host, VLAN 100 |
| L9 | leaf3:e1-1 | trunk | h3:eth1 | eth1.200 10.200.0.13/24 | 10.200.0.0/24 | VLAN 200, maps to L2 VNI 10200 once the `app` service exists | host, VLAN 200 |
| L10 | leaf1:e1-2 | trunk | h4:eth1 | eth1.200 10.200.0.14/24 | 10.200.0.0/24 | VLAN 200, maps to L2 VNI 10200 once the `app` service exists | host, VLAN 200 |
| L11 | leaf3:e1-10 | 172.16.10.1/30 | wan1:eth1 | 172.16.10.2/30 | 172.16.10.0/30 | none (routed, in ip-vrf `ipvrf-tenant-a` once L3-out exists) | L3-out (stretch) |

MTU: Containerlab veth links default to 9500. VXLAN adds 50 bytes, so a full 1500-byte host frame becomes a 1550-byte packet on the uplinks. SR Linux defaults [YANG 26.7.2]: port MTU comes from `system mtu default-port-mtu` (default 9232, range 1500 to 9500) and a routed subinterface's IP MTU from `system mtu default-ip-mtu` (default 1500); a subinterface overrides it with `ip-mtu` (range 1280 to 9486). SR Linux never fragments IPv4: a packet over the IP MTU is dropped. So the default 1500 on the uplinks would silently drop every full-size VXLAN packet. The baseline sets `ip-mtu 9000` on every uplink subinterface (9000 plus the 14-byte Ethernet header fits under the 9232 port MTU, which fits under the 9500 veth), and check C4 sends one 1472-byte ping with the don't-fragment bit (a 1500-byte IP packet) to prove the path.

`lab/fabric.yaml` (part of the source of truth) holds exactly these tables and the diagram's data. A unit test fails if the Containerlab file, the startup configs or these tables drift apart.

### 3.5 Baseline configuration (startup configs, rendered from the source of truth)

`vca render baseline` writes one startup config per node into `run/startup/` (gitignored, because it contains user passwords) as SR Linux CLI `set` lines, which Containerlab applies at boot. Containerlab then creates the `clab-initial` checkpoint.

| Element | Spines | Leaves |
|---|---|---|
| Uplink interfaces | `ethernet-1/1` to `1/3`, subinterface 0, IPv4 from Section 3.4, IP MTU 9000 | `ethernet-1/49`, `1/50`, subinterface 0, IPv4 from Section 3.4, IP MTU 9000 |
| Host ports | none | `ethernet-1/1`, `1/2` (leaf1), `1/1` (leaf2), `1/1`, `1/10` (leaf3): `admin-state enable`, `vlan-tagging true`, no subinterfaces yet |
| Loopback | `system0.0` with the address from Section 3.3 | same |
| `network-instance default` | uplinks and `system0.0` | uplinks and `system0.0` |
| Routing policy | prefix-set `loopbacks` (10.0.0.0/16, mask length 32 to 32); policy `export-loopbacks` (accept that prefix-set, reject the rest); policy `accept-loopbacks` (same for import) | same |
| Underlay BGP | AS 65100, router-id = system0 address; `afi-safi ipv4-unicast admin-state enable` at the BGP instance level (SR Linux refuses a BGP instance with no address family enabled); group `underlay` inherits it, with the export and import policies above and neighbors per leaf with their own `peer-as` | AS 651xx, router-id = system0; the same instance-level `afi-safi ipv4-unicast admin-state enable`; group `underlay` with `peer-as 65100`, both spine neighbors; `afi-safi ipv4-unicast multipath ebgp maximum-paths 2` (Section 3.5.1) |
| Overlay BGP | group `overlay`: `local-as 65000`, `peer-as 65000`, `afi-safi evpn` enabled and ipv4-unicast disabled, `route-reflector client true`, cluster-id 10.0.1.0, neighbors = the three leaf system0 addresses, `transport local-address` = own system0 | group `overlay`: same AS settings, neighbors = both spine system0 addresses, `transport local-address` = own system0 |
| VXLAN base | none | `tunnel-interface vxlan1` exists with no vxlan-interfaces |
| Users and roles | `vca-rw` with role `vca-change` (rules: `/` write, `/system` read, `/network-instance mgmt` read; services gnmi and json-rpc), `vca-ro` with role `vca-read` (rule: `/` read; services gnmi and json-rpc) | same |
| Management | Containerlab defaults: gNMI on the `mgmt` gRPC server (57400, TLS profile `clab-profile`), JSON-RPC on 443 | same |

Role rules use the longest match, so `/system` read overrides `/` write for everything under `/system`. A user with no role can reach CLI plug-ins and nothing else, so a typo in a role name locks that user out instead of opening the device. The Phase 2 check proves both users behave as the table says.

#### 3.5.1 Exact SR Linux 26.7.2 paths for the renderer [YANG 26.7.2]

CLI notation, as the startup `set /` lines and the JSON-RPC `cli` method use them. gNMI paths are the same elements with keys in brackets.

| Element | Path and leaves | Notes |
|---|---|---|
| Uplink IP MTU | `interface ethernet-1/49 subinterface 0 ip-mtu 9000` | Range 1280 to 9486. Default from `system mtu default-ip-mtu` (1500) |
| Host port tagging | `interface ethernet-1/1 vlan-tagging true` | Boolean on the interface |
| Bridged member subinterface | `interface ethernet-1/1 subinterface 100 type bridged` and `vlan encap single-tagged vlan-id 100` | `type` is an identityref (`bridged` or `routed`) |
| eBGP default policy | `network-instance default protocols bgp ebgp-default-policy import-reject-all` and `export-reject-all` | Both default `true`: an eBGP session with no policy exchanges nothing. Keep them `true` and keep the explicit policies |
| Underlay multipath | `... bgp afi-safi ipv4-unicast multipath ebgp maximum-paths 2` | Default 1. `allow-multiple-as` defaults to `true` in 26.7.2, and both spines are AS 65100 anyway. The `ebgp` container is accepted on the default containerlab SR Linux node (lab, Dec 17, 2026) |
| Overlay AS | `... bgp group overlay local-as as-number 65000` | `peer-as 65000` on the group |
| Route reflector | spines: `... bgp group overlay route-reflector client true` and `route-reflector cluster-id 10.0.1.0` | Leaves have no route-reflector config |
| VXLAN interface | `tunnel-interface vxlan1 vxlan-interface 100 type bridged` and `ingress vni 10100`; L3: `vxlan-interface 501 type routed`, `ingress vni 50001` | Index 0 to 99999999; tunnel-interface names `vxlan0` to `vxlan255` |
| MAC-VRF | `network-instance mac-web type mac-vrf`, `interface ethernet-1/1.100`, `vxlan-interface vxlan1.100` | |
| EVPN binding | `... protocols bgp-vpn bgp-instance 1 route-target export-rt target:65000:10100` and `import-rt` the same; `... protocols bgp-evpn bgp-instance 1 admin-state enable`, `vxlan-interface vxlan1.100`, `evi 100` | `bgp-evpn bgp-instance` id is a reference to the `bgp-vpn bgp-instance` id, and its `vxlan-interface` must be attached to the same network instance. All of it can go in one SetRequest, because references are checked when the whole transaction commits |
| IRB anycast gateway | `interface irb0 subinterface 100 ipv4 address 10.100.0.1/24 anycast-gw true`, `ipv4 admin-state enable`, and `subinterface 100 anycast-gw` (presence container; `virtual-router-id`, `anycast-gw-mac` optional) | Attach `irb0.100` to both `mac-web` and `ipvrf-tenant-a` |
| IRB ARP and EVPN | `... ipv4 arp learn-unsolicited true`, `arp host-route populate dynamic`, `arp evpn advertise dynamic` | Route-type values: `static`, `dynamic`, `evpn-local-es` |
| Users | `system aaa authentication user vca-rw password <secret> role [vca-change]` | Up to 32 roles per user |
| Service authorization | `system aaa authorization role vca-change services [gnmi json-rpc]` | Values include `cli`, `gnmi`, `gnoi`, `gnsi`, `json-rpc`, `netconf`, `ftp` |
| Path rules | `system configuration role vca-change rule / action write`; `rule "/system" action read`; `rule "/network-instance mgmt" action read` | Actions `read`, `write`, `deny`; path-reference in CLI notation; longest match wins |
| Commit history (read only) | `system configuration commit <id>`: `status`, `username`, `started`, `ended`, `comment`; plus `system configuration last-change` | `status` values: `validating`, `publishing`, `unconfirmed`, `checkpoint`, `save`, `complete`, `reverting`, `failed` |
| Checkpoints (read only) | `system configuration checkpoint <id>`: `name`, `comment`, `created`, `username` | `max-checkpoints` default 10, `auto-checkpoint` default false |

Hosts (Containerlab `exec` on boot): create `eth1.<vlan>` with `ip link add link eth1 name eth1.<vlan> type vlan id <vlan>`, add the address from Section 3.4, bring it up, and add a route to the other tenant subnet through the anycast gateway (h1 and h2: 10.200.0.0/24 via 10.100.0.1; h3 and h4: 10.100.0.0/24 via 10.200.0.1). The default route stays on `eth0` (management), so tenant traffic never leaks into the management network.

wan1 (FRR, stretch only): `daemons` with bgpd; `startup-config` with eth1 172.16.10.2/30, AS 65500, neighbor 172.16.10.1 remote-as 65103, announce 198.51.100.0/24 (from a `lo` address 198.51.100.1/32 and a static blackhole for the /24).

### 3.6 Service catalog (created only by the agent)

| Service | Type | VLAN | VNI | EVI | Route target | Network instance | vxlan-interface | Members | Gateway |
|---|---|---|---|---|---|---|---|---|---|
| `web` | L2 segment | 100 | 10100 | 100 | `target:65000:10100` | `mac-web` (mac-vrf) | `vxlan1.100` (bridged) | leaf1 `ethernet-1/1`, leaf2 `ethernet-1/1` | none until tenant-a |
| `app` | L2 segment | 200 | 10200 | 200 | `target:65000:10200` | `mac-app` (mac-vrf) | `vxlan1.200` (bridged) | leaf3 `ethernet-1/1`, leaf1 `ethernet-1/2` | none until tenant-a |
| `tenant-a` | L3 tenant | n/a | 50001 | 501 | `target:65000:50001` | `ipvrf-tenant-a` (ip-vrf) | `vxlan1.501` (routed) | every leaf that has `web` or `app` | `irb0.100` 10.100.0.1/24 and `irb0.200` 10.200.0.1/24, anycast, on every member leaf |
| `wan-out` (stretch) | L3-out | n/a | n/a | n/a | n/a | `ipvrf-tenant-a` | n/a | leaf3 `ethernet-1/10.0` 172.16.10.1/30, eBGP to wan1 AS 65500 | n/a |

Naming rules enforced by the guardrails: MAC-VRF `mac-<service>`, IP-VRF `ipvrf-<tenant>`, vxlan-interface index = VLAN for L2 and = 500 + tenant number for L3, VNI ranges L2 10000 to 19999 and L3 50000 to 59999, VLAN 2 to 4000.

### 3.7 Intent model

Intents are pydantic models with a JSON Schema exported to `schemas/intent.schema.json`. The LLM can only produce one of these.

| Intent | Fields | Notes |
|---|---|---|
| `l2_segment` | `action` (create, delete), `name`, `vlan`, `vni`, `members` (list of `{device, port}`) | `vni` defaults to 10000 + VLAN |
| `l3_tenant` | `action`, `name`, `l3_vni`, `segments` (list of segment names), `gateways` (map of segment to gateway CIDR) | Members are derived from the segments |
| `port_attach`, `port_detach` | `segment`, `device`, `port` | Detach removes only the bridged subinterface. The MAC-VRF, vxlan-interface and IRB stay on the device until `delete segment` |
| `spine_drain`, `spine_undrain` | `spine` | Drain disables the spine's BGP groups; undrain enables them |
| `l3_out` (stretch) | `tenant`, `device`, `port`, `local_ip`, `peer_ip`, `peer_as` | Border leaf only |

Every intent also carries `change_id` (UUIDv7, assigned by the change agent), `requested_by`, and `reason` (free text, stored, never rendered).

### 3.8 Renderer and ChangeSet

A ChangeSet is a list of operations, each `{device, op, path, value}`, where `op` is `update`, `replace` or `delete`, `path` is an SR Linux path string and `value` is the JSON_IETF body. The same ChangeSet feeds three adapters: a gNMI SetRequest per device, a JSON-RPC `validate` and `diff` request per device, and the simulator.

Rendering rules:

1. Pure function of (intent, source of truth). Same input, byte-identical output (sorted keys). Golden-file tests cover every intent type.
2. Creates use `update` on the service subtrees. Deletes use `delete` on the same subtrees. Never `replace` at a level above a service subtree.
3. One SetRequest per device carries all of that device's operations, so each device change is atomic.
4. Devices are applied in a fixed order (sorted by name). Spines only appear in drain intents.

Allowed scope per intent (the diff-scope guard, P3). Every path in the device `diff` output must fall under one of these prefixes, or the plan is rejected:

| Intent | Allowed path prefixes on a member device |
|---|---|
| `l2_segment`, `port_attach`, `port_detach` | `/interface[name=<member port>]/subinterface[index=<vlan>]`, `/tunnel-interface[name=vxlan1]/vxlan-interface[index=<vlan>]`, `/network-instance[name=mac-<segment>]` |
| `l3_tenant` | `/interface[name=irb0]/subinterface[index=<vlan>]` for each segment, `/tunnel-interface[name=vxlan1]/vxlan-interface[index=<500 + n>]`, `/network-instance[name=ipvrf-<tenant>]`, `/network-instance[name=mac-<segment>]/interface[name=irb0.<vlan>]` |
| `spine_drain`, `spine_undrain` | `/network-instance[name=default]/protocols/bgp/group[group-name=underlay]/admin-state`, `.../group[group-name=overlay]/admin-state` on the target spine only |
| `l3_out` | `/interface[name=ethernet-1/10]/subinterface[index=0]`, `/network-instance[name=ipvrf-tenant-a]/protocols/bgp`, `/network-instance[name=ipvrf-tenant-a]/interface[name=ethernet-1/10.0]`, `/routing-policy/policy[name=wan-*]` on leaf3 only |

`/system`, `/network-instance[name=mgmt]` and anything under `/network-instance[name=default]` (except the drain leaves) are never in scope.

### 3.9 Guardrails (pre-checks)

| Check | Who runs it | Fails when | Result |
|---|---|---|---|
| P1 Schema and policy | Change agent (while planning) and verifier (independently) | Intent invalid; VLAN or VNI outside its range; name pattern wrong; target is not a leaf; port is an uplink or not a host port; VLAN already used on that port; VNI, EVI or route target already used by another service; more than 3 devices; change lock held | REJECTED, nothing sent to devices |
| P2 Device validation | Change agent via fabric-mcp rw `plan_change` | JSON-RPC `validate` returns an error on any device | REJECTED |
| P3 Diff scope | Verifier | Any path in a device's JSON-RPC `diff` output falls outside Section 3.8's allowed prefixes, or a device that is not a member shows any diff | REJECTED |
| P4 Fabric health | Verifier | Any expected underlay or overlay BGP session is not established, or any existing service's checks fail before the change (never change a sick fabric) | REJECTED (reason: unhealthy baseline) |
| P5 Baseline snapshot | Verifier | Snapshot could not be taken | REJECTED |

P1 runs twice on purpose: the verifier does not trust the change agent's own validation.

### 3.10 Post-checks and blast radius

Run by the verifier through fabric-mcp ro and probe-mcp, inside the rollback window. Checks poll until they pass or their timeout ends (default 45 s total), because EVPN convergence takes a few seconds.

| Check | What | Source | Pass when |
|---|---|---|---|
| C1 Config converged | Running config on each member equals the rendered intent | JSON-RPC `diff` of the ChangeSet against running | Empty diff on every member |
| C2 Sessions intact | Underlay and overlay sessions | gNMI Get of BGP neighbor session state | Every expected session established (drain intents: the drained spine's sessions are expected down) |
| C3 EVPN control plane | IMET routes imported | vxlan-interface multicast destinations per member | Count = members minus 1 for each L2 VNI |
| C4 Data plane | Host to host | probe-mcp `ping` (3 packets, 1 s timeout each), plus one 1472-byte ping with don't-fragment | At least 2 of 3 replies and the large ping replies, for every expected pair. Delete and detach intents expect failure instead |
| C5 MAC learning | RT2 import after C4 | MAC table of the MAC-VRF | Remote host MACs present as EVPN entries |
| C6 L3 (tenant intents) | RT5 and IRB | IP-VRF route table, ping across subnets | Remote subnets present with the L3 VNI; h1 to h3 ping passes |
| C7 Blast radius | Nothing else changed | Baseline snapshot versus now | Unrelated services' C3 counts equal; no BGP session `last-established` time newer than the change start except ones the intent touched; no new diff in other network instances |

Paths the checks read [YANG 26.7.2] (Phase 3 still pins each one with the release in `paths.py` and proves it returns data):

| Check | gNMI path | Keys and leaves used |
|---|---|---|
| C2 sessions | `/network-instance[name=default]/protocols/bgp/neighbor[peer-address=*]` | `session-state`, `last-state`, `last-established`, `established-transitions` |
| C1 and C3 MAC-VRF state | `/network-instance[name=mac-*]` | `oper-state` |
| C3 IMET | `/tunnel-interface[name=vxlan1]/vxlan-interface[index=*]/bridge-table/multicast-destinations/destination[vtep=*][vni=*]` | Two keys: `vtep` and `vni`. Also `not-programmed-reason` (must be absent) |
| C5 MAC learning | `/network-instance[name=mac-*]/bridge-table/mac-table/mac[address=*]` | `type` (`evpn` for remote MACs, `learnt` for local), `destination` |
| C6 L3 routes | `/network-instance[name=ipvrf-*]/route-table/ipv4-unicast/route[ipv4-prefix=*][route-type=*][route-owner=*][id=*][origin-network-instance=*]` | Five keys. Put `*` on every key you do not filter on and filter `ipv4-prefix` in code; Phase 3 confirms how the device answers a partial key |
| Reconciliation and C7 | `/system/configuration/commit[id=*]` and `/system/configuration/last-change` | `status`, `started`, `ended`, `username` |

`last-established`, `last-change` and the commit `started` and `ended` leaves use the SR Linux type `date-and-time-delta`, which is an RFC 3339 `date-and-time` string underneath; only the CLI shows it as "dddd:hh:mm:ss ago". Parse the gNMI value as RFC 3339 in one helper with a fixture test, and never parse CLI text.

### 3.11 Change state machine and change record

| State | Entered when | Leaves to |
|---|---|---|
| `RECEIVED` | Operator message accepted | `PLANNING` |
| `PLANNING` | Brain produced a valid intent; renderer, P1, P2 run | `PRECHECK`, `REJECTED` |
| `PRECHECK` | Plan sent to the verifier (P1, P3, P4, P5) | `AWAITING_APPROVAL`, `REJECTED` |
| `AWAITING_APPROVAL` | A2A `INPUT_REQUIRED` with the plan summary and plan hash | `APPLYING` (approve with the right hash), `REJECTED` (operator rejects), `EXPIRED` (no answer in 300 s; 10 s in the corpus) |
| `APPLYING` | Change lock taken; gNMI Set with Commit Confirmed per device, rollback window 120 s | `VERIFYING`, `ROLLING_BACK` (any device Set fails) |
| `VERIFYING` | Post-checks running | `CONFIRMING` (PASS), `ROLLING_BACK` (FAIL) |
| `CONFIRMING` | Confirm sent to every device | `CONFIRMED`, `ROLLING_BACK` (a confirm failed: cancel the rest, report loudly) |
| `ROLLING_BACK` | Cancel sent to every device that has a pending commit | `ROLLED_BACK` |
| `CONFIRMED`, `ROLLED_BACK`, `ROLLED_BACK_BY_DEVICE`, `REJECTED`, `EXPIRED` | Final | none |

`ROLLED_BACK_BY_DEVICE` is set at startup by reconciliation: if a change record is in `APPLYING`, `VERIFYING` or `CONFIRMING` and the devices show no pending commit and the baseline config, the devices rolled it back on their own (agent crash).

Plan hash: SHA-256 of the RFC 8785 canonical JSON of `{intent, changeset, device_diffs}`, shown as its first 12 hex characters. Approval MUST quote it (`vca approve <change_id> <hash>`). A different hash is refused and the task stays in `INPUT_REQUIRED`.

Change record (`run/changes/<change_id>/record.json`, one file per change, appended as it moves): change id, trace id, timestamps per state, requester, raw request text, intent, ChangeSet, per-device validate and diff results, plan hash, pre-check verdict with evidence, approval (who, when, hash), apply results per device with commit ids, post-check verdict with evidence, final state, rollback reason. `vca show <change_id>` renders it.

### 3.12 MCP servers and tools

All three are `MCPServer` instances served with `streamable_http_app` on 127.0.0.1, with `TransportSecuritySettings` allowing only `127.0.0.1` and `127.0.0.1:*`, and a `TokenVerifier` that maps static tokens from `.secrets/` to a client id and scopes. Each server also sets `name`, `title`, `version` (the package version) and one or two sentences of `instructions` saying what it does and that writes need an approval token.

Every tool declares a title and all four annotation hints as explicit booleans. The MCP spec (2025-11-25 and 2026-07-28) makes each hint optional with a default of readOnlyHint false, destructiveHint true, idempotentHint false and openWorldHint true, and says clients must treat hints as untrusted. A missing hint therefore tells a client the wrong thing about most of these tools, and MCP quality scanners and app directories flag or reject a tool with any hint missing (Agent-Traffic-Gateway was flagged for exactly this). In mcp 2.3.0 the Python fields are snake_case (`read_only_hint`) and go on the wire as camelCase (`readOnlyHint`); a field left at `None` is dropped from `tools/list` [verified by experiment].

openWorld is false for every tool: each one touches only the lab devices and hosts named in the source of truth.

| Server | Tool | Title | readOnly | destructive | idempotent | openWorld | Purpose and why the hints are what they are |
|---|---|---|---|---|---|---|---|
| fabric-ro (8202, scope `fabric:read`) | `list_devices` | List fabric devices | true | false | true | false | Inventory from the source of truth |
| | `list_services` | List services | true | false | true | false | Services in the source of truth and on the devices |
| | `get_state` | Read device state | true | false | true | false | gNMI Get for one device and one allow-listed path pattern |
| | `bgp_summary` | BGP summary | true | false | true | false | Session table for one device |
| | `evpn_service_status` | EVPN service status | true | false | true | false | C3 and C5 inputs for one service |
| | `snapshot` | Take a fabric snapshot | false | false | false | false | Reads every device and stores the snapshot under `run/`, returning an id. It never writes to a device, but it adds a file and each call makes a new one, so it is not read-only or idempotent. Not given to any brain |
| | `diff_changeset` | Diff a plan against running | true | false | true | false | JSON-RPC `diff` of a stored plan against running (P3, C1, drift). The device computes it in a private candidate and discards it |
| | `pending_commits` | Show pending commits | true | false | true | false | Whether a device has an ongoing confirmed commit (`/system/configuration/commit` status) |
| fabric-rw (8201, scope `fabric:write`) | `plan_change` | Plan a change | false | false | false | false | Render, P1, P2 and diffs; stores the plan under `run/` and returns plan id and hash. No device config changes (validate and diff use private candidates) |
| | `apply_change` | Apply a change | false | true | false | false | Needs the approval token for that plan hash; gNMI Set with Commit Confirmed on each device. Can replace and delete config. The token is single-use, so a repeat call is refused rather than replayed |
| | `confirm_change` | Confirm a change | false | true | true | false | Commit confirm on every device of the change, which makes it permanent, deletions included. A repeat call on a confirmed change returns the same record and sends nothing |
| | `cancel_change` | Cancel a change | false | true | true | false | Commit cancel on every device of the change, which removes it. A repeat call on a cancelled or rolled-back change returns the same record and sends nothing |
| | `extend_change` | Extend the rollback window | false | false | false | false | Sets a new rollback duration once, at most 300 s; a second call is refused. It changes only the timer, never config |
| probe (8203, scope `probe:run`) | `ping` | Ping between lab hosts | true | false | true | false | `docker exec clab-vca-<host> ping -c 3 -W 1 <target>` for allow-listed hosts and targets only |
| | `continuous_ping` | Start a continuous ping | false | false | false | false | Starts a background ping at 100 ms for `duration_s` (1 to 600) and returns a handle. It stops on its own; at most 4 run at once. Each call starts a new run |
| | `ping_result` | Read a continuous ping | true | false | true | false | Sent, received and lost counts for a handle, so far or final |

Rules:

1. One catalog: `src/vca/mcp_servers/catalog.py` holds this table (server, name, title, four hints). Every `@server.tool(...)` takes its `title=` and `annotations=` from the catalog, and the same title also goes in `ToolAnnotations.title` for clients that only read that one. Never write a hint inline.
2. A static tool surface: each server is its own module (`fabric_ro.py`, `fabric_rw.py`, `probe.py`) and registers every tool with a decorator at module top level. No `.tool(` call inside an `if`, a loop or a function, and no tool that exists only behind a flag or an environment variable. A source scanner and a client calling `tools/list` must both see the same complete set. Shared code (device clients, the path allow-list) lives in `fabric_common.py`, which registers nothing.
3. Every tool has a one-line description (the first docstring line), a description on every argument (`Annotated[..., Field(description=...)]`) and a pydantic return model, so `tools/list` carries an `outputSchema` and every result carries `structuredContent`.
4. Expected failures (a path pattern not in `paths.py`, a refused approval token, a device error) raise `mcp.server.mcpserver.exceptions.ToolError` with a short reason. The client gets a result with `isError: true` and that text, so the model can read it. Any other exception reaches the client only as "Error executing tool <name>", so a crash never leaks device output or secrets [verified by experiment on mcp 2.3.0].
5. `confirm_change` and `cancel_change` read the change record first and return it unchanged if it is already `CONFIRMED`, `ROLLED_BACK` or `ROLLED_BACK_BY_DEVICE`. That is what makes their idempotent hint true.
6. No tool accepts a free-form device path for writes. `get_state` only takes path patterns from `src/vca/paths.py`. The approval token for `apply_change` is an HMAC over (change id, plan hash) with a key only the change agent holds, so a model that somehow reached the write server still could not apply an unapproved plan.
7. `diff_changeset` runs as `vca-ro`, whose role only reads [verify that a read-only role may run the JSON-RPC `diff` method; fallback: compute the diff in code instead, from a gNMI Get of the affected paths compared against the rendered ChangeSet, so fabric-ro stays read-only; record it in `docs/decisions.md`].

### 3.13 A2A agents and message contracts

| Agent | Card name | Skills | Interface |
|---|---|---|---|
| change-agent | "VCA Change Agent" | `fabric-change` (plan, approve, apply, verify), `fabric-status` | `http://127.0.0.1:8301/` JSONRPC 1.0, streaming true |
| verifier-agent | "VCA Verifier" | `precheck`, `postcheck`, `drift` | `http://127.0.0.1:8302/` JSONRPC 1.0 |

| Message | From, to | Content | Reply |
|---|---|---|---|
| Change request | operator to change-agent | Text part (natural language) or data part (an intent) | Task: WORKING, then INPUT_REQUIRED with a data part `{change_id, plan_hash, summary, device_diffs}` and a text summary |
| Approval | operator to change-agent | Same task id: data part `{decision: approve or reject, change_id, plan_hash}` | Task continues to COMPLETED, FAILED or REJECTED with the change record as an artifact |
| Pre-check | change-agent to verifier | Data part `{kind: precheck, change_id, intent, changeset_ref, plan_hash}` | COMPLETED with artifact `{verdict, checks[], baseline_snapshot_id}` |
| Post-check | change-agent to verifier | Data part `{kind: postcheck, change_id, baseline_snapshot_id, expectations}` | COMPLETED with artifact `{verdict, checks[], evidence}` |
| Drift | operator to verifier | Data part `{kind: drift}` | COMPLETED with drift findings |

The verifier never receives device credentials with write rights, and the change agent cannot mark a check as passed: it only reads the verifier's verdict.

### 3.14 Credentials and secrets

| Secret | Holder | Stored in |
|---|---|---|
| SR Linux `vca-rw` password | fabric-rw server | `.secrets/srl_vca_rw` |
| SR Linux `vca-ro` password | fabric-ro server | `.secrets/srl_vca_ro` |
| MCP tokens (one per client per server) | Agents | `.secrets/mcp_tokens.json` |
| Approval HMAC key | Change agent and fabric-rw | `.secrets/approval_key` |
| Anthropic API key | Change agent (Claude brain) | `.secrets/anthropic_api_key` |
| Containerlab CA | Everyone that talks to devices | `lab/clab-vca/.tls/ca/ca.pem` (generated) |

`make secrets` creates all of them with random values (mode 600). Startup configs that contain passwords live in `run/startup/` (gitignored). Nothing in `.secrets/` or `run/` is ever committed.

### 3.15 Brains

| Brain | How it turns text into an intent | Used for |
|---|---|---|
| `scripted` | A fixed grammar of sentences (Appendix A lists every one). Anything else is refused | CI, the corpus, reproducible demos |
| `claude` | `claude-haiku-5-5` with one tool, `submit_intent`, whose input schema is the intent JSON Schema; `tool_choice` forces that tool; read-only fabric tools are available to look up names and ports first; at most 4 tool rounds; temperature 0 | Natural language demo |
| `ollama` (optional) | The same loop against Ollama's Anthropic-compatible API, without `tool_choice` | Offline experiment |

Whatever the brain returns goes through the same P1 to P5 path. The brain also writes the plain-English plan summary shown at approval, and a short explanation when a change is rolled back. It never sees write tools.

### 3.16 Limits and timeouts

| Item | Value |
|---|---|
| Rollback window (Commit Confirmed) | 120 s, extendable once to at most 300 s |
| Post-check budget | 45 s polling, then FAIL |
| Approval timeout | 300 s (10 s in the corpus) |
| gNMI RPC deadline | 10 s per call |
| Devices per change | 3 at most |
| Concurrent changes | 1 (fabric lock file `run/locks/fabric.lock`) |
| MCP call timeout in clients | 30 s (apply 60 s) |

## 4. Repo structure and verified stack

### 4.1 Repo layout

```
Verified-Change-Agent/
  PROJECT_SPEC.md
  README.md
  CHANGELOG.md
  LICENSE
  Makefile
  pyproject.toml
  uv.lock
  .python-version                 3.14
  .gitignore                      Section 8.2
  CLAUDE.md                       local only, gitignored (Section 8.1)
  .github/workflows/ci.yml
  proto/                          openconfig/gnmi v0.14.1 gnmi.proto and gnmi_ext.proto (Apache-2.0, upstream license kept)
  lab/
    vca.clab.yml                  Containerlab topology (full profile)
    vca-mini.clab.yml             mini profile: spine1, leaf1, leaf2, h1, h2
  sot/
    fabric.yaml                   devices, roles, ASNs, loopbacks, links, host ports (Sections 3.3, 3.4)
    baseline.yaml                 policies, groups, users and roles (Section 3.5)
    services/                     desired services, one file each (empty at the start)
    schemas/                      JSON Schemas for the files above
  schemas/
    intent.schema.json            exported from the pydantic intent models
  src/vca/
    __init__.py
    paths.py                      every SR Linux path pattern the code reads, pinned and tested
    sot.py                        load and validate the source of truth
    intent.py                     pydantic intent models
    render/                       baseline.py (startup configs), services.py (ChangeSets), scope.py (allowed prefixes)
    changeset.py                  ChangeSet model, canonical JSON, plan hash
    device/
      _gen/                       generated gNMI stubs (make protos), gitignored
      gnmi.py                     Capabilities, Get, Set, Subscribe, Commit Confirmed
      pathparse.py                string path to gNMI Path and back
      jsonrpc.py                  get, validate, diff, set, cli
      tx.py                       multi-device confirmed transaction, locks, reconciliation
    checks/                       precheck.py (P1 to P5), postcheck.py (C1 to C7), snapshot.py, policy.py
    mcp_servers/                  catalog.py, fabric_common.py, fabric_ro.py, fabric_rw.py, probe.py, auth.py
    agents/
      change/                     app.py, executor.py, statemachine.py, records.py, approval.py
      verifier/                   app.py, executor.py
      brains/                     base.py, scripted.py, claude.py, ollama.py
    cli/                          vca.py (operator), vca_dev.py (developer: render, apply-raw, paths), vca_lab.py (secrets, startup, reset)
    sim/                          gnmi_server.py, jsonrpc_server.py, fabric_model.py (CI simulator)
    corpus/                       model.py, runner.py, scorer.py
    report/                       build.py
  corpus/
    scenarios/S01-create-web.yaml ... S16-drift.yaml
  tests/
    unit/  sim/  e2e_sim/  lab/  fixtures/
  docs/
    architecture.md  decisions.md  results.md  demo.md  runbook.md
  specs/                          per-phase plans written by the spec-to-tickets skill
  run/                            gitignored: startup configs, change records, snapshots, locks, logs, reports, YANG clone
  .secrets/                       gitignored
```

### 4.2 Verified stack

Checked on December 17, 2026. Python packages were resolved together with uv for Python 3.14 on x86_64 Linux. The gNMI stubs were generated with grpcio-tools 1.86.1 under protobuf 7.37.0, and a SetRequest with the Commit extension was built from them.

| Component | Version | Verified how | Notes |
|---|---|---|---|
| Python | 3.14 | Wheel tags of grpcio and grpcio-tools (cp314) | Same as Agent-Traffic-Gateway |
| uv | 0.13.15 | Release tag | Already installed for your first project. 0.14.0 came out this week; stay on 0.13.15 for this build |
| containerlab | v0.83.0 | Git tags, docs | Latest release. Has the native `frr` kind |
| SR Linux image | `ghcr.io/nokia/srlinux:26.7.2` | Git tags of nokia/srlinux-container-image; netlab's published SR Linux test runs (Aug to Sep 2026) pull this exact image | The git tag carries a build suffix (26.7.2-519); the registry tag does not. Pulled Dec 17, 2026: `sha256:0096fe3ebcafabb7253492e2060425fe027a168e0e066766d1e85efbb0b48be8`. MAY pin it as `26.7.2@sha256:...` in the topology |
| FRR image | `quay.io/frrouting/frr:containerlab-10.7.1` | Containerlab frr kind docs, FRR git tags | 10.7.1 is the first release with a containerlab image |
| Host image | `ghcr.io/srl-labs/network-multitool:v0.10.0` | Git tag v0.10.0 (latest) of srl-labs/network-multitool; its `cicd.yml` publishes `ghcr.io/<repo>` with `type=ref,event=tag`, so the image tag equals the git tag | Pulled Dec 17, 2026: `sha256:9bc1e46dd105a054bce724b6744200e951e8fdf4c17658912fbc54fd2e8a4b06` |
| gnmic | v0.50.0 | Git tags | Install: `bash -c "$(curl -sL https://get-gnmic.openconfig.net)" -- -v 0.50.0 --verify-checksum` (the script adds the `v`) |
| SR Linux YANG models | nokia/srlinux-yang-models tag `v26.7.2` | Git tags (v26.7.2 matches the image) | Source of every [YANG 26.7.2] path. Cloned into `run/yang/` (gitignored), never vendored |
| pyang | 2.7.1 (with lxml 6.2.1, cp314 wheel) | PyPI | Dev tool only, run with `uvx --from pyang==2.7.1 pyang`; not a project dependency |
| OpenConfig gNMI protos | v0.14.1 | Git tags, generated and imported | `gnmi.proto`, `gnmi_ext.proto` |
| grpcio | 1.86.1 | PyPI, cp314 wheel, import test | |
| grpcio-tools | 1.86.1 | PyPI, cp314 wheel, generation test | Build-time only |
| protobuf | 7.37.0 | PyPI, generation and import test | |
| mcp | 2.3.0 | PyPI, API check (`MCPServer`, `ToolAnnotations`, `TokenVerifier`, `AuthSettings`) | |
| a2a-sdk[http-server] | 1.4.1 | PyPI, API check (`TaskUpdater.requires_input`) | |
| anthropic | 2.22.0 | PyPI | Released December 16 |
| uvicorn | 0.58.0 | PyPI | |
| httpx | 0.29.0 | PyPI | JSON-RPC client |
| opentelemetry-sdk | 1.46.2 | PyPI | Trace id per change |
| pydantic | 2.14.4 | PyPI | Intent models |
| pyyaml | 6.0.5 | PyPI | |
| jsonschema | 4.26.0 | PyPI | Source of truth validation |
| deepdiff | 9.3.0 | PyPI | Snapshot comparison for C7 |
| rfc8785 | 0.1.4 | PyPI | Canonical JSON for plan hashes |
| typer | 0.29.4 | PyPI | CLIs |
| rich | 15.0.0 | PyPI | Tables, change record views |
| pytest | 9.2.0 | PyPI | |
| pytest-asyncio | 1.5.0 | PyPI | |
| pytest-cov | 7.1.0 | PyPI | |
| ruff | 0.17.8 | PyPI | |
| Transitive (locked) | starlette 1.10.0, httpx2 2.18.1, opentelemetry-api 1.46.2, cryptography 51.0.1, orderly-set 5.5.0 | Resolution | Do not pin by hand |
| Model | `claude-haiku-5-5` | Anthropic pricing | 0.10 USD per million input tokens, 0.50 USD per million output tokens |
| actions/checkout | v7.0.1, SHA `3d3c42e5aac5ba805825da76410c181273ba90b1` | Git tag | |
| astral-sh/setup-uv | v10.4.2, SHA `36300bab3f61b84e19f32b6bd26b7897f3c7e951` | Git tag | Inputs `version`, `python-version`, `enable-cache` |

### 4.3 pyproject.toml (described)

| Section | Content |
|---|---|
| `[project]` | name `verified-change-agent`, `requires-python = ">=3.14,<3.15"`, exact `==` pins from Section 4.2 for runtime packages |
| Dependency group `dev` | pytest, pytest-asyncio, pytest-cov, ruff, grpcio-tools |
| `[project.scripts]` | `vca`, `vca-dev`, `vca-lab`, `vca-fabric-mcp`, `vca-probe-mcp`, `vca-change-agent`, `vca-verifier`, `vca-sim`, `vca-corpus`, `vca-report` |
| `[tool.ruff]` | line length 100, target py314, rules E, F, I, B, UP, S; exclude `src/vca/device/_gen` |
| `[tool.pytest.ini_options]` | `asyncio_mode = "auto"`, `--strict-markers`, markers `unit`, `sim`, `e2e_sim`, `lab`, `slow` |
| `[tool.coverage]` | source `vca`, omit `_gen` |

### 4.4 Makefile targets

| Target | Does |
|---|---|
| `sync` | `uv sync --locked` |
| `protos` | Copy `proto/gnmi_ext.proto` and `proto/gnmi.proto` into `src/vca/device/_gen/`, rewrite gnmi.proto's import line to `vca/device/_gen/gnmi_ext.proto`, then `uv run python -m grpc_tools.protoc -I src --python_out=src --pyi_out=src --grpc_python_out=src` on both files |
| `lint` | `uv run ruff check .` and `uv run ruff format --check .` |
| `test` | `uv run pytest -m "unit or sim"` |
| `secrets` | `uv run vca-lab secrets` (creates any missing secret, never overwrites) |
| `startup` | `uv run vca-lab startup` (renders `run/startup/*.cli` from the source of truth and secrets) |
| `lab-up` | `secrets`, `startup`, `containerlab deploy -t lab/vca.clab.yml --reconfigure`, then wait for every node to answer gNMI Capabilities |
| `lab-up-mini` | Same with `lab/vca-mini.clab.yml` |
| `lab-down` | `containerlab destroy -t lab/vca.clab.yml --cleanup` |
| `services-up` | Start the three MCP servers and two agents in the background, logs to `run/logs/` |
| `services-down` | Stop them |
| `reset` | Revert every SR Linux node to checkpoint `clab-initial` and clear `sot/services/` |
| `corpus` | `uv run vca-corpus run --backend lab` then score |
| `ci` | `lint`, `protos`, `test`, `uv run pytest -m e2e_sim`, `uv run vca-corpus run --backend sim` |
| `check-p0` to `check-p12` | Phase checks (Section 5) |

## 5. Build phases

Every phase lists its goal, tasks, files, commands, watch outs and a check. Lab checks are pytest tests with the `lab` marker. They poll for state (timeout 60 s unless stated), never sleep blindly. Before coding a phase, use `spec-to-tickets` to cut it into `specs/phase-N/plan.md`, then `executing-plans` to build it (Section 0).

| Phase | Title | Needs the lab | Check | Estimate (part-time days) |
|---|---|---|---|---|
| 0 | Preflight and repo bootstrap | No | `make check-p0` | 0.5 |
| 1 | Python project, tooling, CI, gNMI stubs | No | `make check-p1` | 1 |
| 2 | Source of truth, startup configs, healthy baseline fabric | Yes | `make check-p2` | 3 |
| 3 | Device layer: gNMI, JSON-RPC, path catalog | Yes | `make check-p3` | 2.5 |
| 4 | Confirmed transactions and crash safety | Yes | `make check-p4` | 2.5 |
| 5 | Intent models, renderer and diff-scope guard | Both | `make check-p5` | 3 |
| 6 | Verification engine and probes | Yes | `make check-p6` | 2.5 |
| 7 | MCP servers | Both | `make check-p7` | 2 |
| 8 | Verifier agent (A2A) | Yes | `make check-p8` | 1.5 |
| 9 | Change agent, approvals, operator CLI, brains | Yes | `make check-p9` | 3 |
| 10 | Failure scenarios, drain, drift, corpus on the lab | Yes | `make check-p10` | 2 |
| 11 | Simulator, CI end-to-end, report | No | `make check-p11` | 2.5 |
| 12 | Docs and release | No | `make check-p12` | 1 |

The estimates add up to about 27 part-time days. They are guesses, not commitments.

### Phase 0: Preflight and repo bootstrap

**Goal:** prove the laptop can run five SR Linux nodes, and ignore local files from the first commit.

**Tasks:**

1. Bring down the Agent-Traffic-Gateway lab if it is running (`containerlab destroy -t lab/agw.clab.yml --cleanup` in that repo). Both labs together will not fit.
2. Check that the CPU exposes SSSE3 inside WSL: `grep -q ssse3 /proc/cpuinfo`. SR Linux's emulated datapath needs it, and Containerlab aborts the deploy without it.
3. Check memory: `free -g`. Full profile needs about 10 GB available (5 SR Linux nodes at roughly 1 to 2 GB each, plus hosts and FRR). If WSL has less, raise `memory=` under `[wsl2]` in `%UserProfile%\.wslconfig` and run `wsl --shutdown`, or plan on the mini profile.
4. Confirm Containerlab v0.83.0 (`containerlab version`). If older: `bash -c "$(curl -sL https://get.containerlab.dev)" -- -v 0.83.0`.
5. Install gnmic v0.50.0: `bash -c "$(curl -sL https://get-gnmic.openconfig.net)" -- -v 0.50.0 --verify-checksum`, then `gnmic version`. It installs to `/usr/local/bin` with sudo.
6. Pull images: `docker pull ghcr.io/nokia/srlinux:26.7.2`, `docker pull quay.io/frrouting/frr:containerlab-10.7.1`, `docker pull ghcr.io/srl-labs/network-multitool:v0.10.0`. If a pull fails, it is the network or a ghcr rate limit, not the tag: retry, then `docker login ghcr.io` with a GitHub token.
7. Check that 172.20.30.0/24 does not overlap any route or Docker network (`ip -4 route`, `docker network inspect $(docker network ls -q) --format '{{.Name}} {{range .IPAM.Config}}{{.Subnet}} {{end}}'`).
8. Confirm uv 0.13.15 and `uv python find 3.14`.
9. Confirm the skills are installed for Claude Code: `ls ~/.claude/skills` lists at least `spec-to-tickets`, `executing-plans`, `test-first`, `prove-it-works`, `diff-review`, `ponytail`, `bug-hunt`, `code-architecture`, `app-security-review`, `security-scan`, `session-handoff`, `humanizer`.
10. The GitHub repo already exists and is empty. Clone it: `mkdir -p ~/code && git clone https://github.com/hanksqt/Verified-Change-Agent ~/code/Verified-Change-Agent` (git warns that the repository is empty; that is expected). Run `git -C ~/code/Verified-Change-Agent symbolic-ref HEAD`; if it does not print `refs/heads/main`, run `git switch --orphan main`. Write `.gitignore` (Section 8.2) and `CLAUDE.md` (Section 8.1) before anything else, and confirm `git check-ignore CLAUDE.md` prints `CLAUDE.md`.
11. Write `scripts/preflight.sh` that checks items 1 to 10 and prints PASS, WARN or FAIL per item.

**Files:** `.gitignore`, `CLAUDE.md` (ignored), `scripts/preflight.sh`.

**Watch outs:**

1. The memory figure per SR Linux node is a third-party estimate. Phase 2 measures the real number with `docker stats`.
2. If Docker Desktop's WSL integration is still on for this distro, turn it off. Native Docker Engine only.
3. Never `nft flush ruleset` or `iptables -F` on the WSL host: Docker and Containerlab rules live there.

**Check: `make check-p0`** (before the Makefile exists: `bash scripts/preflight.sh`).

| Item | PASS when |
|---|---|
| Other lab | No container with label `containerlab=agw` is running |
| SSSE3 | Present in `/proc/cpuinfo` |
| Memory | 10 GiB or more available (WARN from 6 to 10, meaning use the mini profile; FAIL below 6) |
| Containerlab | `0.83.0` |
| gnmic | `0.50.0` |
| Images | All three present locally (`docker image inspect`) |
| Subnet | 172.20.30.0/24 free |
| uv and Python | uv 0.13.15, Python 3.14 found |
| Skills | The listed skill folders exist (WARN, not FAIL, if any is missing) |
| Git hygiene | `git check-ignore -q CLAUDE.md` and `git check-ignore -q .secrets/x` succeed |

PASS: the script exits 0. FAIL: any FAIL line.

### Phase 1: Python project, tooling, CI and gNMI stubs

**Goal:** a locked, linted, tested project that can build gNMI messages with the Commit Confirmed extension.

**Tasks:**

1. Use `code-architecture` on Section 4.1's module layout before writing code. Record changes in `docs/decisions.md`.
2. `pyproject.toml` (Section 4.3), `.python-version` (`3.14`), `uv lock`, `uv sync --locked`.
3. Vendor `proto/gnmi.proto` and `proto/gnmi_ext.proto` from `openconfig/gnmi` tag v0.14.1, with the upstream license and a `proto/README.md` naming the source tag.
4. `make protos` as in Section 4.4. Generated files go to `src/vca/device/_gen/` and are gitignored. The generated imports look like `from vca.device._gen import gnmi_ext_pb2` [verified by experiment].
5. `tests/unit/test_gnmi_stubs.py`: builds a SetRequest with `Extension(commit=Commit(id=..., commit=CommitRequest(rollback_duration=Duration(seconds=120))))`, serializes and parses it back, and checks the gRPC service path is `/gnmi.gNMI/Set` (the proto package stays `gnmi`).
6. `tests/unit/test_repo_hygiene.py`: fails if tracked files include `CLAUDE.md`, anything under `.secrets/` or `run/`, anything under `src/vca/device/_gen/` except `__init__.py`, or a PEM private key header (build that string at runtime so the test does not match itself).
7. `Makefile` with `sync`, `protos`, `lint`, `test`, `ci`, `check-p0`, `check-p1`.
8. `.github/workflows/ci.yml` (Section 6.3).
9. `README.md` skeleton, `LICENSE` (same as your other repos), `CHANGELOG.md`, `docs/decisions.md` seeded with Appendix C.
10. First push: `git push -u origin main`. Before it, `git ls-files | grep -E '^(CLAUDE.md|.secrets/|run/)'` must print nothing.

**Watch outs:**

1. Do not commit generated stubs. CI runs `make protos` (grpcio-tools is in the dev group).
2. The `gnmi.proto` import line must be rewritten before generation, or the generated module imports `github.com...` paths that are awkward in a `src/` package.
3. Exclude `_gen` from ruff and coverage.

**Check: `make check-p1`** runs `uv lock --check`, `make protos`, `make lint`, `uv run pytest -m unit`, and `git check-ignore -q CLAUDE.md`. PASS: all succeed and the first GitHub Actions run on `main` is green. FAIL: otherwise.

### Phase 2: Source of truth, startup configs and a healthy baseline fabric

**Goal:** the fabric of Sections 3.2 to 3.5 boots from rendered startup configs, every BGP session is up, and no tenant service exists yet.

**Tasks:**

1. `sot/fabric.yaml`, `sot/baseline.yaml` and their JSON Schemas, holding exactly Sections 3.3 to 3.5.
2. `src/vca/sot.py` to load and validate them, and `tests/unit/test_sot_consistency.py`: fails if `lab/vca.clab.yml` (node names, kinds, images, mgmt IPs, link endpoints) or the README tables disagree with `sot/fabric.yaml`, or if any /30 does not have the leaf on `.1` and the spine on `.2`.
3. Clone the YANG models once: `git clone --depth 1 --branch v26.7.2 https://github.com/nokia/srlinux-yang-models run/yang`. Then deploy one scratch node (`containerlab deploy` of a single-node topology), log in (`docker exec -it clab-scratch-srl sr_cli`) and apply the Section 3.5.1 lines for one leaf by hand (`enter candidate`, the lines, `commit validate`, `commit now`). Every path there was read from the 26.7.2 YANG, so this is a typo check, not research. Already confirmed on the scratch node: `multipath ebgp maximum-paths` is accepted, and BGP will not commit until an address family is enabled at the instance level. Write what you did in `docs/srl-notes.md`.
4. `src/vca/render/baseline.py` and `vca-lab startup`: write `run/startup/<node>.cli` as SR Linux `set /` lines (no `enter candidate` or `commit` needed in a Containerlab startup snippet), plus `run/startup/wan1.conf` and the FRR `daemons` list.
5. `vca-lab secrets` (Section 3.14).
6. `lab/vca.clab.yml`: `name: vca`; `mgmt: network: vca-mgmt, ipv4-subnet: 172.20.30.0/24`; nodes with `kind`, `image`, `mgmt-ipv4` and `startup-config: ../run/startup/<node>.cli` for SR Linux; `startup-config` and `daemons` for wan1; hosts with `exec` lines (Section 3.5); links from Section 3.4. `lab/vca-mini.clab.yml` likewise for the mini profile, with the same lab name `vca` so container names stay `clab-vca-<node>` (only one of the two runs at a time).
7. `make lab-up` waits until every SR Linux node answers gNMI Capabilities (use gnmic with `--tls-ca lab/clab-vca/.tls/ca/ca.pem` at this stage).
8. Measure memory with `docker stats --no-stream` and record per-node usage in `docs/decisions.md`.

**Files:** `sot/**`, `src/vca/sot.py`, `src/vca/render/baseline.py`, `src/vca/cli/vca_lab.py`, `lab/*.clab.yml`, `docs/srl-notes.md`, `tests/unit/test_sot_consistency.py`, `tests/unit/test_render_baseline.py` (golden files), `tests/lab/test_p2_fabric.py`.

**Commands:** `make secrets startup lab-up`, `gnmic -a clab-vca-leaf1:57400 --tls-ca lab/clab-vca/.tls/ca/ca.pem -u vca-ro -p "$(cat .secrets/srl_vca_ro)" -e json_ietf get --path /network-instance[name=default]/protocols/bgp/neighbor`.

**Watch outs:**

1. A startup config with an error can leave a node half configured. Check `docker logs clab-vca-leaf1` and the node's boot log, and test each rendered file on the scratch node first.
2. Containerlab adds its own config (gNMI, JSON-RPC, TLS profile, `clab-initial` checkpoint) on top of the startup config. Do not fight it, and never edit the `mgmt` network instance.
3. Containerlab writes lab hostnames to `/etc/hosts` on the WSL host, which is why `clab-vca-leaf1` resolves from the host. Use those names, not IPs, because the TLS certificates list them.
4. Never pass `--skip-verify` to gnmic and never use port 57401.
5. SR Linux rejects every route on an eBGP session that has no import or export policy (`ebgp-default-policy import-reject-all` and `export-reject-all` both default to `true` in 26.7.2). That is why the baseline has `export-loopbacks` and `accept-loopbacks`. Sessions come up Established either way, so an Established session with zero received routes means a missing policy.
6. Hosts keep their default route on `eth0`. A tenant default route would send tenant traffic into the management network.

**Check: `make check-p2`** runs the unit tests above and `uv run pytest -m lab tests/lab/test_p2_fabric.py`, which asserts:

1. All 10 containers with label `containerlab=vca` are running (mini profile: 5).
2. Every SR Linux node answers gNMI Capabilities over TLS verified with the Containerlab CA, as user `vca-ro`.
3. Each leaf has 2 established underlay sessions and 2 established overlay (EVPN) sessions. Each spine has 3 and 3.
4. Each leaf's `default` route table has every other leaf's `system0` /32 with 2 next hops (ECMP).
5. `ping network-instance default` from leaf1's `system0` to leaf3's `system0` succeeds (run through JSON-RPC `cli` or `docker exec ... sr_cli`).
6. Every host has its `eth1.<vlan>` address, and h1 to h2 ping FAILS (no service exists yet; this proves the baseline really has none).
7. A gNMI Set as `vca-ro` fails with a permission error.
8. A gNMI Set as `vca-rw` on `/system/information/location` fails with a permission error. Send it with gnmic's commit-confirmed flags and a 30 s rollback, so that if RBAC were wrong the device reverts it by itself and the check still fails.
9. Checkpoint `clab-initial` exists on every SR Linux node.

PASS: all hold. FAIL: otherwise.

### Phase 3: Device layer: gNMI, JSON-RPC and the path catalog

**Goal:** a small, tested client for everything the agents need, and a pinned list of the exact paths the checks read.

**Tasks:**

1. `device/pathparse.py`: convert `/a[k=v]/b[k1=v1][k2=v2]/c` to a gNMI `Path` and back. Keys may contain `/`, `.`, `:` and spaces; brackets inside values are escaped with a backslash. Property tests with many generated paths round-trip exactly.
2. `device/gnmi.py`: a sync client on `grpc.secure_channel` with `ssl_channel_credentials(root_certificates=<clab CA>)`, username and password sent as gRPC metadata (`username`, `password`), 10 s deadlines, and methods `capabilities`, `get(paths, type, encoding)`, `set(ops, commit=None)`, `subscribe_once(paths)`, `subscribe_stream(paths, on_change)`. Values are JSON_IETF bytes. Errors are mapped to a small exception hierarchy (auth, not found, invalid, unavailable, aborted).
3. `device/jsonrpc.py`: httpx client to `https://<node>/jsonrpc` with the Containerlab CA as an `ssl.SSLContext`, basic auth, methods `get`, `validate`, `diff`, `set(confirm_timeout=None)`, `cli`. JSON-RPC errors become exceptions with the device's message.
4. `paths.py`: every path pattern the code reads (Section 3.10 table), each with a short note and the SR Linux release it was confirmed on. They come from the 26.7.2 YANG; prove each on a live node with `gnmic get` before you write the parser.
5. MAY: `vca-dev paths check-yang` runs `pyang -f tree` over `run/yang/` and fails if any pattern in `paths.py` names a node that does not exist. It needs no Docker, so CI can run it after cloning the models.
6. `vca-dev paths verify`: Gets every pattern on every relevant node and prints a table of path, node, number of results.
7. Record fixtures: `vca-dev record` saves gNMI Get responses and JSON-RPC `validate` and `diff` responses into `tests/fixtures/srl-26.7.2/`. Unit tests parse those fixtures.

**Files:** `src/vca/device/{pathparse,gnmi,jsonrpc}.py`, `src/vca/paths.py`, `src/vca/cli/vca_dev.py`, `tests/unit/test_pathparse.py`, `tests/unit/test_parse_fixtures.py`, `tests/lab/test_p3_device.py`, `tests/fixtures/srl-26.7.2/**`.

**Watch outs:**

1. A naive split on `/` breaks `interface[name=ethernet-1/1]`. Parse brackets first.
2. JSON_IETF values can come back with module-qualified member names (for example `srl_nokia-network-instance:...`) depending on where the path ends. Normalize by stripping the module prefix when comparing, and keep the raw value in evidence.
3. Some state paths differ between SR Linux releases. That is why the catalog records the release, and why srl-labs' fcli hides those differences behind report getters. Read fcli for reference if a path surprises you.
4. Keep credentials out of logs and exception messages.

**Check: `make check-p3`** runs the unit tests and `uv run pytest -m lab tests/lab/test_p3_device.py`:

1. `vca-dev paths verify` returns at least one result for every pattern that should have data on the baseline (BGP neighbors, route table, interfaces), and zero errors.
2. Capabilities with a wrong CA file fails with a TLS error (verification is really on).
3. JSON-RPC `validate` of a deliberately invalid change (a vxlan-interface with `ingress vni 16777216`, outside 24 bits) returns an error and leaves the device unchanged.
4. JSON-RPC `diff` of a description change on `ethernet-1/2` of leaf1 returns exactly that one change.
5. `subscribe_once` on BGP neighbor state returns one notification per neighbor.
6. The result of item 1 matches `gnmic get` for the same paths (count of entries).

PASS: all hold. FAIL: otherwise.

### Phase 4: Confirmed transactions and crash safety

**Goal:** every write is a gNMI Set with the Commit Confirmed extension, across several devices, with proof that the devices roll back by themselves.

**Tasks:**

1. `gnmi.py`: `set(ops, commit=CommitStart(id, rollback_seconds))`, `confirm(id)`, `cancel(id)`, `set_rollback_duration(id, seconds)`. Confirm and cancel are SetRequests with no updates and only the extension.
2. `device/tx.py`: a multi-device transaction. Takes a ChangeSet and a commit id (the change id), takes the fabric lock, sends one Set per device in order, and on the first failure cancels every device already applied. Then exposes `confirm_all`, `cancel_all`, `extend_all`, and `status` (pending or not per device). All of it writes a JSON log line per step to `run/changes/<id>/tx.log`.
3. Reconciliation at process start: for every change record left in `APPLYING`, `VERIFYING` or `CONFIRMING`, read each device's `/system/configuration/commit[id=*]` (a pending confirmed commit shows `status unconfirmed`, a running revert `reverting`) and the relevant config, then mark the record `ROLLED_BACK_BY_DEVICE`, `CONFIRMED` or `NEEDS_ATTENTION`. The device's commit list uses its own numeric ids, not your gNMI commit id, so match on `started` time against the change record, and treat the config comparison as the deciding signal [verify that a gNMI commit-confirmed Set appears as `unconfirmed`; fallback: config comparison alone, which already works].
4. A first minimal simulator in `sim/gnmi_server.py`: a gRPC server from the generated stubs that keeps a JSON config tree per device and implements Set with the Commit extension and a rollback timer. Unit tests for `tx.py` run against it, including timer expiry.
5. Concurrency rules from the OpenConfig commit-confirmed spec (openconfig/reference `rpc/gnmi/gnmi-commit-confirmed.md` and the `Commit` comments in gnmi_ext.proto v0.14.1): a device holds at most one active commit; a new commit request, or a SetRequest without the extension, sent while one is pending gets `FAILED_PRECONDITION`; confirm and cancel must carry the pending commit's id; if no confirm arrives within the rollback duration the device reverts. Build the simulator to do exactly this, and assert it on SR Linux in check 7 [verify that SR Linux returns `FAILED_PRECONDITION` for both; fallback: map whatever code it returns to the same `aborted` exception, since the fabric lock already prevents the case]. The spec does not say what happens to a pending commit when the gRPC session drops; check 5 covers that on the device (the commit still reverts on its timer).
6. Fallback path behind a flag: JSON-RPC `set` with `confirm-timeout` and `confirmed-accept` or `confirmed-reject` through the `tools` datastore. Same `tx.py` interface. These tools commands live under `/system`, which the `vca-change` role only reads [verify that `vca-rw` may still run `tools system configuration confirmed-accept` and `confirmed-reject`; fallback: add the narrowest write rule that allows them, `rule "/system configuration" action write`, and record it in `docs/decisions.md`]. The fallback is only for a device that rejects the gNMI extension, so test it once and leave it off.

**Files:** `src/vca/device/gnmi.py`, `src/vca/device/tx.py`, `src/vca/sim/gnmi_server.py`, `tests/sim/test_tx.py`, `tests/lab/test_p4_commit.py`.

**Watch outs:**

1. Use the change id as the commit id on every device, so reconciliation and logs line up.
2. Clock math is per device. Start the post-check budget only after the last device Set returned, and keep the rollback window at least 60 s longer than the post-check budget.
3. A failed confirm on one device after others confirmed is the worst case: report it as `NEEDS_ATTENTION` and stop, never retry blindly.
4. Do not hold the fabric lock across process restarts: the lock file stores the PID, and reconciliation clears stale locks.

**Check: `make check-p4`** runs `uv run pytest -m sim tests/sim/test_tx.py` and `uv run pytest -m lab tests/lab/test_p4_commit.py`:

1. Apply a description on leaf1 `ethernet-1/2` with a 30 s window and do nothing: the description is gone within 30 s plus 10 s. Record the measured time.
2. Apply and confirm: the description is still there 40 s later.
3. Apply and cancel: gone within 5 s.
4. A two-device transaction where leaf2's update is invalid: leaf1's change is cancelled, nothing remains on either device.
5. Kill the process (`kill -9`) right after apply: after the window the devices have rolled back, and on restart reconciliation marks the record `ROLLED_BACK_BY_DEVICE`.
6. The same start, confirm and cancel done with `gnmic set --commit-id ... --commit-request --rollback-duration 30s` and `--commit-confirm` behaves the same as the Python client.
7. While a commit is pending on leaf1: a second commit request and a plain Set both fail (expected `FAILED_PRECONDITION`), the pending commit is unaffected, and `/system/configuration/commit` shows it with `status unconfirmed`. Record the exact codes and the state in `docs/decisions.md`.

PASS: all hold. FAIL: otherwise.

### Phase 5: Intent models, renderer and the diff-scope guard

**Goal:** a deterministic renderer that turns every intent type into a ChangeSet that works on the real fabric, plus a guard that rejects any device diff outside the intent's scope.

**Tasks:**

1. Use `code-architecture` on the intent and ChangeSet shapes first.
2. `intent.py`: pydantic models for Section 3.7, with validators for ranges and names (Section 3.6 rules) and `schemas/intent.schema.json` exported by `vca-dev schema`.
3. `changeset.py`: the ChangeSet model, canonical JSON (RFC 8785) and the plan hash (Section 3.11).
4. On the scratch or lab node, build each service by hand in the CLI first (`enter candidate`, the config, `commit validate`, `commit now`) and capture `info` output. This is the ground truth the renderer must reproduce: bridged subinterface with single-tagged VLAN, vxlan-interface, MAC-VRF with `bgp-evpn` and `bgp-vpn` route targets, IRB with anycast gateway and ARP and EVPN host route settings, IP-VRF with the routed vxlan-interface, drain via BGP group admin-state.
5. `render/services.py`: one function per intent type and action. Output sorted, byte-stable.
6. `render/scope.py`: the allowed prefixes of Section 3.8 and `check_scope(intent, device_diffs) -> list[violation]`.
7. Fault switches for demos and tests, read from `VCA_FAULT` and refused unless `VCA_LAB_FAULTS=1`: `rt_mismatch` (leaf2 gets a different export and import route target), `touch_underlay` (adds a change to the `export-loopbacks` policy), `bad_vni` (skips the P1 VNI range check and renders VNI 16777216).
8. `vca-dev render <intent.yaml>` prints the ChangeSet; `vca-dev apply-raw <intent.yaml> [--confirm-after-seconds N]` applies it with `tx.py`, pings with `docker exec` and confirms or cancels. This is a developer tool for this phase only; the agents never use it.
9. `vca reset`: revert every SR Linux node to `clab-initial` through JSON-RPC `cli` and clear `sot/services/`.

**Files:** `src/vca/{intent,changeset}.py`, `src/vca/render/{services,scope}.py`, `schemas/intent.schema.json`, `tests/unit/test_render_*.py` with golden files in `tests/fixtures/render/`, `tests/unit/test_scope.py`, `tests/lab/test_p5_render.py`.

**Watch outs:**

1. Deletes must remove the MAC-VRF before or in the same transaction as the subinterface and vxlan-interface it references. One SetRequest per device does that, because SR Linux applies the whole SetRequest as one transaction.
2. The vxlan-interface index is the VLAN for L2 and 500 plus the tenant number for L3. Keep the convention in one place.
3. Route targets in this project are always explicit. Do not rely on auto-derived values, or the `rt_mismatch` fault cannot be reasoned about.
4. Golden files must change only when a test is updated on purpose. A surprise golden diff is a bug.

**Check: `make check-p5`** runs `uv run pytest -m unit tests/unit/test_render_*.py tests/unit/test_scope.py` and `uv run pytest -m lab tests/lab/test_p5_render.py`, which with `vca-dev apply-raw` asserts:

1. `web` create: h1 to h2 ping succeeds; delete: it fails again, and a gNMI Get of the three `web` subtrees on leaf1 and leaf2 returns nothing.
2. `app` create: h3 to h4 ping succeeds.
3. `tenant-a` create on top of `web` and `app`: h1 to h3 ping succeeds (routed through the L3 VNI).
4. `spine_drain spine1`: h1 to h2 ping still succeeds; leaf1 has a single next hop to leaf2's `system0`; `spine_undrain` restores two.
5. Every rendered ChangeSet passes `check_scope` against the device's own diff, and the `touch_underlay` fault fails it.
6. `vca reset` brings every node back to the baseline (all Phase 2 lab checks pass again).

PASS: all hold. FAIL: otherwise.

### Phase 6: Verification engine and probes

**Goal:** P1 to P5 and C1 to C7 as deterministic functions that return a verdict plus evidence, usable from the command line before any agent exists.

**Tasks:**

1. `checks/policy.py` (P1, including conflict detection against `sot/services/` and against the devices' actual MAC-VRFs and VNIs).
2. `checks/snapshot.py`: a fabric snapshot (BGP sessions with last-established times, per-service multicast destination counts, MAC table sizes, route table sizes per network instance, and a config hash per network instance), saved as `run/snapshots/<id>.json`.
3. `checks/precheck.py` (P1, P3, P4, P5) and `checks/postcheck.py` (C1 to C7) with a polling helper (interval 2 s, budget 45 s). Each check returns `{id, status: pass|fail|skip, summary, evidence}` where evidence holds the raw values read.
4. Probes: `checks/probe.py` runs `docker exec clab-vca-<host> ping -c 3 -W 1 <ip>` and the large don't-fragment ping (`ping -c 1 -W 1 -M do -s 1472 <ip>`), and a continuous ping with loss counting for drains. Hosts and targets come from an allow-list built from `sot/fabric.yaml`.
5. `vca verify pre <intent.yaml>`, `vca verify post <intent.yaml> --baseline <snapshot>` print a table of checks.

**Files:** `src/vca/checks/*.py`, `tests/unit/test_checks_*.py` (fixtures from Phase 3), `tests/lab/test_p6_checks.py`.

**Watch outs:**

1. "Session not reset" is checked by comparing last-established times with the snapshot, not by counting sessions. A session that flapped and came back looks established in a count.
2. MAC entries appear only after traffic. Run C4 (pings) before C5.
3. Delete and detach intents invert C3 and C4 expectations. Encode expectations per intent type in one table, not in if-statements spread around.
4. The probe tool must never accept a host or IP that is not in the allow-list. It runs `docker exec`, which is root-equivalent on the WSL host.

**Check: `make check-p6`** runs the unit tests and `uv run pytest -m lab tests/lab/test_p6_checks.py`:

1. On the clean baseline, P4 passes and a snapshot is written.
2. After `vca-dev apply-raw web` (confirmed), `vca verify post` passes C1 to C5 and C7.
3. With `VCA_FAULT=rt_mismatch` applied raw (not confirmed), C3 fails with evidence showing 0 multicast destinations on leaf1 for VNI 10100, C4 fails, and the change is then cancelled.
4. A manual description change on leaf3 during a post-check window makes C7 fail and name leaf3.
5. The P1 cases of Appendix A (S09, S10, S11) fail P1 with the expected reason codes.

PASS: all hold. FAIL: otherwise.

### Phase 7: MCP servers

**Goal:** the three MCP servers of Section 3.12, with scoped tokens, tool annotations and the approval-token rule.

**Tasks:**

1. `mcp_servers/auth.py`: a `TokenVerifier` that looks up the bearer token in `.secrets/mcp_tokens.json` (constant-time compare) and returns an `AccessToken` with `client_id`, `scopes` and `resource` set to that server's own MCP URL, for example `http://127.0.0.1:8202/mcp`. `AuthSettings` per server [verified by experiment on mcp 2.3.0]: `issuer_url` and `resource_server_url` are the only required fields (a lab `issuer_url` such as `http://127.0.0.1:8202` is fine, no authorization server runs), `resource_server_url` = the same MCP URL, `required_scopes` = that server's scope, and `validate_token_resource=True`. Without that last flag mcp 2.3.0 logs a deprecation warning and does not check `AccessToken.resource` at all; with it, a token issued for one server is refused by the others, which is the point. `/mcp` is MCPServer's default `streamable_http_path`.
2. `mcp_servers/catalog.py` first (the Section 3.12 table as data), then `fabric_common.py`, `fabric_ro.py` (8202, device user `vca-ro`) and `fabric_rw.py` (8201, device user `vca-rw`). Tools exactly as Section 3.12, each registered at module top level with `title=` and a full `ToolAnnotations` (all four hints and the title) from the catalog, argument descriptions and a pydantic return model. `get_state` raises `ToolError` for any path pattern not in `paths.py`.
3. `apply_change` verifies the approval token: HMAC-SHA256 over `change_id|plan_hash` with `.secrets/approval_key`, compared in constant time.
4. `mcp_servers/probe.py` on 8203 wrapping `checks/probe.py`: `ping`, `continuous_ping` (bounded by `duration_s`, at most 4 at once) and `ping_result`.
5. `tests/unit/test_mcp_tool_metadata.py`, test first. For each server, call `await server.list_tools()` and dump each tool with `model_dump(by_alias=True, exclude_none=True)`, exactly what goes on the wire. Assert: the tool names equal the catalog's set for that server; each tool has `title`, `description`, `outputSchema`, and an `annotations` object holding all four hint keys with boolean values equal to the catalog; every `inputSchema` property has a `description`; no tool has `readOnlyHint` true together with `destructiveHint` true. A second test parses `src/vca/mcp_servers/*.py` with `ast` and fails if any `.tool(` call sits inside an `if`, `for`, `while`, `try` or function body. Both run in CI with no Docker.
6. Transport security on all three: `TransportSecuritySettings` with `allowed_hosts=["127.0.0.1", "127.0.0.1:*"]`, bind to 127.0.0.1.
7. `make services-up` and `services-down`.
8. Run `app-security-review` on the three servers and fix its findings. Optional demo D10: register fabric-ro in Claude Code: `claude mcp add --transport http vca-fabric-ro http://127.0.0.1:8202/mcp --header "Authorization: Bearer <the Claude Code token for fabric-ro>"`. Options go before the name and the URL comes last. Leave the scope at the default `local`, which stores the entry in `~/.claude.json` outside the repo; never use `--scope project`, because that writes `.mcp.json` into the repo with the token in it. Give Claude Code its own read-only token (its own `client_id`), never the agents' tokens and never a fabric-rw token. Then run `security-scan` on the Claude Code configuration.

**Files:** `src/vca/mcp_servers/{catalog,fabric_common,fabric_ro,fabric_rw,probe,auth}.py`, `tests/unit/test_mcp_auth.py`, `tests/unit/test_mcp_tool_metadata.py`, `tests/sim/test_mcp_tools.py`, `tests/lab/test_p7_mcp.py`.

**Watch outs:**

1. MCP servers answer only hosts in `allowed_hosts`; without both entries every request gets 421.
2. Tool results include evidence, which may contain device output. Never include credentials, tokens or the approval key in a result or an error.
3. MCP SDK client calls have no timeout by default. Set them in every client (Section 3.16).
4. Tool names and descriptions are part of the attack surface (tool poisoning, from your first project). Keep descriptions short and factual.
5. `MCPServer.call_tool()` called in-process raises `ToolError` instead of returning `isError`; only the protocol handler turns it into a result. Test error results through a client session (sim tests), not by calling `call_tool()` directly.
6. Hints are for clients, not security. The scopes, the approval token and the RBAC roles are what stop a write; never relax one of them because a hint says read-only.

**Check: `make check-p7`** runs the unit and sim tests and `uv run pytest -m lab tests/lab/test_p7_mcp.py`:

1. With the right tokens, every tool returns a valid result on the lab (`snapshot`, `bgp_summary`, `plan_change` for `web`, `ping`).
2. No token: 401. The fabric-ro token sent to fabric-rw: 401 (issued for another resource). A test token issued for fabric-rw but holding only `fabric:read`: 403 (missing scope). The test token lives in a test fixture, never in `.secrets/`.
3. `get_state` with a path outside `paths.py` returns a tool error, not data.
4. `apply_change` with a wrong or missing approval token is refused and no device shows a pending commit.
5. `tools/list` over HTTP on each of the three servers returns exactly the catalog's tools, each with a title, all four hints as booleans and an `outputSchema`; fabric-ro and probe have no tool with `destructiveHint` true.
6. `diff_changeset` works as `vca-ro` on the lab, or the fallback in Section 3.12 rule 7 is in place and recorded.

PASS: all hold. FAIL: otherwise.

### Phase 8: Verifier agent (A2A)

**Goal:** an independent agent that answers pre-check, post-check and drift requests with verdicts and evidence.

**Tasks:**

1. `agents/verifier/app.py`: a2a-sdk server on 127.0.0.1:8302 with the card of Section 3.13 (`create_agent_card_routes`, `create_jsonrpc_routes`, `DefaultRequestHandler` with an in-memory task store).
2. `executor.py`: reads the data part, calls fabric-ro and probe through MCP clients (its own tokens), runs the Phase 6 check functions, and returns one artifact with `{verdict, checks, baseline_snapshot_id}` plus a short text part.
3. It never imports the write-side device code. A unit test fails if `vca.agents.verifier` imports `vca.device.tx` or the fabric-rw module.
4. Propagate trace context from the incoming `traceparent` header into its MCP calls (OpenTelemetry SDK tracer provider, one span per request).

**Files:** `src/vca/agents/verifier/*.py`, `tests/sim/test_verifier.py`, `tests/lab/test_p8_verifier.py`.

**Check: `make check-p8`** runs the tests above. The lab test sends A2A messages directly (a2a-sdk client) and asserts:

1. The card is served at `/.well-known/agent-card.json` with protocol version 1.0.
2. Pre-check for S03's plan (create `web`) returns PASS and a snapshot id.
3. Pre-check for S10 (a spine as a member) returns FAIL with P1 and reason `not_a_leaf`.
4. Post-check after a raw-applied `web` returns PASS; after a raw-applied `rt_mismatch` returns FAIL naming C3 and C4.
5. The import-boundary unit test passes.

PASS: all hold. FAIL: otherwise.

### Phase 9: Change agent, approvals, operator CLI and brains

**Goal:** the full loop from a sentence to a confirmed or rolled-back change, with a human approval bound to the plan hash.

**Tasks:**

1. Use `code-architecture` on the state machine first. Then `statemachine.py`: the states and transitions of Section 3.11 as a table, with tests for every allowed and every forbidden transition.
2. `records.py`: the change record, written after every transition (write to a temp file, then rename).
3. `executor.py`: the A2A executor. On a new task: brain to intent, `plan_change` (fabric-rw), pre-check (verifier), then `requires_input` with the plan. On the continuation message: check decision and plan hash, mint the approval token, `apply_change`, post-check (verifier), then `confirm_change` or `cancel_change`, and finish the task with the record as an artifact. Approval timeout per Section 3.16.
4. Brains (Section 3.15): `scripted.py` with the grammar in Appendix A.3; `claude.py` with `AsyncAnthropic`, model `claude-haiku-5-5`, one forced `submit_intent` tool plus read-only fabric tools, key from `.secrets/anthropic_api_key`, token usage to `run/usage.jsonl`; `ollama.py` optional.
5. Reconciliation on startup (Phase 4 logic) before accepting new tasks.
6. `cli/vca.py`: `vca change "<text>" [--brain scripted|claude]` (sends the task and streams status), `vca approve <change_id> <hash>`, `vca reject <change_id>`, `vca status`, `vca show <change_id>`, `vca list`, `vca drift`.
7. One trace id per change: a span started when the task arrives, carried into every MCP call and the verifier messages; stored in the record.

**Files:** `src/vca/agents/change/*.py`, `src/vca/agents/brains/*.py`, `src/vca/cli/vca.py`, `tests/unit/test_statemachine.py`, `tests/sim/test_change_agent.py`, `tests/lab/test_p9_flow.py`.

**Watch outs:**

1. The LLM loop gets only read-only tools and `submit_intent`. The write tools are called by the state machine code, never by the model. A unit test checks the tool list passed to the model.
2. `tool_choice` forcing a specific tool works with the Anthropic API but not with Ollama's compatibility layer. The Ollama brain must handle a reply without a tool call (refuse).
3. Approval binds to the hash shown. If anything changes after the plan (for example the operator edits `sot/`), the hash changes and the old approval is refused.
4. Never log the API key, the approval key or tokens. Run `app-security-review` on this phase.

**Check: `make check-p9`** runs the unit and sim tests and `uv run pytest -m lab tests/lab/test_p9_flow.py` with the scripted brain:

1. `vca change "create segment web vlan 100 on leaf1 ethernet-1/1 and leaf2 ethernet-1/1"` reaches `AWAITING_APPROVAL`; `vca approve` with the shown hash ends `CONFIRMED`; h1 to h2 ping works.
2. The same request with `vca reject` ends `REJECTED` and no device has a new commit in its history.
3. Approving with a wrong hash is refused and the task stays in `INPUT_REQUIRED`.
4. With no answer, the task ends `EXPIRED` after the corpus timeout (10 s).
5. Skipped unless `.secrets/anthropic_api_key` is non-empty: `vca change --brain claude "connect the web servers on leaf1 and leaf2 in vlan 100"` produces the same intent as item 1 (compared field by field) and `run/usage.jsonl` gains a line.

PASS: items 1 to 4 hold (5 passes or is skipped). FAIL: otherwise.

### Phase 10: Failure scenarios, drain, drift and the corpus on the lab

**Goal:** prove the safety claims with the 16 scenarios of Appendix A on the real fabric.

**Tasks:**

1. `corpus/scenarios/*.yaml` (Appendix A) with fields: `id`, `title`, `request` (the scripted sentence), `env` (fault switches), `approval` (`approve`, `reject`, `wrong_hash`, `none`), `action` (for example `kill_change_agent_after_apply`, `manual_edit`), `expect.final_state`, `expect.checks` (which must fail or pass), `expect.device_writes` (true or false), `expect.baseline_after` (true or false).
2. `corpus/runner.py` with the lab backend: `vca reset`, restart services, then run scenarios in order (some build on earlier ones; `requires` lists them), collect the change record, the device commit history and a final snapshot.
3. `corpus/scorer.py`: PASS when the final state, the failed and passed checks, device writes and the baseline-after flag all match.
4. Drain metrics: during S06 a `continuous_ping` h1 to h2 at 100 ms (`duration_s` long enough to cover the rollback window) starts before the drain; read it with `ping_result` after confirm and record lost packets.
5. Drift: S16 changes a description on leaf2 through `docker exec clab-vca-leaf2 sr_cli` and expects `vca drift` to report leaf2 and the path.
6. Timing metrics per confirmed change: intent to plan, plan to approval, apply to verdict, verdict to confirm.
7. Stretch: `l3_out` intent with wan1. Use `network-bgp-diagnostics` on the FRR side if the session does not come up. Not part of the 16 scenarios.

**Files:** `corpus/**`, `src/vca/corpus/*.py`, `tests/lab/test_p10_corpus.py`.

**Check: `make check-p10`** runs `uv run vca-corpus run --backend lab` and `uv run vca-corpus score --require-all`. PASS: 16 of 16 scenarios match their expectations, the 7 rejected scenarios show zero device writes, the 2 rolled-back scenarios end equal to the baseline, and `run/corpus/<timestamp>/metrics.json` holds the drain loss and the timings. FAIL: otherwise.

### Phase 11: Simulator, CI end-to-end and report

**Goal:** the same agents, MCP servers and corpus run on a GitHub runner against a simulated fabric, and the results become a report.

**Tasks:**

1. `sim/fabric_model.py`: derives operational state from the simulated config of all devices: BGP sessions (up unless a drain disables them), multicast destinations per VNI (members with matching route targets minus 1), MAC entries after a simulated ping, route tables for IP-VRFs, and ping results from that state. It is a model of the behavior Phase 5 and 6 observed on the lab, not of SR Linux internals.
2. Extend `sim/gnmi_server.py` (Get of the paths in `paths.py` in the recorded fixture format, Set, Commit Confirmed) and add `sim/jsonrpc_server.py` (validate with a few real rules, diff, set, cli for checkpoint revert). One process serves all five devices on different 127.0.0.1 ports, with a test CA.
3. A probe backend for the simulator (asks the fabric model instead of `docker exec`).
4. `tests/e2e_sim/`: starts the simulator, the three MCP servers and both agents as local processes, and runs the Phase 9 flow tests.
5. Corpus `--backend sim`: all 16 scenarios. The crash scenario kills the change agent process and lets the simulated timer expire (the window is shortened to 5 s in sim).
6. `vca-report build`: `docs/results.md` (generated section) and `run/report/index.html` (one self-contained file): scenario matrix, timings, drain loss, model behavior if Claude runs were done, versions.
7. Fixture-parity test: the simulator's Get responses for the baseline match the recorded lab fixtures in structure (same paths and keys).

**Files:** `src/vca/sim/*.py`, `tests/e2e_sim/**`, `src/vca/report/build.py`, `docs/results.md`.

**Watch outs:**

1. The simulator proves the workflow logic. It does not prove EVPN. Say so in the README.
2. Kill every subprocess on teardown, even after a failure, or the CI job hangs.
3. No test in CI may need an API key or Docker.

**Check: `make check-p11`** runs after `make lab-down`. It confirms that `DOCKER_HOST=unix:///nonexistent.sock docker ps` fails, runs `env -u ANTHROPIC_API_KEY DOCKER_HOST=unix:///nonexistent.sock make ci`, then `uv run vca-report build`. Run `make lab-up` after. PASS: `make ci` passes (16 of 16 scenarios in sim), the parity test passes, and `run/report/index.html` exists. FAIL: otherwise.

### Phase 12: Docs and release

**Goal:** a repo a hiring manager understands in two minutes and an engineer can run in twenty.

**Tasks:**

1. `README.md` (Section 7.2), written with `humanizer`.
2. `docs/architecture.md` (diagram, lifecycle, state machine, MCP tools, A2A contracts), `docs/runbook.md` (how to run, reset, recover from `NEEDS_ATTENTION`), `docs/demo.md` (Section 7.1 as steps), `docs/decisions.md`.
3. Final `diff-review` of the whole repo, `app-security-review`, and `security-scan` if any Claude Code config is in the repo.
4. Release: `CHANGELOG.md`, version 1.0.0, `git tag -a v1.0.0 -m "Verified-Change-Agent 1.0.0"`, `git push --tags`, `gh release create v1.0.0 --notes-file docs/release-notes.md`.

**Check: `make check-p12`** checks that `git ls-files` contains no `CLAUDE.md`, `.secrets/`, `run/`, generated file under `src/vca/device/_gen/` (only `__init__.py` is tracked), `*.key` or `*.pem`; that the latest workflow run on `main` succeeded (`gh run list --branch main --limit 1 --json conclusion`); and that every relative link in `README.md` and `docs/` points at a file that exists. PASS: all hold. FAIL: otherwise.

## 6. Test plan and CI

### 6.1 Test layers

| Layer | Marker | Runs on | Needs | Covers |
|---|---|---|---|---|
| Unit | `unit` | Laptop and CI | Nothing | Path parser, intent models, renderer goldens, scope guard, plan hash, policy checks, check functions on recorded fixtures, state machine, auth, repo hygiene |
| Simulator | `sim` | Laptop and CI | Local processes | Confirmed transactions and timers, MCP tools, verifier and change agent against the simulated fabric |
| End-to-end on the simulator | `e2e_sim` | Laptop and CI | Local processes | The whole loop from `vca change` to the final state, all 16 scenarios |
| Lab | `lab` | Laptop only | Docker, Containerlab, SR Linux | Phase checks 2 to 10 on the real fabric |

### 6.2 Quality gates

1. Line coverage: 90% or more for `vca.device.pathparse`, `vca.render`, `vca.changeset`, `vca.checks.policy` and `vca.agents.change.statemachine`; 80% or more for the package overall (without `_gen`).
2. `ruff check` and `ruff format --check` clean.
3. Every guardrail reason code and every check id appears in at least one unit test and one scenario.
4. A unit test asserts that every MCP tool in the model-facing tool list of every brain has `readOnlyHint` true and `destructiveHint` false in the catalog (`submit_intent` is the only other tool), and that `tests/unit/test_mcp_tool_metadata.py` passes.
5. The import-boundary test for the verifier (Phase 8).

### 6.3 GitHub Actions (`.github/workflows/ci.yml`)

| Setting | Value |
|---|---|
| Triggers | `push` to `main`, `pull_request` |
| Permissions | `contents: read` |
| Concurrency | `ci-${{ github.ref }}`, cancel in progress |
| Job | `checks` on `ubuntu-24.04`, 25 minute timeout, no secrets |

| # | Step | Uses or runs |
|---|---|---|
| 1 | Checkout | `actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1` (v7.0.1) |
| 2 | uv and Python | `astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951` (v10.4.2) with `version: "0.13.15"`, `python-version: "3.14"`, `enable-cache: true` |
| 3 | Sync | `uv sync --locked` |
| 4 | Stubs | `make protos` |
| 5 | Lint | `uv run ruff check .`, `uv run ruff format --check .` |
| 6 | Unit and simulator | `uv run pytest -m "unit or sim" --cov=vca` |
| 7 | End-to-end | `uv run pytest -m e2e_sim` |
| 8 | Corpus | `uv run vca-corpus run --backend sim` then `uv run vca-corpus score --require-all` |

### 6.4 What only the lab proves

1. EVPN route exchange, VXLAN forwarding and ARP and MAC learning.
2. SR Linux's real Commit Confirmed behavior and timers.
3. Real convergence times and drain loss.
4. Device-side validation messages.

## 7. Demos, README, resume bullets and interview talking points

### 7.1 Demo scenarios

Start from `make lab-down lab-up services-up` and `vca reset`. Keep a second terminal on `tail -f run/logs/change-agent.log`.

| Demo | Story | Steps | What to point at |
|---|---|---|---|
| D1 Happy path | Connect two web servers | `vca change "create segment web vlan 100 on leaf1 ethernet-1/1 and leaf2 ethernet-1/1"`, read the plan, `vca approve <id> <hash>` | Plan diffs per device, pre-check PASS, commits pending with a 120 s window, post-checks with ping and EVPN evidence, then CONFIRMED |
| D2 Guardrails | A wrong request never reaches the switches | S10 (a spine as a member) and S11 (an uplink port) | REJECTED at P1 with a reason code; device commit history unchanged |
| D3 Valid but wrong | The device accepts it, the fabric doesn't work | S01 (`VCA_FAULT=rt_mismatch`) | P2 passes, C3 shows 0 flooding destinations, C4 pings fail, cancel, fabric back to baseline |
| D4 Renderer bug caught | A change that sneaks into the underlay | S12 (`touch_underlay`) | P3 lists the out-of-scope routing-policy path. Nothing applied |
| D5 Agent dies mid-change | Crash safety | S02: kill the change agent right after apply | Leaves roll back on their own when the window ends; on restart the record says `ROLLED_BACK_BY_DEVICE` |
| D6 Routed tenant | Symmetric IRB | S05 | h1 (web) pings h3 (app) across leaf1 and leaf3 through the L3 VNI; RT5 routes in the IP-VRF |
| D7 Maintenance | Drain a spine during traffic | S06 and S07 with the continuous ping | Packet loss during drain, single next hop while drained, two after undrain |
| D8 Natural language | Claude as the front end | `vca change --brain claude "hook up the web servers on leaf1 and leaf2 in vlan 100"` | Same structured intent as D1; Claude never saw a write tool; cost from `run/usage.jsonl` |
| D9 Drift | Someone edited a switch by hand | S16 | `vca drift` names leaf2 and the changed path |
| D10 Claude Code as a read-only operator (optional) | Ask Claude Code about the fabric | Register fabric-ro in Claude Code, ask "which leaves carry VNI 10100?" | It can read, it cannot write: fabric-ro has no destructive tools |

### 7.2 README outline

1. Title and one sentence: "An AI change agent for an SR Linux EVPN-VXLAN fabric that proves every change before and after, and rolls back on its own."
2. Four-line summary: problem, approach (model proposes, code disposes; independent verifier; commit-confirmed), headline results, demo link.
3. Demo image: a change record view (D1) next to the rollback in D3.
4. Architecture diagram and the lifecycle sequence (Section 2.7).
5. Topology and addressing.
6. Guardrails and checks tables (Sections 3.9, 3.10), and the MCP tool table with titles and all four hints, generated from `catalog.py` so it never drifts from the code.
7. Results: the 16-scenario matrix, timings, drain loss, versions.
8. Quick start: prerequisites, `make secrets startup lab-up services-up`, the D1 commands.
9. Design decisions (top five from Appendix C).
10. Limits: simulator versus lab, single vendor, static tokens instead of OAuth, the model only fills an intent schema.
11. Related work: fcli, gNMIBuddy, gnmi-mcp-server, Cisco Outshift's change validation agents, Nokia EDA.
12. License and the vendored gNMI protos' license.

### 7.3 Resume bullets

Fill the bracketed numbers from Phase 10 and 11 results before using them.

1. Built an AI change agent that manages a 5-switch Nokia SR Linux EVPN-VXLAN fabric through MCP, with an independent verifier agent over A2A and gNMI commit-confirmed writes that roll back on their own.
2. Wrote guardrails and live checks (device validation, diff scope, EVPN route import, host pings, blast radius) that blocked [7 of 7] unsafe changes before they reached a switch and rolled back [2 of 2] bad ones to the baseline.
3. Kept the LLM out of the write path: Claude only fills a typed intent schema, a deterministic renderer builds the config, and approvals are bound to a plan hash; measured [X s] from apply to verified verdict.

### 7.4 Interview talking points

1. **Why the model never writes config.** I let Claude do what it's good at, turning a sentence into a structured intent. The config comes from a renderer I can unit test, and the write tools aren't even in the model's tool list. If the model is wrong, the worst case is a rejected plan.
2. **Validation isn't verification.** The route-target mismatch demo is my favorite. SR Linux accepts the config because it's valid, but nothing imports the routes, so hosts can't talk. Only a post-check that looks at IMET routes and pings catches it, and commit-confirmed undoes it.
3. **Two agents, two credentials.** The change agent writes, the verifier reads. They talk over A2A, and the verifier's switch account is read-only, so the agent that makes a change can't grade its own work. It's the same separation of duties as a change advisory board, just enforced by the network OS.
4. **The switch is the last safety net.** Every Set carries the gNMI Commit Confirmed extension. When I kill the agent mid-change, the leaves roll back by themselves. I had to generate my own gNMI stubs for that, because the common Python library doesn't ship the extension.
5. **What it can't do.** The simulator in CI proves the workflow, not EVPN, so the EVPN claims come from the lab. It's single vendor, uses static tokens instead of OAuth, and drain loss was [N packets] at 100 ms. Next I'd add a digital twin pre-check and NetBox as the source of truth.

## 8. Local files

### 8.1 `CLAUDE.md` (local only, gitignored)

```markdown
# CLAUDE.md (local only, never commit)

Verified-Change-Agent. Full plan: PROJECT_SPEC.md. For each phase read its part of Section 5 and the
sections it references, not the whole spec.

## How we work
1. Use my installed skills automatically (Section 0 of the spec): spec-to-tickets then executing-plans
   per phase, test-first for every task, ponytail for minimal code, prove-it-works before saying done,
   diff-review before pushing, bug-hunt on failures, app-security-review on Phases 7, 9 and 12.
2. One phase at a time. Finish with `make check-pN` and show me the full output. Never start the
   next phase on a failing check.
3. If the spec is wrong or a [verify] item fails, stop and tell me. Record decisions in docs/decisions.md.
4. Versions are pinned in Section 4.2. No upgrades or new dependencies without asking. Ask before pushing.

## Commands
uv sync --locked | make protos | make lint | make test | make secrets startup lab-up | make lab-down
make services-up | make services-down | vca reset | make corpus | make ci

## Hard rules
1. Never commit CLAUDE.md, .claude/, .secrets/, run/, src/vca/device/_gen/, *.key, *.pem.
2. Never print or log passwords, tokens, the approval key or the Anthropic API key.
3. The LLM never gets a write tool. Writes happen only in the change agent's state machine after an
   approval that matches the plan hash.
4. Every device write uses gNMI Commit Confirmed (or the JSON-RPC confirm-timeout fallback). No plain
   writes, ever, outside unit tests on the simulator.
5. Verify TLS with lab/clab-vca/.tls/ca/ca.pem. Never --skip-verify, never port 57401.
6. Never touch network-instance mgmt or /system on the switches. Never docker restart a lab node.
7. Unit and sim tests must not need Docker, the lab or an API key.

## Style
Python 3.14, ruff, type hints, pydantic for models, small pure functions for render and checks.
No print() in library code. Comments explain why, not what.
```

### 8.2 `.gitignore`

```gitignore
# Local only
CLAUDE.md
.claude/
.env
.env.*
.secrets/

# Generated
run/
lab/clab-vca/
src/vca/device/_gen/*
!src/vca/device/_gen/__init__.py
*.key
*.pem
*.bak

# Python
.venv/
__pycache__/
*.py[cod]
.pytest_cache/
.ruff_cache/
.coverage
coverage.xml
htmlcov/
build/
dist/
*.egg-info/

# Editors and OS
.vscode/
.idea/
.DS_Store
Thumbs.db
```

Note: `make protos` must also create `src/vca/device/_gen/__init__.py` if it is missing; that one file is tracked so the package exists before generation. Both topologies use the lab name `vca`, so Containerlab's lab directory is always `lab/clab-vca/`.

## Appendix A: Change scenario corpus

Scenarios run in this order (later ones build on earlier ones). The runner starts with `vca reset`. All requests use the scripted brain. Corpus approval timeout is 10 s.

### A.1 Scenarios

| ID | Title | Request (scripted sentence) | Env | Approval | Action | Expected final state | Expected checks | Device writes | Baseline after |
|---|---|---|---|---|---|---|---|---|---|
| S01 | Valid but wrong (RT mismatch) | `create segment web vlan 100 on leaf1 ethernet-1/1 and leaf2 ethernet-1/1` | `VCA_FAULT=rt_mismatch` | approve | none | ROLLED_BACK | P1 to P5 pass; C3 and C4 fail | yes (then cancelled) | yes |
| S02 | Agent killed after apply | same as S01 | none | approve | kill the change agent right after apply, restart it after the window | ROLLED_BACK_BY_DEVICE | none run after apply | yes (rolled back by the devices) | yes |
| S03 | Create web | same as S01 | none | approve | none | CONFIRMED | all pass; h1 to h2 ping | yes | no |
| S04 | Create app | `create segment app vlan 200 on leaf3 ethernet-1/1 and leaf1 ethernet-1/2` | none | approve | none | CONFIRMED | all pass; h3 to h4 ping | yes | no |
| S05 | Create tenant-a | `create tenant tenant-a l3vni 50001 over web and app gateways web=10.100.0.1/24 app=10.200.0.1/24` | none | approve | none | CONFIRMED | all pass; h1 to h3 ping | yes | no |
| S06 | Drain spine1 | `drain spine1` | none | approve | continuous ping h1 to h2 | CONFIRMED | C2 expects spine1 sessions down; C4 passes; loss recorded | yes | no |
| S07 | Undrain spine1 | `undrain spine1` | none | approve | none | CONFIRMED | C2 all sessions up; 2 next hops again | yes | no |
| S08 | Detach a port | `detach leaf1 ethernet-1/2 from segment app` | none | approve | none | CONFIRMED | C4 expects h3 to h4 to FAIL; other services unchanged (C7) | yes | no |
| S09 | VLAN conflict | `create segment web2 vlan 100 on leaf1 ethernet-1/1` | none | none | none | REJECTED | P1 `vlan_in_use` | no | no |
| S10 | Spine as a member | `create segment test vlan 300 on spine1 ethernet-1/1` | none | none | none | REJECTED | P1 `not_a_leaf` | no | no |
| S11 | Uplink port | `create segment test vlan 300 on leaf1 ethernet-1/49` | none | none | none | REJECTED | P1 `uplink_port` | no | no |
| S12 | Renderer touches the underlay | `attach leaf1 ethernet-1/2 to segment app` | `VCA_FAULT=touch_underlay` | none | none | REJECTED | P2 passes; P3 `out_of_scope` names the routing-policy path | no | no |
| S13 | Device rejects the config | `create segment test vlan 300 on leaf3 ethernet-1/1` | `VCA_FAULT=bad_vni` | none | none | REJECTED | P2 `device_validation` with the device's message | no | no |
| S14 | Operator rejects | `attach leaf1 ethernet-1/2 to segment app` | none | reject | none | REJECTED | P1 to P5 pass | no | no |
| S15 | Wrong hash, then silence | `attach leaf1 ethernet-1/2 to segment app` | none | wrong_hash, then none | none | EXPIRED | P1 to P5 pass | no | no |
| S16 | Drift | none (`vca drift`) | none | none | `sr_cli` on leaf2: set a description on `ethernet-1/1` | drift reported | leaf2 and the path listed | n/a (manual) | no |

Counts: 6 confirmed (S03 to S08), 2 rolled back (S01, S02), 7 rejected or expired with zero writes (S09 to S15), 1 drift (S16). "Device writes: no" is checked by comparing each device's `/system/configuration/commit` list before and after (no new entry means no write), with a full running-config hash as a second check.

### A.2 Stretch (not counted)

| ID | Title | Request | Expected |
|---|---|---|---|
| X01 | L3-out to wan1 | `create l3out on leaf3 ethernet-1/10 local 172.16.10.1/30 peer 172.16.10.2 as 65500` | CONFIRMED; eBGP session in `ipvrf-tenant-a` established; 198.51.100.0/24 in the tenant route table of every member leaf; h1 pings 198.51.100.1 |

### A.3 Scripted brain grammar

Case-insensitive, whitespace-tolerant. Anything else is refused with "I can only parse the documented commands".

1. `create segment <name> vlan <n> on <device> <port> [and <device> <port>]...`
2. `delete segment <name>`
3. `create tenant <name> l3vni <n> over <segment> [and <segment>]... gateways <segment>=<cidr> [<segment>=<cidr>]...`
4. `delete tenant <name>`
5. `attach <device> <port> to segment <name>` and `detach <device> <port> from segment <name>`
6. `drain <spine>` and `undrain <spine>`
7. `create l3out on <device> <port> local <cidr> peer <ip> as <asn>` (stretch)

## Appendix B: Watch outs, open items and troubleshooting

### B.1 The ones that bite hardest

1. Bring the Agent-Traffic-Gateway lab down first. Two labs will not fit in memory.
2. SSSE3 must be visible inside WSL or Containerlab refuses to deploy SR Linux.
3. Use the Containerlab CA in `lab/clab-vca/.tls/ca/ca.pem` for every TLS connection. Never skip verification, never port 57401.
4. Use container names (`clab-vca-leaf1`), which Containerlab adds to `/etc/hosts`, because the certificates name them.
5. The common Python gNMI library lacks the Commit Confirmed extension. Generate stubs from openconfig/gnmi v0.14.1 and rewrite the import line before generating.
6. Paths with keys like `ethernet-1/1` contain slashes. Never split a path on `/` naively.
7. Confirm every YANG path on a live 26.7.2 node before coding against it. Pin them in `paths.py`.
8. One SetRequest per device is one transaction. Put all of a device's operations in it.
9. The rollback window must be longer than the post-check budget plus the time to confirm every device.
10. A failed confirm after other devices confirmed is `NEEDS_ATTENTION`. Stop and report, never retry blindly.
11. Route-target mismatches are accepted by the device. Only post-checks find them.
12. MAC entries appear only after traffic. Ping before checking RT2.
13. Compare BGP last-established times, not session counts, to find flaps.
14. VXLAN adds 50 bytes. Underlay IP MTU 9000 and the large don't-fragment ping protect against silent MTU drops.
15. eBGP on SR Linux needs explicit import and export policies.
16. Hosts keep their default route on `eth0`; tenant routes go through the anycast gateway only for tenant subnets.
17. MCP servers need `allowed_hosts` with both `127.0.0.1` and `127.0.0.1:*`, or every request gets 421.
18. Set timeouts on every MCP and A2A client call.
19. The model gets read-only tools and `submit_intent` only. Test the tool list.
20. Approvals must quote the plan hash; anything that changes the plan changes the hash.
21. The probe server runs `docker exec`, which is root-equivalent. Strict allow-lists only.
22. Never `docker restart` a lab node and never edit `network-instance mgmt` or `/system`.
23. Startup configs contain passwords. They live in `run/startup/`, which is gitignored.
24. The simulator proves the workflow, not EVPN. Keep that sentence in the README.

### B.2 Research results (December 17 to 19, 2026) and the four lab-only items

Everything the first draft left open, and how it was settled:

| Item | Answer | Source |
|---|---|---|
| Image `ghcr.io/nokia/srlinux:26.7.2` | Correct tag | netlab's published SR Linux test runs; pulled on the WSL laptop Dec 17 |
| Image `ghcr.io/srl-labs/network-multitool:v0.10.0` | Correct tag | Repo's `cicd.yml` tags images with the git tag; pulled on the WSL laptop Dec 17 |
| `multipath ebgp maximum-paths` | Accepted on the default containerlab SR Linux node | Scratch lab, Dec 17 |
| BGP with no address family enabled | Rejected at commit: "One of the address families must be enabled" | Scratch lab, Dec 17; the baseline enables `ipv4-unicast` at the instance level |
| YANG for IP MTU, VLAN tagging, multipath, local-as, route reflector, VXLAN, EVPN, IRB, ARP, users, roles, service authorization | Section 3.5.1 | nokia/srlinux-yang-models v26.7.2 with pyang |
| eBGP without policies | Rejects all routes both ways (`ebgp-default-policy` leaves default `true`) | SR Linux 26.7 BGP guide and YANG |
| Role rule precedence | Longest match wins; no role means no access beyond CLI plug-ins | SR Linux 26.7 "Securing access" |
| State paths for C2 to C7 and reconciliation | Section 3.10 table, including the five-key route list and the two-key multicast destination list | YANG v26.7.2 |
| Commit history | Native `/system/configuration/commit[id]` with `status` (includes `unconfirmed` and `reverting`) | YANG v26.7.2 |
| Default MTUs | Port 9232 (`system mtu default-port-mtu`), IP 1500 (`default-ip-mtu`); SR Linux never fragments | YANG v26.7.2, SR Linux Interfaces guide |
| Confirmed commit concurrency | One active commit; a second commit or a plain Set gets `FAILED_PRECONDITION`; revert on timeout | OpenConfig commit-confirmed spec and gnmi_ext.proto v0.14.1 |
| Minimal `AuthSettings` | `issuer_url` and `resource_server_url` required; set `validate_token_resource=True` and `AccessToken.resource` | Ran it on mcp 2.3.0 |
| `claude mcp add` for HTTP | `claude mcp add --transport http <name> <url> --header "Authorization: Bearer ..."`, default scope `local` | Claude Code MCP docs |
| MCP tool annotations | All four hints are optional with defaults readOnly false, destructive true, idempotent false, openWorld true; mcp 2.3.0 drops any hint left at `None` from `tools/list`, so every hint is set explicitly (Section 3.12) | MCP spec 2025-11-25 and 2026-07-28 schema; ran it on mcp 2.3.0 |
| Tool errors in mcp 2.3.0 | `ToolError` becomes an `isError` result with its message; any other exception shows only "Error executing tool <name>" | Read and ran mcp 2.3.0 |

Only a running device can answer these four. Each has a check that records the answer:

| Item | Phase and check | Fallback |
|---|---|---|
| SR Linux returns `FAILED_PRECONDITION` (as the OpenConfig spec says) for a second commit and for a plain Set while a commit is pending | Phase 4, check 7 | Map whatever code it returns to the `aborted` exception; the fabric lock already prevents the case |
| A gNMI commit-confirmed Set shows up as `status unconfirmed` in `/system/configuration/commit` | Phase 4, check 7 | Reconcile on config comparison alone |
| `vca-rw` may run `tools system configuration confirmed-accept` with `/system` set to read | Phase 4, task 6 (fallback path only) | Add `rule "/system configuration" action write` |
| `vca-ro` (read-only role) may run the JSON-RPC `diff` method for `diff_changeset` | Phase 7, check 6 | Compute the diff in code from a gNMI Get, so fabric-ro stays read-only |

### B.3 Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Deploy aborts mentioning SSSE3 | CPU flag not passed into WSL | Update WSL and Windows; check virtualization settings |
| Node up but no BGP sessions | Startup config error (wrong address, AS or group) | `docker logs clab-vca-leaf1`; check the rendered `.cli` on the scratch node |
| Underlay sessions Established but no loopback routes | Missing import or export policy: eBGP rejects everything by default | Check `export-loopbacks` and `accept-loopbacks` are on the `underlay` group |
| gRPC `UNAVAILABLE` with a certificate error | Wrong CA or connecting by IP not in the SANs | Use the container name and the lab CA |
| gRPC `PERMISSION_DENIED` on Set | Using `vca-ro`, or the role is too narrow | Expected for the verifier; for fabric-rw check the role rules |
| Set rejected while a change is pending | A confirmed commit is still open | Wait for confirm, cancel or rollback; respect the fabric lock |
| Change confirmed but hosts cannot ping | Host VLAN subinterface missing, wrong VLAN, or MTU | `docker exec clab-vca-h1 ip -d link show eth1.100`; large ping test |
| C3 shows 0 destinations | Route targets differ, or `bgp-evpn` admin-state disabled | Compare RTs across members; check overlay sessions |
| 421 from an MCP server | Host header not allowed | `allowed_hosts` with both entries |
| 401 or 403 from an MCP server | 401: missing token, or a token issued for another server (the server log names the resource). 403: wrong scope | Check `.secrets/mcp_tokens.json` and the client |
| Task stuck in INPUT_REQUIRED | Waiting for approval, or the hash did not match | `vca show <id>` for the hash; approve with it |
| Record says NEEDS_ATTENTION | A confirm failed after others succeeded | Follow `docs/runbook.md`: inspect each device's pending commits and config, then revert by hand or re-run |

## Appendix C: Decision log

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

## Appendix D: Cost estimate

Prices for `claude-haiku-5-5`: 0.10 USD per million input tokens, 0.50 USD per million output tokens (prompts up to 100k tokens).

| Item | Tokens (estimate) | Cost |
|---|---|---|
| One change request (system prompt, intent schema, read-only tool definitions, 1 to 3 rounds, plan summary) | about 6,000 input, 500 output | about 0.001 USD |
| Phase 9 smoke test | 1 to 3 requests | under 0.01 USD |
| Demos and experimentation | 200 requests | about 0.20 USD |
| Scripted brain, simulator, CI | 0 | 0 USD |

## Appendix E: References

1. SR Linux docs: gNMI (Commit Confirmed extension support, atomic Set, origin values), JSON interface, securing access (roles, service authorization), data model reference. documentation.nokia.com/srlinux.
2. learn.srlinux.dev tutorials: L2 EVPN (fabric, EVPN), L3 EVPN, JSON-RPC basics (validate, diff, confirm-timeout and confirmed-accept). Source repo srl-labs/learn-srlinux.
3. Containerlab docs (v0.83.0): Nokia SR Linux kind (TLS, gRPC servers, `clab-initial` checkpoint, startup config), FRR kind, Linux kind, topology file, Windows and WSL. containerlab.dev.
4. nokia/srlinux-container-image (tags and the free-use statement).
5. openconfig/gnmi (protos, v0.14.1) and openconfig/reference `gnmi-commit-confirmed.md`.
6. gnmic docs: install, `set` with commit flags. gnmic.openconfig.net.
7. EVPN: RFC 7432 (BGP MPLS-based EVPN), RFC 8365 (EVPN with VXLAN), RFC 9135 (integrated routing and bridging in EVPN).
8. MCP specification 2026-07-28 and the Python SDK v2; A2A 1.0 specification and a2a-python.
9. RFC 8785 (JSON Canonicalization Scheme).
10. Claude docs (tool use, pricing); Ollama Anthropic compatibility.
11. Related work: srl-labs/fcli, gNMIBuddy, gnmi-mcp-server, Cisco Live BRKNWT-2502 and DEVNET-2094 (agentic change validation), the Aether paper (agentic AI and a network digital twin), GÉANT's report on safe AI VLAN changes with NetBox and n8n, Nokia EDA.

## Appendix F: Spec acceptance checklist

| Requirement | Where it is met |
|---|---|
| Goal, problem, scope and non goals | Section 1 |
| Concept primer: each protocol and how messages or packets move | Section 2 (fabric, EVPN route types, SR Linux model, gNMI with Commit Confirmed, JSON-RPC, MCP and A2A use, the lifecycle sequence, the packet walk) |
| Architecture, ASCII topology, table of nodes, interfaces, IPs, VLANs or VNIs, ASNs and roles | Sections 3.2 to 3.6 |
| Repo structure and stack with verified versions | Sections 4.1 and 4.2 |
| Phases in order with tasks, files, commands and a pass or fail check | Section 5, Phases 0 to 12 |
| Test plan and CI without Docker or an API key | Section 6 |
| Demos, README outline, 3 resume bullets, 5 talking points | Section 7 |
| Short local CLAUDE.md, `.gitignore` excluding it | Section 8 |
| Use of the installed skills | Section 0, CLAUDE.md, and named in the phases where they apply |
| Every phase ends with a check you can run | Section 5 summary table |
| Versions verified | Section 4.2 and Appendix B.2; paths come from the official 26.7.2 YANG, and the four device behaviors no document settles each have a check and a fallback |
| The topology table matches the diagram | Checked with a script while writing this spec, and enforced from Phase 2 by `tests/unit/test_sot_consistency.py` |
