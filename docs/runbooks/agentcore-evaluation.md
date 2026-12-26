# AgentCore gateways, harnesses and evaluation runbook

Deploys two AgentCore gateways, three config-only harnesses (`model_only`, `kb_only`,
`context_on`) and runs the Context On/Off evaluation. `agentcore deploy`, gateway smoke
calls, harness invocations and AgentCore evaluations are paid/mutating AWS actions and need
explicit approval; dry runs, local tests and CDK synth never call AWS.

## 1. Local checks

```sh
uv run pytest
uv run python scripts/agentcore_deploy.py      # dry run
uv run python scripts/agentcore_discover.py    # dry run
uv run python scripts/run_eval.py --dry-run --arms all --cqs core --run-id local-dry
cd assistant/agentcore/cdk && npm ci && npm run build && npm run cdk -- synth --quiet --output cdk.out
```

`agentcore` CLI >=1.8.0 must be installed on `PATH` for the active Node version (npm global
packages are per-Node version under nvm). The project pins newer CDK/TypeScript versions
than the published CLI vends, so `agentcore_deploy.py` temporarily sets
`disableDependencyManagement=true` and `transactionSearch=false` only around the deploy
call and restores your global CLI config afterward (running `npm ci` in `agentcore/cdk`
first if `node_modules` is missing).

The committed AgentCore project is `assistant/agentcore/` with harness configs in
`assistant/app/<harness>/harness.yaml` and prompts in `assistant/prompts/`. Tracked config
uses placeholders only (`ACIAKBID00` for the Managed KB id, example-account gateway ARNs,
and prompt placeholders `<SNAPSHOT_ID>`, `<AS_OF_DATE>`, `<AGENT_CONTEXT_ID>`). At synth time
`assistant/agentcore/cdk/bin/cdk.ts` and `lib/cdk-stack.ts` resolve the real values from
untracked `artifacts/stack-outputs.json` and `artifacts/context-state.json` (or `ACIA_*` env
vars), wire harness gateway ARNs to the in-stack gateways, and scope the Context gateway
role to the current Agent Context ARN.

Harness names are `model_only`, `kb_only`, `context_on` (AgentCore harness names allow only
letters/digits/underscores; `CorpIntelAssistant` is the project name). Gateway names are
`corp-intel-kb-gw` and `corp-intel-context-gw`.

## 2. Prerequisites (approval required)

- Data stack, Managed KB and Context Agent Context deployed and synced (`make up` deploys
  AgentCore and policies by default; pass `--skip-agentcore` to `scripts/up.py` or run
  `make agentcore-deploy` separately to control that step).
- A recent `agentcore` CLI (>= 1.8.0) is installed locally. `scripts/agentcore_deploy.py
  --apply` writes the gitignored local `assistant/agentcore/aws-targets.json` for the
  current account/region and sets local CLI `transactionSearch=false` so tracing stays under
  `scripts/toggle_tracing.py` control.
- If Transaction Search was disabled in the recorded pre-state, enable it only while
  collecting smoke/eval traces with `make tracing-on` and restore with `make tracing-off`
  afterwards. If it was already enabled, leave the account setting untouched.

## 3. Deploy and discover (approval required)

```sh
make agentcore-deploy                  # agentcore deploy (stack AgentCore-CorpIntelAssistant-default)
make agentcore-refresh                 # read-only refresh -> artifacts/agentcore-state.json
make agentcore-discover                # SigV4 MCP tools/list + one retrieval smoke per gateway
make tracing-on                        # before harness smoke / evals, if pre-state was off
make eval ARMS=all CQS=A1,C1,D1 RUN_ID=smoke EVAL_LABEL=smoke
```

`scripts/agentcore_discover.py` records exact gateway tool names in
`artifacts/agentcore/gateway_tools.json` and updates `artifacts/agentcore-state.json`; it
checks the names against `config/arms.yaml` (`kb___Retrieve`, `kb___AgenticRetrieveStream`,
`context___context___AgenticRetrieve`, `context___context___SearchAgentContext`,
`context___context___ExecuteSql`). If names differ, update `config/arms.yaml` and the
harness `allowedTools` before harness smoke/eval.

Harness allowlists are explicit (`model_only` uses `@none` so the default built-in tool set
is not enabled; no `*`, `@builtin`, shell/file/browser/code-interpreter/subagent selectors).
Context tools are reachable only through `corp-intel-context-gw`; the gateway role has only
the five Context retrieval actions on the Agent Context ARN. The KB connector target exposes
`Retrieve` and `AgenticRetrieveStream` with the Managed KB id injected at synth time. The
Context prompt injects the current `agentContextId` at synth time.

## 4. Pilot and full evaluation (approval required separately)

```sh
# pilot: core 12 CQs x 3 arms = 36 runs
make eval ARMS=all CQS=core RUN_ID=pilot EVAL_LABEL=pilot
make score RUN_ID=pilot
make report RUN_ID=pilot
make charts RUN_ID=pilot

# AgentCore Evaluations (batch, built-ins + golden-set ground truth; approval required)
make agentcore-eval RUN_ID=pilot ARMS=all
uv run python scripts/score_runs.py --run-id pilot
uv run python scripts/report.py --run-id pilot
uv run python scripts/chart_eval.py --run-id pilot

# full: 38 CQs x 3 arms = 114 runs
make eval ARMS=all CQS=all RUN_ID=full EVAL_LABEL=full
```

Raw runs/transcripts stay untracked under `artifacts/eval/<run_id>/`. Sanitized summaries and
`report.md` go to `evals/reports/<run_id>/` (no answers, prompts, session IDs, ARNs, account
IDs or emails). `scripts/run_eval.py` supports `--arms`, `--cqs`, `--model`, `--repeat`,
`--concurrency`, `--max-attempts`, `--backoff-seconds` and records every retry attempt.
AgentCore batch evaluations read harness runtime CloudWatch logs, use one job per arm with
`evaluationMetadata.sessionMetadata` ground truth (`turns[].expectedResponse` +
`assertions`), and write per-session scores to
`artifacts/eval/<run_id>/scores/agentcore_scores.json`. Results log groups are
`/acia/eval-<run_id>` (created/tagged by the eval script; deleted by teardown).

`scripts/score_runs.py` computes deterministic numeric/citation/source/abstention/leakage/
tool/cost metrics and merges AgentCore judge scores already produced (`Builtin.Correctness`,
`Builtin.GoalSuccessRate`, `Builtin.Faithfulness`, `Builtin.Helpfulness`; optional
`ToolSelectionAccuracy`/`ToolParameterAccuracy` are requested at job creation via
`scripts/run_agentcore_eval.py --include-tool-evaluators`, not by `score_runs.py`).
Forbidden-claim and leakage rules live in `evals/forbidden_claim_rules.yaml`.
`scripts/report.py` evaluates the pre-registered decision thresholds against the run
summary.

`make charts RUN_ID=<run_id>` (or `uv run python scripts/chart_eval.py --run-id <run_id>`)
renders charts from the sanitized `evals/reports/<run_id>/summary.json` into
`evals/reports/<run_id>/charts/` as SVG and PNG (`--formats svg` or `--formats png` to
limit output). It is local-only and safe to embed in README/docs: `headline_metrics`
(overall quality by arm), `category_correctness` (category x arm correctness heatmap),
`cost_accuracy` (estimated cost/CQ vs correctness), and `latency_and_tool_calls`
(p50/p95 latency and average tool calls). Omit `--run-id` to use the latest scored run.

## 5. Teardown

`make down` (approval required) deletes the Gateway policies, AgentCore CloudFormation stack
and PoC-owned harness runtime / evaluation log groups before Context/data teardown, restores
Transaction Search and Glue discovery pre-states, and writes `artifacts/teardown_report.json`.
Local artifacts, raw runs, scores and reports remain for review. Full lifecycle details:
[consumer-ops.md](consumer-ops.md).
