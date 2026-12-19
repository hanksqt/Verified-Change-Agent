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

Not built yet (Phase 2).

## Guardrails and checks

Not built yet (Phases 5 and 6).

## Results

Not built yet (Phase 11).

## Quick start

What runs today needs uv 0.13.15 and Python 3.14, and no lab:

```
make sync      # uv sync --locked
make protos    # generate the gNMI stubs into src/vca/device/_gen/
make test      # unit tests
make lint
```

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
