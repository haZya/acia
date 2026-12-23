# Operator runbooks

- [`phase1-data-foundation.md`](phase1-data-foundation.md) - snapshot pipeline, publish,
  `make up` / `make down`, KB sync and cleanup.
- [`phase2-context-semantic-layer.md`](phase2-context-semantic-layer.md) - ontology, Context
  provisioning stages, grounding review, customization, direct smoke and cleanup.
- [`phase3-agentcore-evaluation.md`](phase3-agentcore-evaluation.md) - AgentCore gateways,
  harnesses, pilot/full evaluation, scoring, reports and teardown.
- [`phase4-identity-policy.md`](phase4-identity-policy.md) - ACL-aware KB/Context settings,
  identity-enhanced ACL matrix, Gateway policy provisioning/enforcement and cleanup.

## Permission gate

Before any paid or mutating AWS action, get explicit approval for that action in the current
request. Scripts that mutate AWS default to a dry run and require `--apply`; the Makefile
passes `--apply` only in the explicit `up`, `down`, `publish`, `sync-kb`, `context`,
`context-smoke`, `eval` and `tracing-*` targets. See `AGENTS.md` for the full rules, budget
and hygiene guardrails.

Before a paid run: check AWS Budgets/Cost Explorer actuals (billing lag) and projected cost
plus Context trial usage; the **$45 soft target** leaves room for manual demo under the $50
hard cap. The Phase 3 full evaluation is frozen: do not rerun full/pilot evals or AgentCore
batch judge in Phases 4-6 without separate approval and an upfront cost estimate; judge cost
is not in per-run `est_cost_usd`, so track it from Cost Explorer. After a working block:
export artifacts to untracked `artifacts/`, run `make down` (approved), verify no tagged
billable resources remain, and restore the Transaction Search pre-state if the PoC enabled it.

## Transaction Search

- Pre-state is recorded read-only in `artifacts/phase0/tracing-pre-state.json`; the setting
  is account- and region-wide.
- Use `make tracing-on` / `make tracing-off`. Never change the account setting if it was
  already enabled before the PoC; restore only changes the PoC made.

## Public-repo hygiene

- Run `make hygiene` before every commit. It scans git-tracked files for real account IDs,
  non-example emails, credentials and forbidden paths.
- Real values come only from environment variables or gitignored `config/local/`; committed
  files use placeholders such as `<ACCOUNT_ID>`, `example.com` and
  `AKIAIOSFODNN7EXAMPLE`.
- The sanitized snapshot manifest `data/manifests/snapshot_2026-12-19.json` is committed;
  raw/curated/KB data, generated ACL files, stack outputs and reports stay untracked under
  `data/` and `artifacts/`.

## Local configuration

- `opencode.jsonc` registers the AWS Agent Toolkit MCP server and the GitHub MCP server.
  Local profile names and tokens stay in gitignored files under `config/local/`.
- The AWS MCP server should use a dedicated least-privilege read-only profile/role; mutating
  AWS work uses the operator profile supplied through the environment.
- SEC requests use a real contact email from `ACIA_SEC_CONTACT_EMAIL` or gitignored
  `config/local/aciaconfig.yaml` at <=8 requests per second. Synthetic restricted docs are
  clearly labelled `SYNTHETIC` and exist only to exercise Phase 4 ACL-aware retrieval.
