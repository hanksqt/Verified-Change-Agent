# Verified-Change-Agent 1.0.0

The first release. Verified-Change-Agent takes a change request for an SR Linux EVPN-VXLAN fabric,
plans it, checks it before and after, and rolls it back on its own when the fabric does not work
afterwards.

## What it does

- A model (or a scripted parser) turns a sentence into an intent. Code renders the config, and the
  model never gets a write tool.
- A separate verifier agent checks the plan before approval (P1 to P5) and the fabric after apply
  (C1 to C7), with read-only credentials.
- A person approves the exact plan by its hash. Every write is gNMI Commit Confirmed with a 120 s
  window, so a switch undoes the change by itself if nothing confirms it.
- Three MCP servers hold the switch credentials, and every tool has a title and all four hints.
  The two agents talk A2A.

## Results

All 16 scenarios pass on the Containerlab fabric and on the simulator: confirmed changes, rejections
by P1, P2, P3 and the operator, a rollback after a failed post-check, a rollback by the switches after the agent
is killed mid-change, an expired approval and drift. Draining a spine while h1 pinged h2 every
100 ms lost 0 of 1241 packets. The median confirmed change on the lab took 17.3 s from apply to
verdict. [docs/results.md](https://github.com/hanksqt/Verified-Change-Agent/blob/v1.0.0/docs/results.md)
has the full tables.

## Try it

`make ci` runs the tests and all 16 scenarios on the simulator, with no lab, Docker or API key. The
[README](https://github.com/hanksqt/Verified-Change-Agent/blob/v1.0.0/README.md#quick-start) shows
how to bring up the lab and make a first change, and
[docs/demo.md](https://github.com/hanksqt/Verified-Change-Agent/blob/v1.0.0/docs/demo.md) has ten
demos.

## Limits

SR Linux 26.7.2 only, static bearer tokens on 127.0.0.1, one change applied at a time, and the WAN
link intent is not built. The simulator's EVPN is a model, so only the lab runs show forwarding. The
[README](https://github.com/hanksqt/Verified-Change-Agent/blob/v1.0.0/README.md#limits) lists them
all, and
[CHANGELOG.md](https://github.com/hanksqt/Verified-Change-Agent/blob/v1.0.0/CHANGELOG.md) lists
what each of the thirteen phases, 0 to 12, added.
