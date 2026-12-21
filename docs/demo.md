# Demo

Ten demos on the lab, D1 to D10. Each gives the commands and what to point at. Run them from the
repo root.

## Setup

```bash
make lab-down lab-up
uv run vca-lab reset
make services-up
```

Keep a second terminal on `tail -f run/logs/change-agent.log`. It shows each call the change agent
makes to fabric-rw (port 8201), fabric-ro (8202) and the verifier (8302) as it happens.

Some demos play a scenario from `corpus/scenarios/` with the corpus runner, for example
`uv run vca-corpus run --backend lab --only S12`. It also plays the scenarios that one requires. The
runner stops the services and resets the fabric before and after, so run `make services-up` again
before the next demo you do by hand. Its results go to the newest `run/corpus/<timestamp>/` folder,
`uv run vca-corpus score` prints PASS or FAIL per scenario, and `uv run vca list` shows the changes it
made. Leave `uv run vca-report build` for full runs: it puts the newest run into README.md and
`docs/results.md`, even a run of three scenarios.

## D1: happy path

Connect two web servers.

```bash
uv run vca change "create segment web vlan 100 on leaf1 ethernet-1/1 and leaf2 ethernet-1/1"
uv run vca approve <change_id> <hash>
uv run vca show <change_id>
```

`vca change` prints the summary, the plan hash and the exact `vca approve` line to copy. Point at:

- `uv run vca show <change_id> --json`: `diffs` holds one diff per leaf, and `precheck` has P1, P3,
  P4 and P5 passing.
- `run/changes/<change_id>/tx.log`: the lock, a set on leaf1 and leaf2, then a confirm on each. Each
  set carries a 120 s rollback window, so a leaf would undo it alone if no confirm came.
- The post-check: C3 "IMET for VNI 10100 is present" and C4 "1 host pairs reach" (h1 pings h2 over
  the new segment), then `CONFIRMED`. On the lab it took 19 s from `APPLYING` to `CONFIRMED`.

## D2: guardrails

A wrong request never reaches the switches.

```bash
uv run vca change "create segment test vlan 300 on spine1 ethernet-1/1"
uv run vca change "create segment test vlan 300 on leaf1 ethernet-1/49"
```

Point at: each ends `REJECTED` with `P1 failed: not_a_leaf` or `P1 failed: uplink_port` and exits 1,
without asking for approval. Their folders under `run/changes/` hold a plan and a record but no
`tx.log`: nothing was sent to a switch.

## D3: valid but wrong

The switches accept the change, but the fabric does not forward. D1 left segment web in place, so
this resets first, then restarts the services with a fault that gives leaf2 a different route
target, so the two leaves ignore each other's routes:

```bash
make services-down
uv run vca-lab reset
VCA_FAULT=rt_mismatch VCA_LAB_FAULTS=1 make services-up
uv run vca change "create segment web vlan 100 on leaf1 ethernet-1/1 and leaf2 ethernet-1/1"
uv run vca approve <change_id> <hash>
make services-down && make services-up
```

The last line clears the fault. `uv run vca-corpus run --backend lab --only S01` plays the same
thing. Point at: the pre-check passes and the switches commit it, then the post-check fails with C3
"leaf1 has 0 IMET destinations for VNI 10100, not 1" and C4 "0 of 3 replies". The change is
cancelled and ends `ROLLED_BACK`, and `vca show` gives the explanation. `uv run vca drift` exits 0
afterwards: the fabric is back at the baseline.

## D4: renderer bug caught

A change that sneaks into the underlay.

```bash
uv run vca-corpus run --backend lab --only S12
```

S04 creates segment app and S08 detaches leaf1 ethernet-1/2 from it. S12 attaches the port again with
the `touch_underlay` fault. Point at:
`REJECTED` at P3, `out_of_scope` with the path `routing-policy / policy export-loopbacks / statement
99`. Nothing was applied.

## D5: agent dies mid-change

```bash
uv run vca-corpus run --backend lab --only S02
```

The runner kills the change agent right after apply, so nobody confirms. Point at: the leaves take the
change back by themselves when the 120 s window ends. When the agent starts again it finds no pending
commit and records `ROLLED_BACK_BY_DEVICE`: "no pending commit at restart and the running config is
back to before".

## D6: routed tenant

Symmetric IRB between two segments.

```bash
uv run vca-corpus run --backend lab --only S05
```

S05 creates tenant-a with L3 VNI 50001 over segments web (S03) and app (S04). Point at: C4 "4 host
pairs reach", including h1 in web to h3 in app across leaf1 and leaf3, and C6 "ipvrf-tenant-a routes
are present": the IP-VRF on each of the tenant's leaves has a route to both subnets.

## D7: maintenance

Drain a spine while traffic runs.

```bash
uv run vca-corpus run --backend lab --only S07
```

S07 (undrain) plays S03 and S06 (drain) first. During S06 the runner pings h1 to h2 every 100 ms.
Point at:

- The `drain` entry in the run's `metrics.json`: packets sent, received and lost while spine1
  drained. The last full lab run lost 0 of 1241.
- C2 evidence in the S06 record (`vca show <change_id> --json`): every leaf's sessions to spine1 are
  down and those to spine2 established. In S07 they are all established again.

## D8: natural language

Claude as the front end. This needs `.secrets/anthropic_api_key`.

```bash
uv run vca change --brain claude "hook up the web servers on leaf1 and leaf2 in vlan 100"
uv run vca show <change_id> --json
tail -1 run/usage.jsonl
```

Point at: the `intent` is the same as D1's. The brain only gets fabric-ro's
read-only tools and `submit_intent`; it never sees a write tool. `run/usage.jsonl` has the model and
token counts of each call. Approve or reject it like D1.

## D9: drift

Someone edited a switch by hand.

```bash
uv run vca-corpus run --backend lab --only S16
```

After S03, the runner changes the description of leaf2 ethernet-1/1 with `sr_cli` on the switch, the
way a person would, and asks the verifier for drift. It makes that edit with `commit confirmed` and
rejects it once drift is read, so leaf2 never keeps it. Point at: the S16 result in
`run/corpus/<timestamp>/S16.json` fails leaf2 only and names
`/interface[name=ethernet-1/1]/description`. `uv run vca drift` runs the same check at any time and
exits 1 when a switch differs.

## D10: Claude Code as a read-only operator (optional)

Ask Claude Code about the fabric through fabric-ro. This adds a server to Claude Code's settings in
`~/.claude.json`, token included, so run it yourself:

```bash
TOKEN=$(python3 -c 'import json; print(next(t["token"] for t in json.load(open(".secrets/mcp_tokens.json"))["tokens"] if t["client_id"] == "claude-code"))')
claude mcp add --transport http fabric-ro http://127.0.0.1:8202/mcp --header "Authorization: Bearer $TOKEN" >/dev/null
unset TOKEN
claude mcp list
```

The first output goes to `/dev/null` in case it repeats the header; `claude mcp list` shows whether
fabric-ro connected.

Start the services again and create segment web with D1's two commands, then ask Claude Code "which
leaves carry VNI 10100?". Point at: it
answers from fabric-ro's tools, and none of them can write (see the tool table in
[architecture.md](architecture.md#mcp-tools)). The `claude-code` token is accepted by fabric-ro only.
`claude mcp remove fabric-ro` takes it out again.
