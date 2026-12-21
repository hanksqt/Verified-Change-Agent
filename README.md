# Verified-Change-Agent

An AI change agent for an SR Linux EVPN-VXLAN fabric that proves every change before and after, and rolls back on its own.

## Summary

A change to a data center fabric can be valid config and still break forwarding, and a script that
dies halfway leaves the switches somewhere in between. Here a model only turns the request into an
intent, and code renders the config. A separate verifier with read-only credentials checks it before
and after, a person approves the exact plan by its hash, and every write is gNMI Commit Confirmed, so
a switch takes the change back by itself if nothing confirms it. All 16 test scenarios pass on a
Containerlab fabric and on the simulator (the rollback after the agent is killed mid-change
included), and draining a spine lost 0 of 1241 pings. [docs/demo.md](docs/demo.md) has ten demos.

![vca show of a confirmed change (D1) beside a change the post-check rolled back (D3)](docs/img/demo.svg)

## Architecture

```mermaid
flowchart LR
    op["Operator<br/>vca CLI"] -- "A2A :8301" --> ca["Change agent<br/>brain: scripted or Claude"]
    ca -- "A2A :8302" --> ver["Verifier agent"]
    ca -- "MCP :8201" --> rw["fabric-rw<br/>as vca-rw"]
    ca -- "MCP :8202" --> ro["fabric-ro<br/>as vca-ro"]
    ver -- "MCP :8202" --> ro
    ver -- "MCP :8203" --> probe["probe"]
    rw -- "gNMI Set, Commit Confirmed<br/>JSON-RPC validate, diff" --> sw[("SR Linux<br/>spine1-2, leaf1-3")]
    ro -- "gNMI Get" --> sw
    probe -- "docker exec ping" --> hosts[("h1 to h4")]
```

Five processes run on 127.0.0.1. The operator uses `vca` to talk to the change agent over A2A. The
change agent plans through fabric-rw, asks the verifier agent to check, waits for an approval that
quotes the plan hash, then applies. Only the three MCP servers hold switch credentials: fabric-rw
writes as `vca-rw`, fabric-ro reads as `vca-ro`, and probe pings between the lab hosts. Each server
accepts only its own bearer token from `.secrets/mcp_tokens.json`.

The brain turns the operator's sentence into an intent. The default one is scripted and reads a fixed
set of sentences; `--brain claude` uses Claude Haiku 5.5 with fabric-ro's read-only tools and one tool to
submit the intent, and needs a key in `.secrets/anthropic_api_key`. Neither brain gets a write tool.

```mermaid
sequenceDiagram
    actor op as Operator (vca)
    participant ca as Change agent
    participant rw as fabric-rw
    participant ver as Verifier
    participant sw as SR Linux
    op->>ca: SendMessage "create segment web ..."
    ca->>ca: brain turns the sentence into an intent, renderer makes the ChangeSet
    ca->>rw: plan_change
    rw->>sw: JSON-RPC validate and diff
    rw-->>ca: diffs per device and the plan hash
    ca->>ver: precheck (plan hash)
    ver-->>ca: P1 to P5 verdict, baseline snapshot id
    ca-->>op: INPUT_REQUIRED with the plan and its hash
    op->>ca: approve change_id hash
    ca->>rw: apply_change (approval token for that hash)
    rw->>sw: gNMI Set with Commit Confirmed, 120 s
    ca->>ver: postcheck (baseline snapshot id)
    ver-->>ca: C1 to C7 verdict
    alt PASS
        ca->>rw: confirm_change
        rw->>sw: commit confirm
    else FAIL
        ca->>rw: cancel_change
        rw->>sw: commit cancel
    end
    ca-->>op: COMPLETED or FAILED, with the change record
```

[docs/architecture.md](docs/architecture.md) has the state diagram, every MCP tool and the A2A
contracts of both agents.

## Topology and addressing

Two spines, three leaves, one FRR WAN router and four hosts, all from `sot/fabric.yaml`. `lab/vca.clab.yml` starts all of them; `lab/vca-mini.clab.yml` starts spine1, leaf1, leaf2, h1 and h2 for a laptop with less memory. `tests/unit/test_sot_consistency.py` fails if these tables, the topology files or the source of truth disagree.

| Node | Container | Kind | Image | Role | ASN | Loopback | mgmt IPv4 |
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

| Link | Endpoint A | A address | Endpoint B | B address | Subnet | VLAN | Purpose |
|---|---|---|---|---|---|---|---|
| L1 | spine1:ethernet-1/1 | 192.168.11.2/30 | leaf1:ethernet-1/49 | 192.168.11.1/30 | 192.168.11.0/30 | none | underlay |
| L2 | spine1:ethernet-1/2 | 192.168.12.2/30 | leaf2:ethernet-1/49 | 192.168.12.1/30 | 192.168.12.0/30 | none | underlay |
| L3 | spine1:ethernet-1/3 | 192.168.13.2/30 | leaf3:ethernet-1/49 | 192.168.13.1/30 | 192.168.13.0/30 | none | underlay |
| L4 | spine2:ethernet-1/1 | 192.168.21.2/30 | leaf1:ethernet-1/50 | 192.168.21.1/30 | 192.168.21.0/30 | none | underlay |
| L5 | spine2:ethernet-1/2 | 192.168.22.2/30 | leaf2:ethernet-1/50 | 192.168.22.1/30 | 192.168.22.0/30 | none | underlay |
| L6 | spine2:ethernet-1/3 | 192.168.23.2/30 | leaf3:ethernet-1/50 | 192.168.23.1/30 | 192.168.23.0/30 | none | underlay |
| L7 | leaf1:ethernet-1/1 | trunk | h1:eth1 | 10.100.0.11/24 | 10.100.0.0/24 | 100 | host |
| L8 | leaf2:ethernet-1/1 | trunk | h2:eth1 | 10.100.0.12/24 | 10.100.0.0/24 | 100 | host |
| L9 | leaf3:ethernet-1/1 | trunk | h3:eth1 | 10.200.0.13/24 | 10.200.0.0/24 | 200 | host |
| L10 | leaf1:ethernet-1/2 | trunk | h4:eth1 | 10.200.0.14/24 | 10.200.0.0/24 | 200 | host |
| L11 | leaf3:ethernet-1/10 | 172.16.10.1/30 | wan1:eth1 | 172.16.10.2/30 | 172.16.10.0/30 | none | l3out |

The overlay is iBGP AS 65000 (set with `local-as`) with both spines as route reflectors. Every uplink runs IP MTU 9000 so full-size VXLAN packets fit. No tenant service exists until the agent creates one.

## Guardrails and checks

A change passes the pre-checks before any write and the post-checks inside its 120 s commit-confirmed
window. The change agent cancels the change on any failed post-check.

| Check | Passes when |
|---|---|
| P1 | The intent is valid and fits the SoT and what the leaves hold (`vlan_in_use`, `not_a_leaf`, `uplink_port` and others) |
| P2 | The switches accept the config (JSON-RPC validate) |
| P3 | Each switch's own diff stays inside the paths the intent may change |
| P4 | Every expected BGP session is up and every existing segment has its IMET routes |
| P5 | A baseline snapshot is saved under `run/snapshots/` |
| C1 | The running config holds every op of the change |
| C2 | Every session is up, except a drained spine's, which are down |
| C3 | Each leaf has the segment's IMET destinations, or none after a delete |
| C4 | Hosts answer 2 of 3 pings and a 1472-byte don't-fragment ping, or stop answering after a delete or detach |
| C5 | Remote host MACs are learnt over EVPN |
| C6 | Every tenant leaf has a route to each subnet |
| C7 | Nothing else moved: no other commit, no session re-established, no other network instance edited |

`vca verify pre <intent.yaml>` and `vca verify post <intent.yaml> --baseline <snapshot>` run them on
their own and print one line per check. `vca drift` asks the verifier whether any switch holds config
the source of truth does not explain.

Every MCP tool has a title and all four hints. This table is generated from
`src/vca/mcp_servers/catalog.py` by `uv run vca-report docs`, and a test fails if it falls behind:

<!-- vca-report:tools start: generated by vca-report, do not edit by hand -->
| Server | Tool | Title | Read-only | Destructive | Idempotent | Open world |
|---|---|---|---|---|---|---|
| fabric-ro | `list_devices` | List fabric devices | yes | no | yes | no |
| fabric-ro | `list_services` | List services | yes | no | yes | no |
| fabric-ro | `get_state` | Read device state | yes | no | yes | no |
| fabric-ro | `bgp_summary` | BGP summary | yes | no | yes | no |
| fabric-ro | `evpn_service_status` | EVPN service status | yes | no | yes | no |
| fabric-ro | `snapshot` | Take a fabric snapshot | no | no | no | no |
| fabric-ro | `diff_changeset` | Diff a plan against running | yes | no | yes | no |
| fabric-ro | `pending_commits` | Show pending commits | yes | no | yes | no |
| fabric-ro | `find_drift` | Find drift from the SoT | yes | no | yes | no |
| fabric-rw | `plan_change` | Plan a change | no | no | no | no |
| fabric-rw | `apply_change` | Apply a change | no | yes | no | no |
| fabric-rw | `confirm_change` | Confirm a change | no | yes | yes | no |
| fabric-rw | `cancel_change` | Cancel a change | no | yes | yes | no |
| fabric-rw | `extend_change` | Extend the rollback window | no | no | no | no |
| probe | `ping` | Ping between lab hosts | yes | no | yes | no |
| probe | `continuous_ping` | Start a continuous ping | no | no | no | no |
| probe | `ping_result` | Read a continuous ping | yes | no | yes | no |
<!-- vca-report:tools end -->

## Results

`make corpus` runs the 16 scenarios of Appendix A in [PROJECT_SPEC.md](PROJECT_SPEC.md) on the lab
(about 11 minutes) and scores them. `make ci` runs them on the simulator, and so does every CI run.
Each scenario sends a sentence to the change agent and answers the way its file says: approve,
reject, a wrong hash or nothing. Then it compares the final state, which checks passed and failed,
whether any switch got a new commit, and (for the two rollbacks) whether the fabric ended where it
began.

The simulator answers gNMI and JSON-RPC from a model of what the lab showed. That covers the agents,
the MCP servers, the checks, the approvals and every rollback path, but its EVPN is a model too, so
only the lab runs say whether the fabric really forwards. `uv run vca-report build` writes the block below from the newest runs, and
[docs/results.md](docs/results.md) adds the timings of each change and the Claude usage.

<!-- vca-report:results start: generated by vca-report, do not edit by hand -->
From `lab 20261221T004356Z`, `sim 20261221T010820Z`. The simulator proves the workflow logic, not EVPN: only lab runs exercise the fabric.

### Scenarios

| Scenario | Title | Expected | lab 20261221T004356Z | sim 20261221T010820Z |
|---|---|---|---|---|
| S01 | Valid but wrong (RT mismatch) | ROLLED_BACK | PASS | PASS |
| S02 | Agent killed after apply | ROLLED_BACK_BY_DEVICE | PASS | PASS |
| S03 | Create web | CONFIRMED | PASS | PASS |
| S04 | Create app | CONFIRMED | PASS | PASS |
| S05 | Create tenant-a | CONFIRMED | PASS | PASS |
| S06 | Drain spine1 | CONFIRMED | PASS | PASS |
| S07 | Undrain spine1 | CONFIRMED | PASS | PASS |
| S08 | Detach a port | CONFIRMED | PASS | PASS |
| S09 | VLAN conflict | REJECTED | PASS | PASS |
| S10 | Spine as a member | REJECTED | PASS | PASS |
| S11 | Uplink port | REJECTED | PASS | PASS |
| S12 | Renderer touches the underlay | REJECTED | PASS | PASS |
| S13 | Device rejects the config | REJECTED | PASS | PASS |
| S14 | Operator rejects | REJECTED | PASS | PASS |
| S15 | Wrong hash, then silence | EXPIRED | PASS | PASS |
| S16 | Drift | DRIFT_REPORTED | PASS | PASS |

### Median timings of the confirmed changes, in seconds

| Run | intent to plan | plan to approval | apply to verdict | verdict to confirm |
|---|---|---|---|---|
| lab 20261221T004356Z | 0.9 | 7.6 | 17.3 | 0.2 |
| sim 20261221T010820Z | 0.2 | 1.7 | 3.3 | 0.1 |

### Drain (S06): h1 to h2 every 100 ms while spine1 drains

| Run | Sent | Received | Lost | Loss |
|---|---|---|---|---|
| lab 20261221T004356Z | 1241 | 1241 | 0 | 0.00 % |
| sim 20261221T010820Z | 1272 | 1272 | 0 | 0.00 % |

### Versions

| Component | Version |
|---|---|
| python | 3.14.11 |
| frr | quay.io/frrouting/frr:containerlab-10.7.1 |
| linux | ghcr.io/srl-labs/network-multitool:v0.10.0 |
| nokia_srlinux | ghcr.io/nokia/srlinux:26.7.2 |
| verified-change-agent | 1.0.0 |
| a2a-sdk | 1.4.1 |
| mcp | 2.3.0 |
| anthropic | 2.22.0 |
| grpcio | 1.86.1 |
| pydantic | 2.14.4 |
<!-- vca-report:results end -->

## Quick start

You need Linux (I built it on WSL2 Ubuntu) with Docker, Containerlab 0.83.0, gnmic 0.50.0, uv 0.13.15
and Python 3.14, and 10 GiB of free memory for the full lab. `bash scripts/preflight.sh` checks all of that and only
reports. With 6 to 10 GiB, `make lab-up-mini` starts only spine1, leaf1, leaf2, h1 and h2; then start
the services with `VCA_PROFILE=mini make services-up` and reset with `uv run vca-lab reset --profile
mini`. I haven't run the mini lab end to end; every result here is from the full lab.

```bash
uv sync --locked
make protos                               # the gNMI stubs, into src/vca/device/_gen/
make secrets startup lab-up services-up
uv run vca change "create segment web vlan 100 on leaf1 ethernet-1/1 and leaf2 ethernet-1/1"
uv run vca approve <change_id> <hash>     # the line vca change printed
uv run vca show <change_id>
```

Without a lab, `make ci` runs the lint, the unit and simulator tests, the end-to-end tests and the
16 scenarios on the simulator. It needs no Docker or API key. [docs/runbook.md](docs/runbook.md)
covers stopping, resetting, the simulator, logs and recovery.

## Design decisions

1. Every write is gNMI Commit Confirmed, so a switch rolls the change back by itself even if every
   process dies before the confirm.
2. The model proposes and code disposes. The model fills an intent schema and a renderer makes the
   config, so the worst a bad model answer can do is get its plan rejected.
3. A separate verifier checks the change with read-only credentials, so the switch itself enforces
   that the checker cannot write.
4. The approval is bound to the plan hash through A2A `INPUT_REQUIRED`. Nobody can approve one plan
   and get another applied.
5. A diff-scope guard (P3) compares each switch's own diff with the paths the intent may touch. It
   catches renderer bugs that are still valid config.

[docs/decisions.md](docs/decisions.md) has all 116 decisions, each with its reason and what it costs if
it turns out wrong.

## Limits

- Only lab runs say whether EVPN forwards. The simulator tests the workflow against a model.
- One vendor: the renderer, the paths and the checks are written for SR Linux 26.7.2. The agent never
  changes wan1, the FRR router.
- The MCP servers check static bearer tokens with no authorization server and no expiry. Anyone who
  can read `.secrets/` can call them. The A2A and MCP endpoints are plain HTTP on 127.0.0.1.
- The two agents check no token. They listen on 127.0.0.1 only and refuse any request from a browser,
  but any local process can send a change, and approve it if it quotes the plan hash.
- The model only fills an intent schema, so the agent can do only what the schema says: create or
  delete a segment or a routed tenant, attach or detach a port, drain or undrain a spine. The
  `l3_out` intent for the WAN link is in the schema but refused.
- Changes apply one at a time. While one holds the fabric lock, a second apply is refused and
  nothing of it is written.

## Related work

- [fcli](https://github.com/srl-labs/nornir-srl) from srl-labs runs read-only show commands across a
  whole SR Linux fabric with Nornir.
- [gNMIBuddy](https://github.com/jillesca/gNMIBuddy) reads network state over gNMI and OpenConfig
  for LLMs through MCP, tested on Cisco XRd.
- gnmi-mcp-server and similar MCP servers give a model gNMI access to devices. In this project the
  model never gets a write tool.
- Cisco Outshift's [change validation agents](https://outshift.cisco.com/blog/agentic-ai-for-troubleshooting-and-change-management)
  test a change with several AI agents against a digital twin before it reaches production.
- [Nokia EDA](https://documentation.nokia.com/eda/25-8/books/user/introduction.html) is Nokia's
  data center automation platform, with network-wide transactions, dry runs, checks and rollback.

## License

MIT, see [LICENSE](LICENSE). The gNMI protos in `proto/` come from openconfig/gnmi v0.14.1 under the Apache
License 2.0, which is kept in [proto/LICENSE](proto/LICENSE).
