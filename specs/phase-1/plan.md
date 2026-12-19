# Phase 1 plan: Python project, tooling, CI and gNMI stubs

Goal: a locked, linted, tested project that can build gNMI messages with the Commit Confirmed extension.
Spec: PROJECT_SPEC.md, Section 5 Phase 1, with Sections 4.1 to 4.4, 6.3, 8.2 and Appendix C.

Constraints:
- Versions exactly as Section 4.2; uv 0.13.15 and Python 3.14 only. No dependency outside 4.2 except the
  `uv_build` build backend (same range as Agent-Traffic-Gateway), recorded in docs/decisions.md.
- Generated stubs live only in `src/vca/device/_gen/` and are never tracked; `_gen/__init__.py` is the one
  tracked file there.
- Work on branch `feat/phase-1`; main gets one squashed commit `phase 1: Python project, tooling, CI and gNMI stubs`.

Review focus:
1. A fresh clone with no `_gen/` stubs: `make protos` must create `_gen/__init__.py` and the stubs, then tests pass.
2. The gnmi.proto import rewrite silently not matching (upstream line changes): `make protos` must fail, not
   generate a module that imports `github.com...`.
3. A test file placed under `tests/unit/` without a marker must still run under `-m unit`.
4. The hygiene test must not flag itself or PROJECT_SPEC.md, and must flag a tracked private key.
5. CI must not reference steps whose code does not exist yet (e2e_sim, corpus).

### Task 1: Architecture note and decision log
Files: create `docs/decisions.md`
Consumes: nothing
Produces: Appendix C rows 1 to 16, then build decisions 17 onward (Phase 0 and 1 rulings)
Tests: none (docs)
Verify: `grep -c '^| [0-9]' docs/decisions.md`, expected 16 or more
Commit: `docs: seed decision log`

### Task 2: Project skeleton and lock
Files: create `pyproject.toml`, `.python-version`, `uv.lock`, `src/vca/__init__.py`, `src/vca/device/__init__.py`,
`src/vca/device/_gen/__init__.py`, `tests/conftest.py`
Consumes: nothing
Produces: package `vca` importable; markers unit, sim, e2e_sim, lab, slow; tests marked by their folder under `tests/`
Tests: `tests/unit/test_markers.py`: a test in `tests/unit/` carries the `unit` marker without a decorator
Verify: `uv lock --check && uv sync --locked && uv run pytest -m unit -q`, expected `1 passed`
Commit: `build: python project and lock`

### Task 3: Vendor the gNMI protos
Files: create `proto/gnmi.proto`, `proto/gnmi_ext.proto`, `proto/LICENSE`, `proto/README.md`
Consumes: nothing
Produces: upstream files from openconfig/gnmi tag v0.14.1, byte-identical, with SHA-256 sums in the README
Tests: none (vendored data); verified by sha256sum against the README
Verify: `cd proto && sha256sum -c <(grep -E '^[0-9a-f]{64}  ' README.md)`, expected 3 OK
Commit: `build: vendor openconfig gnmi v0.14.1 protos`

### Task 4: make protos and the stub test
Files: create `Makefile` (targets `protos`), `tests/unit/test_gnmi_stubs.py`
Consumes: Task 2 package, Task 3 protos
Produces: `make protos` writes `_gen/gnmi_pb2.py`, `gnmi_ext_pb2.py`, `.pyi` and `_grpc.py` files; fails if the import rewrite did not apply
Tests: SetRequest with `Extension(commit=Commit(id=..., commit=CommitRequest(rollback_duration=Duration(seconds=120))))` round-trips through bytes; `gNMIStub` registers Set as `/gnmi.gNMI/Set`; generated gnmi_pb2 imports `vca.device._gen.gnmi_ext_pb2`
Verify: `make protos && uv run pytest tests/unit/test_gnmi_stubs.py -q`, expected `3 passed`
Commit: `feat(device): generate gNMI stubs with commit confirmed`

### Task 5: Repo hygiene test
Files: create `tests/unit/test_repo_hygiene.py`
Consumes: nothing
Produces: `violations(paths, read) -> list[str]` inside the test module, plus a test over `git ls-files`
Tests: flags CLAUDE.md, `.claude/x`, `.secrets/x`, `run/x`, `src/vca/device/_gen/gnmi_pb2.py`, `a.key`, `a.pem`, a file holding a PEM private key header; allows `src/vca/device/_gen/__init__.py`; the real tracked tree is clean
Verify: `uv run pytest tests/unit/test_repo_hygiene.py -q`, expected all passed
Commit: `test: repo hygiene`

### Task 6: Remaining Makefile targets
Files: modify `Makefile`
Consumes: Tasks 2 to 5
Produces: `sync`, `lint`, `test`, `ci` (lint, protos, test), `check-p0`, `check-p1`
Tests: run the targets
Verify: `make ci && make check-p1`, expected exit 0
Commit: `build: makefile targets for phases 0 and 1`

### Task 7: GitHub Actions
Files: create `.github/workflows/ci.yml`
Consumes: Task 6
Produces: Section 6.3 steps 1 to 6; steps 7 and 8 come with the phases that build e2e_sim and the corpus
Tests: YAML parses; pinned SHAs match Section 4.2
Verify: `uv run python -c "import yaml,sys; yaml.safe_load(open('.github/workflows/ci.yml'))"`, expected exit 0
Commit: `ci: lint, stubs and unit tests`

### Task 8: README, LICENSE, CHANGELOG
Files: create `README.md`, `LICENSE` (MIT, as Agent-Traffic-Gateway), `CHANGELOG.md`
Consumes: nothing
Produces: README skeleton following Section 7.2, marked work in progress
Tests: none (docs)
Verify: `make check-p1`, expected exit 0
Commit: `docs: readme skeleton, license, changelog`
