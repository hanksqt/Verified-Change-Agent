# Targets from PROJECT_SPEC.md Section 4.4. Later phases add their own targets.
SHELL := /bin/bash
.SHELLFLAGS := -euo pipefail -c

GEN := src/vca/device/_gen
UPSTREAM_IMPORT := import "github.com/openconfig/gnmi/proto/gnmi_ext/gnmi_ext.proto";
LOCAL_IMPORT := import "vca/device/_gen/gnmi_ext.proto";

.PHONY: sync protos lint test ci secrets startup lab-up lab-up-mini lab-down check-p0 check-p1 check-p2 check-p3 check-p4 check-p5 check-p6 check-p7 check-p8 check-p9 check-p10 check-p11 check-p12 corpus services-up services-down e2e corpus-sim

TOPO := lab/vca.clab.yml
MINI := lab/vca-mini.clab.yml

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
	uv run ruff check --no-cache .
	uv run ruff format --no-cache --check .

test:
	uv run pytest -m "unit or sim"

secrets:
	uv run vca-lab secrets

startup:
	uv run vca-lab startup

lab-up: secrets startup
	containerlab deploy -t $(TOPO) --reconfigure
	bash scripts/wait-gnmi.sh $(TOPO)

lab-up-mini: secrets startup
	containerlab deploy -t $(MINI) --reconfigure
	bash scripts/wait-gnmi.sh $(MINI)

# Both topologies use the lab name vca, so this removes either one.
lab-down:
	containerlab destroy -t $(TOPO) --cleanup

# Section 6.3 steps 7 (end-to-end) and 8 (corpus).
e2e:
	uv run pytest -m e2e_sim

# The 16 scenarios on the simulator; `secrets` only adds missing files (CI starts with none).
corpus-sim: secrets
	uv run vca-corpus run --backend sim
	uv run vca-corpus score --require-all

ci: lint protos test e2e corpus-sim

check-p0:
	bash scripts/preflight.sh

check-p1:
	uv lock --check
	$(MAKE) protos
	$(MAKE) lint
	uv run pytest -m unit
	git check-ignore -q CLAUDE.md

# VCA_PROFILE=mini when the mini lab is up.
check-p2:
	uv run pytest -m unit tests/unit/test_sot.py tests/unit/test_sot_consistency.py \
		tests/unit/test_render_baseline.py tests/unit/test_vca_lab.py
	uv run pytest -m lab tests/lab/test_p2_fabric.py

check-p3:
	uv run pytest -m unit tests/unit/test_pathparse.py tests/unit/test_parse_fixtures.py \
		tests/unit/test_gnmi_client.py tests/unit/test_jsonrpc.py tests/unit/test_paths.py
	uv run pytest -m lab tests/lab/test_p3_device.py

check-p4:
	uv run pytest -m sim tests/sim/test_gnmi_sim.py tests/sim/test_tx.py
	uv run pytest -m lab tests/lab/test_p4_commit.py

check-p5:
	uv run pytest -m unit tests/unit/test_render_services.py tests/unit/test_render_baseline.py \
		tests/unit/test_scope.py tests/unit/test_intent.py tests/unit/test_changeset.py \
		tests/unit/test_vca_lab.py tests/unit/test_vca_dev.py
	uv run pytest -m sim tests/sim/test_reset.py
	uv run pytest -m lab tests/lab/test_p5_render.py

check-p7:
	uv run pytest -m unit tests/unit/test_mcp_auth.py tests/unit/test_mcp_tool_metadata.py \
		tests/unit/test_mcp_common.py tests/unit/test_mcp_fabric_ro.py \
		tests/unit/test_mcp_fabric_rw.py tests/unit/test_mcp_probe.py tests/unit/test_checks_probe.py \
		tests/unit/test_checks_postcheck.py tests/unit/test_vca_lab.py
	uv run pytest -m sim tests/sim/test_mcp_tools.py
	uv run pytest -m lab tests/lab/test_p7_mcp.py

check-p8:
	uv run pytest -m unit tests/unit/test_read_side.py tests/unit/test_verifier_boundary.py \
		tests/unit/test_verifier_fabric.py tests/unit/test_verifier_checks.py \
		tests/unit/test_checks_postcheck.py tests/unit/test_mcp_probe.py \
		tests/unit/test_mcp_tool_metadata.py tests/unit/test_vca_lab.py
	uv run pytest -m sim tests/sim/test_verifier.py
	uv run pytest -m lab tests/lab/test_p8_verifier.py

check-p9:
	uv run pytest -m unit tests/unit/test_statemachine.py tests/unit/test_records.py \
		tests/unit/test_brain_scripted.py tests/unit/test_brain_claude.py \
		tests/unit/test_change_executor.py tests/unit/test_vca_cli.py tests/unit/test_vca_lab.py \
		tests/unit/test_mcp_fabric_rw.py tests/unit/test_sot.py tests/unit/test_verifier_fabric.py
	uv run pytest -m sim tests/sim/test_change_agent.py tests/sim/test_verifier.py tests/sim/test_tx.py
	uv run pytest -m lab tests/lab/test_p9_flow.py

corpus:
	uv run vca-corpus run --backend lab
	uv run vca-corpus score

check-p10:
	uv run pytest -m unit tests/unit/test_drift.py tests/unit/test_corpus_model.py \
		tests/unit/test_corpus_scorer.py tests/unit/test_corpus_runner.py \
		tests/unit/test_corpus_cli.py tests/unit/test_mcp_fabric_ro.py \
		tests/unit/test_mcp_tool_metadata.py tests/unit/test_brain_claude.py
	uv run pytest -m sim tests/sim/test_verifier.py
	uv run vca-corpus run --backend lab
	uv run vca-corpus score --require-all
	uv run pytest -m lab tests/lab/test_p10_corpus.py

services-up:
	uv run vca-lab services up

services-down:
	uv run vca-lab services down

check-p6:
	uv run pytest -m unit tests/unit/test_checks_core.py tests/unit/test_checks_probe.py \
		tests/unit/test_checks_policy.py tests/unit/test_checks_snapshot.py \
		tests/unit/test_checks_precheck.py tests/unit/test_checks_postcheck.py \
		tests/unit/test_vca_cli.py tests/unit/test_paths.py tests/unit/test_vca_dev.py
	uv run pytest -m lab tests/lab/test_p6_checks.py

# Section 5 Phase 11: everything CI runs with the lab destroyed, Docker out of reach and no API key in
# the environment, then the report (docs/decisions.md, row 108). Run make lab-down first, lab-up after.
NO_DOCKER := unix:///nonexistent.sock

# Section 5, Phase 12: nothing private or generated is tracked, the latest CI run on main passed, and
# every relative link in README.md and docs/ resolves. .claude/ is added from CLAUDE.md's hard rule 1.
check-p12:
	@found=$$(git ls-files | { grep -E '(^|/)CLAUDE\.md$$|^\.claude/|^\.secrets/|^run/|^src/vca/device/_gen/|\.key$$|\.pem$$' || true; } \
		| { grep -vx 'src/vca/device/_gen/__init__.py' || true; }); \
	if [ -n "$$found" ]; then echo "check-p12: tracked but must not be:" >&2; echo "$$found" >&2; exit 1; fi
	@echo "git ls-files: no CLAUDE.md, .claude/, .secrets/, run/, generated stub, *.key or *.pem"
	@conclusion=$$(gh run list --branch main --limit 1 --json conclusion --jq '.[0].conclusion'); \
	echo "latest workflow run on main: $${conclusion:-none}"; test "$$conclusion" = success
	uv run vca-report links
	uv run pytest -q tests/unit/test_report_docs.py tests/unit/test_report_links.py

check-p11:
	@if getent hosts clab-vca-leaf1 >/dev/null; then \
		echo "check-p11: the lab is up; run make lab-down first" >&2; exit 1; fi
	! DOCKER_HOST=$(NO_DOCKER) docker ps
	env -u ANTHROPIC_API_KEY DOCKER_HOST=$(NO_DOCKER) $(MAKE) ci
	uv run vca-report build
	test -f run/report/index.html
