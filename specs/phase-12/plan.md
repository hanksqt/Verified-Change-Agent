# Phase 12 plan: docs and release

Goal: a repo a hiring manager understands in two minutes and an engineer can run in twenty
(PROJECT_SPEC.md Section 5, Phase 12; Sections 7.1 and 7.2).
Spec: PROJECT_SPEC.md Phase 12, Section 7.1 (demos), Section 7.2 (README outline), Appendix C.
Constraints: Python 3.14, pinned versions only, no new dependencies. Prose goes through humanizer: no
em dashes, every number true of the repo now. Anything generated from code is checked by a test so
the docs never drift. No secret, token or key in any doc or image. Tag, tag push and GitHub release
only after Hank says yes.

Decisions:
1. Generated blocks sit between named markers, `<!-- vca-report:NAME start -->` and
   `<!-- vca-report:NAME end -->`, so one splice function serves every file. `results` keeps its
   place in docs/results.md under the new marker names.
2. `vca-report docs` writes the blocks that come from code: `tools` (the MCP tool table from
   catalog.py, with title and all four hints) in README.md and docs/architecture.md, and `states` (a
   mermaid state diagram from statemachine.TRANSITIONS) in docs/architecture.md. A unit test fails if
   a committed file differs from what the command would write.
3. `vca-report build` also writes README.md's `results` block, shorter than docs/results.md: the
   scenario matrix, the median of each timing per backend, the drain loss and the versions.
4. The demo image (README item 3) is docs/img/demo.svg, written by `vca-report image` from the newest
   lab run: S03's record (the D1 sentence, CONFIRMED) beside S01's (the D3 rollback), each shown as
   `vca show` prints it. rich draws it with a template that has no external font or URL.
5. `vca-report links` checks that every relative link and image in README.md and docs/*.md points at
   a file that exists (code blocks ignored). `make check-p12` runs it with the git ls-files and CI
   checks of the spec.
6. Version 1.0.0 in pyproject.toml (uv.lock follows: it records the project's own version only),
   CHANGELOG 1.0.0, docs/release-notes.md. The tag and release commands wait for Hank.

Review focus:
1. Every command in README.md, docs/demo.md and docs/runbook.md runs as written on this repo.
2. No number in the docs disagrees with docs/results.md or the code.
3. The SVG and the HTML report load nothing from outside.
4. The docs never tell anyone to print a token or the approval key.
5. A doc a person edits by hand between markers is overwritten; the markers say so.

### Task 1: Named markers and generated tool and state blocks
Files: change `src/vca/report/build.py`, `docs/results.md`, `tests/unit/test_report.py`; create
`src/vca/report/docs.py`, `docs/architecture.md` (markers only), `tests/unit/test_report_docs.py`.
Produces: `vca-report docs`; `build.splice(doc, name, body)`.
Tests: the tool table has 17 rows with the four hints from catalog.py; the state diagram has one
arrow per transition and marks the final states; README.md and docs/architecture.md equal what the
command writes.
Commit: `feat(report): generated tool table and state diagram`

### Task 2: README results block
Files: change `src/vca/report/build.py`, `tests/unit/test_report.py`.
Tests: the README block holds the matrix, one median row per backend, drain and versions, and not the
per-scenario timings; the rest of README.md is kept.
Commit: `feat(report): results block in the README`

### Task 3: Demo image
Files: change `src/vca/cli/vca.py` (show lines as a pure function), `src/vca/report/build.py`;
create `docs/img/demo.svg`; test `tests/unit/test_report.py`, `tests/unit/test_vca_cli.py`.
Produces: `vca-report image`.
Tests: the SVG shows both change ids and states; it has no `url(` or `http` other than the SVG
namespace; `vca show` prints the same lines as before.
Commit: `feat(report): demo image from a lab run`

### Task 4: Architecture
Files: `docs/architecture.md`.
Content: component diagram (mermaid), the 2.7 lifecycle as a mermaid sequence diagram, the state
machine (generated), MCP tools (generated), the A2A contracts of both agents (skills, message parts,
artifacts, task states) taken from the agent cards and executors.
Commit: `docs: architecture`

### Task 5: Runbook and demo
Files: `docs/runbook.md`, `docs/demo.md`.
Content: runbook (start, stop, reset, the simulator, logs and records, a change stuck in
NEEDS_ATTENTION and how to recover it, after a WSL restart); demo D1 to D10 as steps, each with the
commands and what to point at.
Check: every command's syntax against `--help` and the scenario files; D1 run once on the lab.
Commit: `docs: runbook and demo`

### Task 6: README
Files: `README.md`.
Content: Section 7.2 in order, written with humanizer.
Commit: `docs: README`

### Task 7: Link check and the phase check
Files: create `src/vca/report/links.py`, `tests/unit/test_report_links.py`; change `Makefile`.
Produces: `vca-report links`, `make check-p12`.
Tests: a missing file, image or anchor-stripped path fails and is named; http links, anchors and links
inside code blocks are skipped.
Commit: `feat(report): link check and check-p12`

### Task 8: Release preparation
Files: `pyproject.toml`, `uv.lock`, `CHANGELOG.md`, `docs/release-notes.md`, `docs/decisions.md`.
Commit: `chore: version 1.0.0`

### Task 9: Whole-repo review
diff-review of the whole repo, app-security-review (secrets, input, auth, logs, transport). Fixes get
their own commits with a test each. security-scan only if `git ls-files .claude` lists anything.
