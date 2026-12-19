# Targets from PROJECT_SPEC.md Section 4.4. Later phases add their own targets.
SHELL := /bin/bash
.SHELLFLAGS := -euo pipefail -c

GEN := src/vca/device/_gen
UPSTREAM_IMPORT := import "github.com/openconfig/gnmi/proto/gnmi_ext/gnmi_ext.proto";
LOCAL_IMPORT := import "vca/device/_gen/gnmi_ext.proto";

.PHONY: sync protos lint test ci check-p0 check-p1

sync:
	uv sync --locked

# The import rewrite must match, or protoc would look for github.com/... paths.
protos:
	mkdir -p $(GEN)
	test -f $(GEN)/__init__.py || : > $(GEN)/__init__.py
	cp proto/gnmi_ext.proto proto/gnmi.proto $(GEN)/
	grep -qxF '$(UPSTREAM_IMPORT)' $(GEN)/gnmi.proto || { echo "protos: gnmi.proto import line not found" >&2; exit 1; }
	sed -i 's#^$(UPSTREAM_IMPORT)$$#$(LOCAL_IMPORT)#' $(GEN)/gnmi.proto
	grep -qxF '$(LOCAL_IMPORT)' $(GEN)/gnmi.proto
	uv run python -m grpc_tools.protoc -I src --python_out=src --pyi_out=src --grpc_python_out=src \
		$(GEN)/gnmi_ext.proto $(GEN)/gnmi.proto

lint:
	uv run ruff check .
	uv run ruff format --check .

test:
	uv run pytest -m "unit or sim"

# Section 6.3 steps 7 and 8 (e2e_sim, corpus) join when their code exists (docs/decisions.md, row 22).
ci: lint protos test

check-p0:
	bash scripts/preflight.sh

check-p1:
	uv lock --check
	$(MAKE) protos
	$(MAKE) lint
	uv run pytest -m unit
	git check-ignore -q CLAUDE.md
