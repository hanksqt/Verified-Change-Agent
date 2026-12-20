# SR Linux notes

What was tried on a live SR Linux 26.7.2 node, and what came of it. Newest first.

## Phase 7 (December 19, 2026)

- At baseline, with no service, `ping -i 0.1 -O -W 1 -w 2` from h1 to h2 reports 6 packets transmitted
  and 0 received: h1 never resolves h2, so ARP holds most packets back.
- `plan_change` for web as `vca-rw` (JSON-RPC validate and diff on leaf1 and leaf2) leaves nothing pending:
  `pending_commits` was empty on all five switches afterwards.

## Phase 6 (December 19, 2026)

- A cancelled commit-confirmed change stays in `/system/configuration/commit` with status `failed` and its
  `persist-id`; a confirmed one shows once, as `complete`. On leaf1 after the Phase 6 check: two `failed`
  (the cancelled fault and manual-change windows), then two `complete` (web, then reset).
- With `rt_mismatch` (leaf2 gets a different route target) leaf1 has 0 IMET destinations for VNI 10100 and
  h1 gets no reply from h2, so C3 and C4 fail as Section 3.10 expects.
- With web applied, the 1472-byte don't-fragment ping from h1 to h2 crosses VXLAN, so the lab MTU holds a
  1500-byte frame plus the VXLAN header.
- A gNMI CONFIG Get of `/network-instance[name=*]` returns `default` and `mgmt` on the baseline;
  `/tunnel-interface[name=vxlan1]/vxlan-interface[index=*]` returns nothing until a service exists.

## Phase 5 (December 19, 2026)

- The service payloads in `src/vca/render/services.py` validate on 26.7.2 and work: with web, app and
  tenant-a applied, h1 to h2, h3 to h4, h1 to h3 and h2 to h3 answered within 1 to 3 pings. Values such as
  `mac-vrf`, `bridged` and `use-system-ipv4-address` need no module prefix in gNMI JSON_IETF.
- JSON-RPC `diff` text marks closing braces unevenly (`+     }` under an unmarked opener), so the scope guard
  reads depth from indentation and ignores `}`. A subinterface under the absent `irb0` shows as
  `+     interface irb0 {`.
- Draining spine1 (both BGP groups `admin-state disable`) leaves leaf1 one next hop to leaf2's loopback;
  undrain restores two.
- The tools model `srl_nokia-tools-configuration.yang` keys `checkpoint` by `id`, a union of number and name,
  so `checkpoint[id=clab-initial]/revert` names the Containerlab checkpoint. As `vca-rw` the JSON-RPC tools `set`
  of that path is refused: `No authorization to execute command: 'set / system'`. `confirmed-accept` and
  `confirmed-reject` on the same datastore are allowed, so the role check treats them differently.
- Deleting a tenant leaves `interface irb0 {}` with no subinterfaces; a gNMI Get of `/interface[name=irb0]`
  then returns one update with an empty value, where a missing interface returns no update.
- A gNMI `replace` of a host port with `{"admin-state": "enable", "vlan-tagging": true}` removed its
  subinterfaces in the same transaction (reset's re-read saw exactly that value); JSON-RPC `diff` shows no
  change for a port already at baseline.
- Diffs in `tests/fixtures/srl-26.7.2/diffs.json` were recorded with web and app applied under commit
  confirmed, then cancelled.

## Phase 4 (December 19, 2026)

- Commit Confirmed over gNMI: the commit list entry gets `persist-id` = the client's commit id, `type private`,
  `name grpcrpc-N`, `status unconfirmed`; then `complete` (confirm) or `failed` (cancel, timer).
- While one is pending, a second commit request and a plain Set get `ABORTED` "Cannot commit transaction
  (commit confirmed in progress)". Confirm or cancel with another id: `ABORTED` "Commit confirmed was started
  for candidate 'grpcrpc-N' with persist-id 'A' (cannot reject commit using persist-id 'B')". With nothing
  pending: `ABORTED` "Commit confirmed confirm (reject, reset-timeout) command ignored (no commit confirmed in
  progress)".
- A schema error in a commit-confirmed Set is `INVALID_ARGUMENT` and leaves nothing pending.
- `set_rollback_duration` restarts the timer from the call.
- A gNMI Get of an unset leaf answers with no updates (not NOT_FOUND).
- JSON-RPC fallback: `set` with `"confirm-timeout": N` starts a confirmed commit with an empty persist-id;
  `set` with `"datastore": "tools"` and path `/system/configuration/confirmed-accept` or `confirmed-reject`
  ends it, as `vca-rw`. The same "commit confirmed in progress" texts come back as JSON-RPC errors.
- A WSL restart restarts the lab containers through Docker's restart policy, but without their links,
  host addresses, `/etc/hosts` entries or wan1. `make lab-up` (deploy with `--reconfigure`) restores the lab.

## Phase 3 (December 19, 2026)

- A gNMI Get with wildcards answers with one update per request: its path is the deepest concrete prefix
  (`/srl_nokia-network-instance:network-instance[name=default]/protocols/srl_nokia-bgp:bgp` for the
  neighbor list, `/` for `/interface[name=*]/oper-state`) and its JSON_IETF value holds the subtree, list
  members carrying their key leaves. A Get with every key given answers with the entry itself.
- Glob keys work: `/interface[name=ethernet-1/5*]` and `/network-instance[name=mac-*]` (empty on the
  baseline, no error). The five-key route list answers to a pattern with `*` on every key.
- Identityref values are module-qualified: `route-type` is `srl_nokia-common:bgp`.
- Subscribe ONCE answers with one update per neighbor, path ending at `neighbor[peer-address=...]`.
- gRPC with a CA bundle that lacks the lab CA fails with `Tls handshake failed ... CERTIFICATE_VERIFY_FAILED`
  (`UNAVAILABLE`). Using the node's own certificate as the trust root connects, so a "wrong CA" test must
  use an unrelated CA.
- JSON-RPC: errors come back with HTTP 200 and `{"error": {"code": -1, "message": ...}}`; bad credentials are
  HTTP 401. `validate` of `ingress vni 16777216` fails with `Must be an integer in range 1..16777215`.
  `diff` with `"output-format": "text"` answers CLI-style lines (`+         description p3-probe`).
- `vca-ro` may not run JSON-RPC `diff` or `validate`: both fail with `No authorization to execute command`.
  That answers the Phase 7 [verify] item early: `diff_changeset` needs the fallback of Section 3.12 rule 7.
- The JSON-RPC `cli` method needs the `cli` service: as `vca-rw` it fails with `User 'vca-rw' is not
  authorized to use CLI`. The corpus reset (`tools system configuration checkpoint clab-initial revert`)
  must use another path or user (Phase 10).

## Phase 2 (December 19, 2026)

Scratch node: `containerlab deploy` of a one-node topology (`kind: nokia_srlinux`, image
`ghcr.io/nokia/srlinux:26.7.2`, default type), then `docker exec -i clab-scratch-srl sr_cli` with the lines on
stdin between `enter candidate private name <n>` and `commit validate` / `discard now`.

- The leaf1 lines of Section 3.5.1 (now `tests/fixtures/startup/leaf1.cli`) passed `commit validate` and then
  `commit now`. The spine1 lines (`tests/fixtures/startup/spine1.cli`) passed `commit validate` after
  `tools system configuration checkpoint clab-initial revert`. Validating spine lines on top of committed leaf
  lines fails with `vlan tagging true inconsistent with subinterface 0`, which is the two roles disagreeing on
  `ethernet-1/1`, not a bad line.
- Every file `vca-lab startup` renders (spine1, spine2, leaf1, leaf2, leaf3) passed `commit validate` on the
  scratch node before the lab first booted.
- Policy match syntax in 26.7.2 is `statement 10 match prefix prefix-set <name>`; `export-policy` and
  `import-policy` are leaf-lists (`[export-loopbacks]`).
- Role rules: `rule / action write` unquoted, `rule "/system" action read` and `rule "/network-instance mgmt"
  action read` quoted, all accepted.
- gNMI as `vca-ro` (password in `GNMIC_PASSWORD`, TLS verified with the lab CA): Capabilities and Get work; a
  Set is refused with `No authorization to execute command`.
- gNMI as `vca-rw`: a commit-confirmed Set on `/system/information/location` is refused with
  `code = PermissionDenied`. A commit-confirmed Set on `/interface[name=ethernet-1/3]/description` succeeds,
  and `gnmic set --commit-cancel --commit-id <id>` removes it again.
- `ping 10.0.0.1 network-instance default -c 1 -I 10.0.0.1` works from `sr_cli`.
- `show network-instance default route-table ipv4-unicast prefix ...` is not valid CLI in 26.7.2; read the route
  over gNMI instead: `/network-instance[name=default]/route-table/ipv4-unicast/route[ipv4-prefix=<p>]` (partial
  key, returns `{"route": [...]}`) gives `next-hop-group`, and
  `/network-instance[name=default]/route-table/next-hop-group[index=<id>]` (full key) returns the entry itself
  with its `next-hop` list.
- The FRR config was dry-run with `vtysh -C --config_dir <dir>` in the `frr:containerlab-10.7.1` image: our file
  exits 0 with no line errors; a file with a misspelled command exits 2 and names the line.
- Containerlab 0.83 starts a `clab-vca-<node>-netns` helper container per SR Linux node, also labeled
  `containerlab=vca`, so a count of labeled containers is 15 for the full lab, not 10.
