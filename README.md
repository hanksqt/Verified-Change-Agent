# Verified-Change-Agent

An AI change agent for an SR Linux EVPN-VXLAN fabric that proves every change before and after, and rolls back on its own.

Status: work in progress. The plan is in [PROJECT_SPEC.md](PROJECT_SPEC.md), built one phase at a time, and
[CHANGELOG.md](CHANGELOG.md) lists the phases that are done. Sections below marked "not built yet" fill in as
their phases land.

## Summary

Not built yet (Phase 12).

## Architecture

Not built yet. Section 3 of the spec has the design for now.

## Topology and addressing

Two spines, three leaves, one FRR WAN router and four hosts, all from `sot/fabric.yaml` (Section 3 of the spec has the diagram). `lab/vca.clab.yml` starts all of them; `lab/vca-mini.clab.yml` starts spine1, leaf1, leaf2, h1 and h2 for a laptop with less memory. `tests/unit/test_sot_consistency.py` fails if these tables, the topology files or the source of truth disagree.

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

A change passes pre-checks before any write and post-checks inside its commit-confirmed window. The
change agent (Phase 8) will cancel a change on any failed post-check.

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

`vca verify pre <intent.yaml>` and `vca verify post <intent.yaml> --baseline <snapshot>` run them on the lab
and print one line per check.

Agents reach the fabric only through three MCP servers on 127.0.0.1: fabric-ro (8202) reads as `vca-ro`,
fabric-rw (8201) plans and applies as `vca-rw`, and probe (8203) pings between lab hosts. Each one takes
only its own bearer token from `.secrets/mcp_tokens.json`. `make services-up` starts them.

The verifier agent (`http://127.0.0.1:8302/`, A2A) runs the pre-checks before approval and the post-checks
after apply. It reads the fabric only through fabric-ro and probe and judges only the stored plan whose
hash it was given. `make services-up` starts it after the MCP servers.

The operator talks to the change agent (`http://127.0.0.1:8301/`, A2A) through `vca`.
`vca change "create segment web vlan 100 on leaf1 ethernet-1/1 and leaf2 ethernet-1/1"` prints the plan,
its hash and the line to approve it. `vca approve <change_id> <hash>` applies it with commit confirmed,
waits for the post-check and confirms it or rolls it back, and `vca reject <change_id>` drops it. With
no answer in 5 minutes the change expires. `vca show <change_id>` prints one change and `vca list` all
of them. The default brain reads only the documented sentences; `--brain claude` uses Claude Haiku 5.5
with read-only tools and needs a key in `.secrets/anthropic_api_key`. Neither brain can write. The
change agent's own code makes the write calls, after the approval.

`vca drift` asks the verifier whether any switch holds config the source of truth does not explain,
and prints each switch with the paths that differ. The source of truth is `sot/fabric.yaml`, the
services in `sot/services/`, and `sot/drained.yaml`, which lists a spine from its confirmed drain to
its undrain. `vca-lab reset` empties `sot/services/` and removes `sot/drained.yaml`.

`make corpus` runs the 16 scenarios of Appendix A on the lab (about 11 minutes) and scores them. Each
scenario sends a sentence to the change agent and answers the way its file says: approve, reject, a
wrong hash, or nothing. It then checks the final state, the checks that passed and failed, whether any
switch got a new commit, and, for the two rollbacks, that the fabric ended where it began.

## Results

The 16 corpus scenarios pass on the lab (`make corpus`, about 11 minutes) and on the simulator
(`make ci`, and every CI run). [docs/results.md](docs/results.md) has the scenario matrix for both,
the timings of each confirmed change and the packets lost while spine1 drained.
`uv run vca-report build` regenerates it, plus `run/report/index.html`.

The simulator (`vca-sim`) proves the workflow logic: the agents, the MCP servers, the checks, the
approvals and every rollback path. It does not prove EVPN. Its switches answer gNMI and JSON-RPC
from a model of what the lab showed, so only lab runs say anything about the fabric itself.

## Quick start

What runs today needs uv 0.13.15 and Python 3.14, and no lab:

```
make sync      # uv sync --locked
make protos    # generate the gNMI stubs into src/vca/device/_gen/
make test      # unit and simulator tests
make lint
make ci        # what CI runs: also the end-to-end tests and the 16 scenarios on the simulator
```

`make ci` needs no lab, Docker or API key. `uv run vca-sim up` starts the simulated fabric on its own
and prints a `VCA_SIM=...` setting. With that exported, `vca-dev` and the services `make services-up`
starts talk to the simulator instead of the lab. `uv run vca-sim down` stops it.

`bash scripts/preflight.sh` checks the laptop for the lab (Containerlab, gnmic, images, memory) and only reports.

## Design decisions

See [docs/decisions.md](docs/decisions.md).

## Limits

Not built yet (Phase 12).

## Related work

Not built yet (Phase 12).

## License

MIT, see [LICENSE](LICENSE). The gNMI protos in `proto/` come from openconfig/gnmi v0.14.1 under the Apache
License 2.0, which is kept in [proto/LICENSE](proto/LICENSE).
