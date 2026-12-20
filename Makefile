# Amazon Corporate Intelligence Assistant — operator entrypoints.
# All paths are relative to acia/. GNU make is expected (use WSL/Git Bash on Windows).
#
# Permission gate: `up`, `down`, `snapshot` publish steps, KB sync, `context`,
# `eval`, `tracing-on` and `tracing-off --apply` mutate/spend on AWS. Run them only
# with explicit approval for that action.

SHELL := /bin/sh
UV ?= uv
PY := $(UV) run python
PYTEST := $(UV) run pytest
REGION ?= us-east-1
PROFILE ?=
ACIA_PHASE ?= 0
export ACIA_PHASE

# Optional flags (all OFF by default per plan)
ENABLE_AURORA ?= false
ENABLE_HOSTED_UI ?= false
export ENABLE_AURORA ENABLE_HOSTED_UI

.PHONY: help test hygiene synth phase0-checks up down snapshot context eval report \
        tracing-on tracing-off tracing-status demo web-deploy clean

help:
	@echo "ACIA PoC targets:"
	@echo "  make test            Run local unit tests (no live AWS calls)"
	@echo "  make hygiene         Scan git-tracked files for secrets/IDs (must pass before commits)"
	@echo "  make synth           Synthesize the CDK app (no AWS calls)"
	@echo "  make phase0-checks   Read-only AWS/environment checks -> artifacts/phase0/"
	@echo "  make up              Build/rebuild the full deployed PoC (requires approval)"
	@echo "  make down            Export-safe teardown + tracing post-state (requires approval)"
	@echo "  make snapshot        Fetch/build/validate/publish the frozen snapshot (requires approval)"
	@echo "  make context         Provision/update AWS Context from artifacts/context-state.json"
	@echo "  make eval            Run the harness evaluation (requires approval; pilot first)"
	@echo "  make report          Generate sanitized evaluation report"
	@echo "  make tracing-on      Enable CloudWatch Transaction Search if pre-state was off (approval)"
	@echo "  make tracing-off     Restore pre-state destination/cleanup only if PoC enabled it (approval)"
	@echo "  make tracing-status  Show recorded pre-state and local toggle state (read-only)"
	@echo "  make demo            Start local demo (CLI + React UI)"
	@echo "  make web-deploy      Deploy optional hosted UI stack (ENABLE_HOSTED_UI=true; approval)"

test:
	$(PYTEST)

hygiene:
	$(PY) scripts/check_public_hygiene.py

synth:
	cd infra && npm run synth -- --quiet

phase0-checks:
	$(PY) scripts/phase0_checks.py --region $(REGION)

# --- Lifecycle (mutating AWS; explicit approval required) -------------------
up:
	$(PY) scripts/up.py --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

down:
	$(PY) scripts/teardown.py --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

# --- Snapshot & Context -----------------------------------------------------
snapshot:
	$(PY) scripts/plan_snapshot.py
	@echo "Review artifacts/plan/snapshot_plan.json, then run fetch/publish scripts (see docs/runbooks)."

context:
	$(PY) scripts/context_provision.py --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

# --- Evaluation & reporting -------------------------------------------------
eval:
	$(PY) scripts/run_eval.py --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

report:
	$(PY) scripts/report.py

# --- CloudWatch Transaction Search -----------------------------------------
tracing-on:
	$(PY) scripts/toggle_tracing.py on --apply --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

tracing-off:
	$(PY) scripts/toggle_tracing.py off --apply --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

tracing-status:
	$(PY) scripts/toggle_tracing.py status

# --- Consumer ---------------------------------------------------------------
demo:
	PYTHONPATH=apps/cli/src $(PY) -m corp_intel demo --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

web-deploy:
	$(PY) scripts/deploy_web.py --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

clean:
	rm -rf infra/cdk.out infra/dist artifacts/tmp __pycache__ .pytest_cache
