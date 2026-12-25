# Amazon Corporate Intelligence Assistant — operator entrypoints.
# All paths are relative to acia/. GNU make is expected (use WSL/Git Bash on Windows).
#
# Permission gate: `up`, `down`, `publish`, `sync-kb`, `context`, `identity`,
# `agentcore-*`, `eval`, `agentcore-eval`, `acl-matrix`, `lf`, `lf-probe`, `policy`, `policy-verify`,
# `tracing-on` and `tracing-off` mutate/spend on AWS.
# Run them only with explicit approval for that action. `make snapshot` is
# local/network only (no AWS writes).

SHELL := /bin/sh
UV ?= uv
PY := $(UV) run python
PYTEST := $(UV) run pytest
REGION ?= us-east-1
PROFILE ?=
ACIA_PHASE ?= 5
STAGE ?= all
ARMS ?= all
CQS ?= core
REPEAT ?= 1
RUN_ID ?=
MODEL ?=
EVAL_LABEL ?=
ANALYST_PROFILE ?=
LEAD_PROFILE ?=
GATEWAY_MODE ?=
EXPECT_MODE ?=
export ACIA_PHASE

# Optional flags (all OFF by default per plan)
ENABLE_AURORA ?= false
ENABLE_HOSTED_UI ?= false
export ENABLE_AURORA ENABLE_HOSTED_UI

.PHONY: help test test-python test-web web-build hygiene synth phase0-checks up down snapshot snapshot-plan snapshot-fetch \
        snapshot-build publish sync-kb context context-import context-inspect context-smoke context-status \
        identity acl-matrix lf lf-probe policy policy-verify \
        agentcore-deploy agentcore-status agentcore-refresh agentcore-discover agentcore-eval \
        eval score report tracing-on tracing-off tracing-status demo web-deploy clean

help:
	@echo "ACIA PoC targets:"
	@echo "  make test            Run local unit tests + React UI tests (no live AWS calls)"
	@echo "  make test-python     Run Python unit tests only"
	@echo "  make test-web        Run React UI tests only (needs apps/web/node_modules)"
	@echo "  make web-build       Build the React UI into apps/web/dist"
	@echo "  make hygiene         Scan git-tracked files for secrets/IDs (must pass before commits)"
	@echo "  make synth           Synthesize the CDK app (no AWS calls)"
	@echo "  make phase0-checks   Read-only AWS/environment checks -> artifacts/phase0/"
	@echo "  make snapshot        Local snapshot pipeline: plan -> fetch SEC/press -> build -> validate -> golden set"
	@echo "  make snapshot-plan   Build/print the deterministic snapshot plan for review (no downloads)"
	@echo "  make snapshot-fetch  Fetch SEC + press/news pages for the reviewed plan (network, no AWS writes)"
	@echo "  make snapshot-build  Build structured data/KB docs, validate, build draft golden set (local)"
	@echo "  make publish         Publish snapshot to S3/S3 Tables/DynamoDB/KB bucket (requires approval)"
	@echo "  make sync-kb         Trigger KB ingestion + smoke retrieval (requires approval)"
	@echo "  make up              Full rebuild: data stack + KB + Context + AgentCore (+ hosted UI if ENABLE_HOSTED_UI=true) (approval)"
	@echo "  make down            Full teardown incl. hosted UI + AgentCore + Context + data + tracing post-state (approval)"
	@echo "  make context         Provision/update AWS Context stages (STAGE=all|ontology|connections|agent-context|grounding|customization|instructions; approval)"
	@echo "  make context-import  StartTask importOntology only (triggers grounding; approval)"
	@echo "  make context-inspect List pending grounding proposals and write artifacts/phase2/grounding_proposals.json (read-only; approval)"
	@echo "  make context-smoke   Run direct Context smoke on the 12 core CQs (paid retrieval; approval)"
	@echo "  make context-status  Show local context-state.json summary (no AWS calls)"
	@echo "  make identity      Apply/verify KB identity-aware retrieval settings (Phase 4; requires approval)"
	@echo "  make acl-matrix    Run G1-G3 KB+Context ACL matrix with local role profiles (paid; approval)"
	@echo "  make lf            Provision optional Lake Formation for S3 Tables (setup + grants; approval)"
	@echo "  make lf-probe      Run direct Context ExecuteSql LF ACL probe for analyst/lead/baseline (paid; approval)"
	@echo "  make policy        Provision Gateway policy engine policies (GATEWAY_MODE=LOG_ONLY|ENFORCE optional; approval)"
	@echo "  make policy-verify Verify Gateway policy enforcement with direct MCP calls (EXPECT_MODE optional; approval)"
	@echo "  make agentcore-deploy   Deploy AgentCore gateways/harnesses + policies (requires approval)"
	@echo "  make agentcore-status   Show local AgentCore inputs/state summary (no AWS calls)"
	@echo "  make agentcore-refresh  Refresh artifacts/agentcore-state.json (read-only AWS)"
	@echo "  make agentcore-discover Discover gateway tools + smoke gateway retrieval (approval)"
	@echo "  make eval            Run the harness evaluation (requires approval; pilot first)"
	@echo "  make agentcore-eval  Run AgentCore Evaluations on a scored run (RUN_ID=...; approval)"
	@echo "  make score           Deterministic scoring for a run (RUN_ID=...; local)"
	@echo "  make report          Generate sanitized evaluation report (RUN_ID=...; local)"
	@echo "  make tracing-on      Enable CloudWatch Transaction Search if pre-state was off (approval)"
	@echo "  make tracing-off     Restore pre-state destination/cleanup only if PoC enabled it (approval)"
	@echo "  make tracing-status  Show recorded pre-state and local toggle state (read-only)"
	@echo "  make demo            Start local demo (React UI + curated questions; CorpIntel CLI available)"
	@echo "  make web-deploy      Deploy optional hosted UI stack (public-corpus demo; approval)"

test: test-python test-web

test-python:
	$(PYTEST)

test-web:
	cd apps/web && npm test

web-build:
	cd apps/web && npm run build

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

# --- Context & Evaluation (explicit approval required) ----------------------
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

# --- Phase 4 identity, ACL matrix and Gateway policy (approval required) ----
identity:
	$(PY) scripts/identity_provision.py --apply --stage all --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

acl-matrix:
	$(PY) scripts/acl_matrix.py --apply --region $(REGION) \
		$(if $(ANALYST_PROFILE),--analyst-profile $(ANALYST_PROFILE),) \
		$(if $(LEAD_PROFILE),--lead-profile $(LEAD_PROFILE),) \
		$(if $(SKIP_CONTEXT),--skip-context,)

lf:
	$(PY) scripts/lf_provision.py --apply --stage all --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),) \
		$(if $(IDC_PROFILE),--idc-profile $(IDC_PROFILE),)

lf-probe:
	$(PY) scripts/lf_acl_matrix.py --apply --region $(REGION) \
		$(if $(ANALYST_PROFILE),--analyst-profile $(ANALYST_PROFILE),) \
		$(if $(LEAD_PROFILE),--lead-profile $(LEAD_PROFILE),) \
		$(if $(BASELINE_PROFILE),--baseline-profile $(BASELINE_PROFILE),) \
		$(if $(SKIP_BASELINE),--skip-baseline,)

policy:
	$(PY) scripts/policy_provision.py --apply --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),) \
		$(if $(GATEWAY_MODE),--gateway-mode $(GATEWAY_MODE),)

policy-verify:
	$(PY) scripts/policy_verify.py --apply --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),) \
		$(if $(EXPECT_MODE),--expect-mode $(EXPECT_MODE),) --include-metrics

agentcore-deploy:
	$(PY) scripts/agentcore_deploy.py --apply --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

agentcore-status:
	$(PY) scripts/agentcore_state.py

agentcore-refresh:
	$(PY) scripts/agentcore_state.py --refresh --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

agentcore-discover:
	$(PY) scripts/agentcore_discover.py --apply --call-smoke --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

eval:
	$(PY) scripts/run_eval.py --apply --region $(REGION) --arms $(ARMS) --cqs $(CQS) --repeat $(REPEAT) \
		$(if $(RUN_ID),--run-id $(RUN_ID),) $(if $(MODEL),--model $(MODEL),) $(if $(EVAL_LABEL),--label $(EVAL_LABEL),) \
		$(if $(PROFILE),--profile $(PROFILE),)

agentcore-eval:
	@test -n "$(RUN_ID)" || (echo "RUN_ID is required, e.g. make agentcore-eval RUN_ID=<run_id>" && exit 2)
	$(PY) scripts/run_agentcore_eval.py --run-id $(RUN_ID) --apply --region $(REGION) --arms $(ARMS) $(if $(PROFILE),--profile $(PROFILE),)

score:
	@test -n "$(RUN_ID)" || (echo "RUN_ID is required, e.g. make score RUN_ID=<run_id>" && exit 2)
	$(PY) scripts/score_runs.py --run-id $(RUN_ID)

report:
	$(PY) scripts/report.py $(if $(RUN_ID),--run-id $(RUN_ID),)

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
	$(PY) scripts/deploy_web.py --apply --region $(REGION) $(if $(PROFILE),--profile $(PROFILE),)

clean:
	rm -rf infra/cdk.out infra/dist artifacts/tmp __pycache__ .pytest_cache
