# Changelog

## Unreleased

### Phase 1: Python project, tooling, CI and gNMI stubs
- Locked project on Python 3.14 and uv 0.13.15, with every version from Section 4.2 of the spec.
- gNMI protos vendored from openconfig/gnmi v0.14.1; `make protos` generates stubs that carry the Commit
  Confirmed extension.
- Unit tests for the stubs and for repo hygiene, ruff, and GitHub Actions CI.

### Phase 0: Preflight and repo bootstrap
- `scripts/preflight.sh` checks the laptop for the lab and only reports.
- `.gitignore` keeps CLAUDE.md, secrets and generated files out of git.
