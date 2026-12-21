# Runbook

Run every command from the repo root. `uv run` uses the locked environment from `uv sync --locked`.

## Start

1. `make lab-up` makes any missing secret, renders the startup configs, deploys the lab with
   Containerlab, then waits until every switch answers gNMI.
2. `make services-up` starts fabric-rw, fabric-ro, probe, the verifier and the change agent on
   127.0.0.1, in that order, in the background. A service that is already running is left alone.
   It refuses to start a service whose port something else holds, because a client would hand that
   process its bearer token.
3. `uv run vca status` asks the change agent for the changes not finished yet and the services in
   `sot/`. Any answer means the agent is up.

## Stop

`make services-down` stops the five services. `make lab-down` destroys the lab containers, and
`make lab-up` builds them again from the startup configs. Don't restart a single node with
`docker restart`: take the whole lab down and up.

## Reset to the baseline

Stop the services first, so no change starts while the reset runs:

```bash
make services-down
uv run vca-lab reset
make services-up
```

`vca-lab reset` takes every switch back to the baseline in one commit-confirmed change as `vca-rw`.
It deletes the service network instances, VXLAN interfaces and IRB, puts host ports back, enables any
BGP group a drain turned off, then empties `sot/services/` and removes `sot/drained.yaml`. Something
changed by hand outside those paths survives it; `make lab-down lab-up` is the full reset.

## The simulator

`make ci` runs the tests, the end-to-end flow and all 16 scenarios on a simulated fabric, with no lab,
Docker or API key. To use the simulator by hand:

```bash
uv run vca-sim up        # prints a VCA_SIM=... line: export it
export VCA_SIM=...       # the path it printed, run/sim/fabric.json
make services-up
uv run vca change "create segment web vlan 100 on leaf1 ethernet-1/1 and leaf2 ethernet-1/1"
make services-down
uv run vca-sim down
unset VCA_SIM
```

With `VCA_SIM` set, every device client and the probe talk to the simulator. A `VCA_SIM` that cannot
be read is an error, never a quiet fallback to the lab. A session by hand shares `sot/` and
`run/changes/` with the lab, so empty `sot/services/` afterwards. `uv run vca-corpus run --backend sim`
works in a copy, `run/sim-root/`, and leaves both alone. The simulator checks the workflow, not
EVPN: only the lab shows whether the fabric forwards.

## Logs and records

| Where | What |
|---|---|
| `run/logs/<service>.log` | One log per service: `change-agent`, `verifier`, `fabric-rw`, `fabric-ro`, `probe`, and `sim` for the simulator |
| `run/changes/<change_id>/record.json` | The change agent's record: request, intent, plan hash, check results, a time for each state, the end state and why |
| `run/changes/<change_id>/plan.json` | The plan fabric-rw stored: the ChangeSet and the diffs the plan hash covers |
| `run/changes/<change_id>/apply.json` | fabric-rw's side of the write and how it ended |
| `run/changes/<change_id>/devices.json`, `tx.log` | Per switch, what was sent, and each lock, set, confirm and cancel step with its time |
| `run/snapshots/` | The baseline snapshot P5 takes before apply; C1 to C7 compare against it |
| `run/usage.jsonl` | Model, purpose and token counts of every Claude brain call |
| `run/corpus/<timestamp>/` | One corpus run: a result per scenario and `metrics.json` |

`uv run vca list` prints every change, oldest first. `uv run vca show <change_id>` prints one change
and its states in order; `--json` prints the whole record. A change that was rejected at P1, P2 or P3
has no `tx.log`, because nothing was sent to a switch.

## A change in NEEDS_ATTENTION

`NEEDS_ATTENTION` is the end state for a change the agent could not settle on its own:

1. A confirm failed on one switch after another switch had already confirmed. The rest were
   cancelled, so the switches disagree.
2. A cancel failed on a switch. That switch still has the commit pending and takes it back by itself
   when the 120 s window ends.
3. At a restart, a switch held config that matched neither the change nor the state before it, or
   could not be read.
4. Every switch confirmed, but the change agent could not update `sot/services/`.

To recover:

1. `uv run vca show <change_id>`. The reason line names the switch and the step that failed, and
   `run/changes/<change_id>/tx.log` has every step per switch.
2. Wait until 120 s have passed since the change entered `APPLYING`, so no commit of it can still be
   pending.
3. `uv run vca drift` compares each switch with `sot/` and exits 0 when they agree. Then the fabric is
   fine and nothing is left to do.
4. If drift names a switch, reset to the baseline as above, then request again the services you
   still want. The reset empties `sot/services/`, so every service has to be requested again.

The record keeps `NEEDS_ATTENTION`: it is the history of what happened, and nothing changes it.

## After a WSL restart

A WSL restart stops every container and kills the services.

1. `make lab-up`. With `--reconfigure`, Containerlab builds every node again from its startup
   config, so the switches come back at the baseline.
2. `make services-up`. Pid files left from before are ignored when their process is gone. At start,
   fabric-rw and the change agent settle every change that was in flight: one waiting for an answer
   ends `EXPIRED`, and one whose config is gone from the switches ends `ROLLED_BACK_BY_DEVICE`.
3. The switches are at the baseline, but `sot/services/` still lists what was there before. Run the
   reset above to empty it, then request the services again.
