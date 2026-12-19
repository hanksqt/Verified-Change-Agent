# Phase 2 plan: Source of truth, startup configs and a healthy baseline fabric

Goal: the fabric of Sections 3.2 to 3.5 boots from rendered startup configs, every BGP session is up, and no tenant
service exists yet.
Spec: PROJECT_SPEC.md, Section 5 Phase 2, with Sections 3.2 to 3.5.1, 3.14 and Appendix B.

Constraints:
- SR Linux lines are the ones validated on the scratch node on December 19 (`commit validate`), recorded in
  `docs/srl-notes.md`. Every rendered file is validated there again before the lab boots.
- Passwords never reach argv, logs or test output: gnmic gets them through `GNMIC_USERNAME` and `GNMIC_PASSWORD`.
- `.secrets/` is 0700 and its files 0600; `run/startup/` files are 0600. Nothing is overwritten.
- Lab checks poll with a deadline (60 s unless stated), never sleep blindly.

Review focus:
1. `vca-lab secrets` run twice: the second run changes nothing and says so.
2. `vca-lab startup` with no secrets: exits non-zero with "run make secrets first", writes nothing.
3. A typo in `sot/fabric.yaml` (unknown device in a link, bad prefix): load fails naming the field.
4. A /30 with the spine on `.1`: the consistency test names the link.
5. `make lab-up` when a node never answers gNMI: fails after the deadline naming the node.

### Task 1: Source of truth and schemas
Files: create `sot/fabric.yaml`, `sot/baseline.yaml`, `sot/schemas/fabric.schema.json`, `sot/schemas/baseline.schema.json`, `sot/services/.gitkeep`, `src/vca/sot.py`, test `tests/unit/test_sot.py`
Consumes: nothing
Produces: `load(root: Path) -> Sot` (fields `fabric`, `baseline`, plain dicts), `SotError`
Tests: the repo's sot loads; a link to an unknown device fails naming it; a schema violation fails naming the field path
Verify: `uv run pytest tests/unit/test_sot.py -q`
Commit: `feat(sot): fabric and baseline source of truth`

### Task 2: Baseline renderer
Files: create `src/vca/render/__init__.py`, `src/vca/render/baseline.py`, goldens `tests/fixtures/startup/{leaf1,spine1}.cli` and `wan1.conf`, test `tests/unit/test_render_baseline.py`
Consumes: Task 1 `load`
Produces: `render_startup(sot: Sot, passwords: dict[str, str]) -> dict[str, str]` (file name to text)
Tests: leaf1 and spine1 match the scratch-validated goldens; wan1 matches; every SR Linux node and wan1 get a file and hosts do not
Verify: `uv run pytest tests/unit/test_render_baseline.py -q`
Commit: `feat(render): baseline startup configs`

### Task 3: vca-lab secrets and startup
Files: create `src/vca/cli/__init__.py`, `src/vca/cli/vca_lab.py`, test `tests/unit/test_vca_lab.py`; modify `pyproject.toml` (`vca-lab` script)
Consumes: Task 2 `render_startup`
Produces: `ensure_secrets(root) -> list[str]`, `write_startup(root) -> list[Path]`, CLI `vca-lab secrets`, `vca-lab startup`
Tests: secrets created 0600 in a 0700 dir; a second run creates nothing and keeps values; startup without secrets fails and writes nothing; startup files are 0600 and hold the secret passwords
Verify: `uv run pytest tests/unit/test_vca_lab.py -q`
Commit: `feat(cli): vca-lab secrets and startup`

### Task 4: Topologies and consistency test
Files: create `lab/vca.clab.yml`, `lab/vca-mini.clab.yml`, test `tests/unit/test_sot_consistency.py`; modify `README.md` (topology tables)
Consumes: Task 1 `load`
Produces: topology files; README node and link tables
Tests: node names, kinds, images, mgmt IPs, link endpoints and host exec addresses match sot in both files; README tables match; every /30 has the leaf on `.1` and the spine on `.2`
Verify: `uv run pytest tests/unit/test_sot_consistency.py -q`
Commit: `feat(lab): containerlab topologies`

### Task 5: Make targets, lab up, and the lab check
Files: modify `Makefile` (`secrets`, `startup`, `lab-up`, `lab-up-mini`, `lab-down`, `check-p2`), create `scripts/wait-gnmi.sh`, `tests/lab/test_p2_fabric.py`, `docs/srl-notes.md`; modify `docs/decisions.md` (memory per node)
Consumes: Tasks 3 and 4
Produces: a running full-profile lab and the nine Phase 2 assertions
Tests: the nine checks of Phase 2
Verify: `make check-p2`
Commit: `test(lab): phase 2 baseline fabric checks`
