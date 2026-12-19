# Phase 5 plan: intent models, renderer and the diff-scope guard

Goal: a deterministic renderer that turns every intent type into a ChangeSet that works on the real
fabric, plus a guard that rejects any device diff outside the intent's scope.
Spec: PROJECT_SPEC.md Phase 5, Sections 3.6 (catalog), 3.7 (intents), 3.8 (ChangeSet, scope), 3.11
(plan hash).

Constraints: pinned deps only (pydantic, rfc8785, pyyaml). Every lab write goes through `tx.py`
(commit confirmed). Renderer output is a pure function of (intent, SoT), sorted, byte-stable.

Design (code-architecture, two shapes compared):
1. Intents are a pydantic discriminated union on `type`; the ChangeSet is a flat sorted tuple of ops
   `{device, op, path, value}` (Section 3.8), which `tx.py` already consumes. Rejected: a ChangeSet
   keyed by device, which would need a second shape for tx and for hashing.
2. Numbers that follow from one another live in `intent.py` only: L2 EVI = VLAN, L2 vxlan-interface
   index = VLAN, L2 VNI default 10000 + VLAN; L3 tenant number n = l3_vni - 50000, index = EVI =
   500 + n; route target `target:<overlay asn>:<vni>`.
3. Created services live in `sot/services/<name>.yaml` as their create intent. The renderer reads
   them for members (l3_tenant, port changes, deletes).
4. `check_scope` takes the SoT too, because l3_tenant members come from its segments.

Review focus:
1. Deleting a segment that tenant-a still uses: render must refuse, not leave a dangling IRB.
2. The same intent rendered twice: byte-identical output.
3. A diff that creates `interface irb0` (absent on the baseline) for an allowed subinterface.
4. A fault switch set without `VCA_LAB_FAULTS=1`: refused.
5. A port already in another segment, or an uplink, as a member.

### Task 1: intent models and schema
Files: `src/vca/intent.py`, `schemas/intent.schema.json`, `vca-dev schema`, test `tests/unit/test_intent.py`
Produces: `Intent` (union), `parse_intent(data) -> Intent`, `Member`, derived helpers.
Verify: `uv run pytest tests/unit/test_intent.py -q`

### Task 2: ChangeSet and plan hash
Files: `src/vca/changeset.py`, test `tests/unit/test_changeset.py`
Produces: `Op`, `ChangeSet` (sorted, `devices()`, `ops_for(device)`), `canonical(obj) -> bytes`
(RFC 8785), `plan_hash(intent, changeset, device_diffs) -> str`.
Verify: `uv run pytest tests/unit/test_changeset.py -q`

### Task 3: services in the SoT
Files: `src/vca/sot.py`, test `tests/unit/test_sot.py`
Produces: `Sot.services`, `save_service(root, intent)`, `remove_service(root, name)`.

### Task 4: renderer and faults
Files: `src/vca/render/services.py`, goldens `tests/fixtures/render/*.json`, intents
`tests/fixtures/intents/*.yaml`, test `tests/unit/test_render_services.py`
Produces: `render(intent, sot, fault=None) -> ChangeSet`, `fault_from_env(environ) -> str | None`.
Every golden is checked with JSON-RPC `validate` on the lab before it is kept.

### Task 5: diff-scope guard
Files: `src/vca/render/scope.py`, test `tests/unit/test_scope.py` with device diffs recorded on the lab
Produces: `allowed_prefixes(intent, sot) -> dict[device, list[str]]`,
`check_scope(intent, device_diffs, sot) -> list[str]`.

### Task 6: vca-dev render and apply-raw, lab check
Files: `src/vca/cli/vca_dev.py`, `tests/lab/test_p5_render.py`, `Makefile` (`check-p5`)
Checks 1 to 5 of Phase 5.

### Task 7: reset
Files: `src/vca/cli/vca_lab.py` (`reset`), test `tests/unit/test_vca_lab.py`
Reverts every SR Linux node to `clab-initial` and clears `sot/services/`; check 6 of Phase 5.
