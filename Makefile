# Amazon Corporate Intelligence Assistant — operator entrypoints.
# All paths are relative to acia/. GNU make is expected (use WSL/Git Bash on Windows).
#
# Permission gate: `up`, `down`, `publish`, `sync-kb`, `context`, `eval`,
# `tracing-on` and `tracing-off` mutate/spend on AWS. Run them only with explicit
# approval for that action. `make snapshot` is local/network only (no AWS writes).

SHELL := /bin/sh
UV ?= uv
PY := $(UV) run python
PYTEST := $(UV) run pytest
REGION ?= us-east-1
PROFILE ?=
ACIA_PHASE ?= 2
STAGE ?= all
export ACIA_PHASE

# Optional flags (all OFF by default per plan)
ENABLE_AURORA ?= false
ENABLE_HOSTED_UI ?= false
export ENABLE_AURORA ENABLE_HOSTED_UI

.PHONY: help test hygiene synth phase0-checks up down snapshot snapshot-plan snapshot-fetch \
        snapshot-build publish sync-kb context context-import context-inspect context-smoke context-status eval report tracing-on tracing-off tracing-status \
        demo web-deploy clean

help:
	@echo "ACIA PoC targets:"
	@echo "  make test            Run local unit tests (no live AWS calls)"
	@echo "  make hygiene         Scan git-tracked files for secrets/IDs (must pass before commits)"
	@echo "  make synth           Synthesize the CDK app (no AWS calls)"
	@echo "  make phase0-checks   Read-only AWS/environment checks -> artifacts/phase0/"
	@echo "  make snapshot        Local snapshot pipeline: plan -> fetch SEC/press -> build -> validate -> golden set"
	@echo "  make snapshot-plan   Build/print the deterministic snapshot plan for review (no downloads)"
	@echo "  make snapshot-fetch  Fetch SEC + press/news pages for the reviewed plan (network, no AWS writes)"
	@echo "  make snapshot-build  Build structured data/KB docs, validate, build draft golden set (local)"
	@echo "  make publish         Publish snapshot to S3/S3 Tables/DynamoDB/KB bucket (requires approval)"
	@echo "  make sync-kb         Trigger KB ingestion + smoke retrieval (requires approval)"
	@echo "  make up              Deploy stack + publish + sync KB + provision Context (requires approval)"
	@echo "  make down            Export-safe teardown incl. Context resources + tracing post-state (requires approval)"
	@echo "  make context         Provision/update AWS Context stages (STAGE=all|ontology|connections|agent-context|grounding|customization|instructions; approval)"
	@echo "  make context-import  StartTask importOntology only (triggers grounding; approval)"
	@echo "  make context-inspect List pending grounding proposals and write artifacts/phase2/grounding_proposals.json (read-only; approval)"
	@echo "  make context-smoke   Run direct Context smoke on the 12 core CQs (paid retrieval; approval)"
	@echo "  make context-status  Show local context-state.json summary (no AWS calls)"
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

# --- Snapshot (local/network only; no AWS writes) ---------------------------
snapshot-plan:
	$(PY) scripts/plan_snapshot.py

snapshot-fetch:
	$(PY) scripts/fetch_sec.py
	$(PY) scripts/fetch_press.py

snapshot-build:
	$(PY) scripts/build_structured.py
	$(PY) scripts/build_kb_docs.py
	$(PY) scripts/validate_data.py
	$(PY) scripts/build_ground_truth.py

snapshot:
	$(PY) scripts/fetch_sec.py --metadata-only
	$(PY) scripts/plan_snapshot.py
	$(PY) scripts/fetch_sec.py
	$(PY) scripts/fetch_press.py
	$(PY) scripts/build_structured.py
	$(PY) scripts/build_kb_docs.py
	$(PY) scripts/validate_data.py
	$(PY) scripts/build_ground_truth.py

# --- Lifecycle (mutating AWS; explicit approval required) -------------------
publish:
	$(PY) scripts/publish_snapshot.py --apply --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

sync-kb:
	$(PY) scripts/sync_kb.py --apply --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

up:
	$(PY) scripts/up.py --apply --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

down:
	$(PY) scripts/teardown.py --apply --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

# --- Context & Evaluation (later phases) ------------------------------------
context:
	$(PY) scripts/context_provision.py --apply --stage $(STAGE) --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

context-import:
	$(PY) scripts/context_provision.py --apply --stage grounding --import-only --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

context-inspect:
	$(PY) scripts/context_provision.py --apply --stage grounding --inspect-only --grounding-timeout 240 --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

context-smoke:
	$(PY) scripts/context_smoke.py --apply --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

context-status:
	$(PY) scripts/context_provision.py --stage status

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
