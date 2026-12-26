# Operator runbooks

- [`data-foundation.md`](data-foundation.md) - snapshot pipeline, data stack deploy,
  publish, KB sync and the full `make up` / `make down` lifecycle.
- [`context-semantic-layer.md`](context-semantic-layer.md) - ontology, Context
  provisioning stages, grounding review, customization and direct retrieval smoke.
- [`agentcore-evaluation.md`](agentcore-evaluation.md) - AgentCore gateways,
  harnesses, evaluation, scoring and reports.
- [`identity-policy.md`](identity-policy.md) - ACL-aware KB/Context settings,
  identity-enhanced ACL matrix, Gateway policy provisioning/enforcement and the
  optional Lake Formation spike.
- [`consumer-ops.md`](consumer-ops.md) - CLI, local React UI, optional hosted UI,
  refresh/rebuild, troubleshooting and public-repo hygiene.
  Demo walkthrough: [`../demo.md`](../demo.md).

## Permission gate

Before any paid or mutating AWS action, get explicit approval for that action in the current
request. Scripts that mutate AWS default to a dry run and require `--apply`; the Makefile
passes `--apply` only in the explicit mutating/spending targets (`up`, `down`, `publish`,
`sync-kb`, `context`, `context-import`, `context-smoke`, `identity`, `acl-matrix`, `lf`,
`lf-probe`, `policy`, `policy-verify`, `agentcore-*` except
`agentcore-status`/`agentcore-refresh`, `eval`, `web-deploy`, `tracing-on` and `tracing-off`).
`corp-intel ask`, `compare` and `corp-intel eval ... --apply` are also paid harness/evaluation
calls; `corp-intel ui`/`demo` cost nothing until a question is submitted. `make preflight`,
`make context-inspect` and `make agentcore-refresh` are read-only AWS calls. See `AGENTS.md`
for approval and hygiene rules.

Before a paid run: check AWS Budgets/Cost Explorer actuals (billing lag) and projected cost
plus Context trial usage. AgentCore Evaluations/judge cost is not included in per-run
`est_cost_usd`; track it from Cost Explorer. After a working block: export artifacts to
untracked `artifacts/`, run `make down` (approved), verify no tagged billable resources
remain, and restore the Transaction Search pre-state if this project enabled it.

## Transaction Search

- Pre-state is recorded read-only in `artifacts/preflight/tracing-pre-state.json`; the
  setting is account- and region-wide.
- Use `make tracing-on` / `make tracing-off`. Never change the account setting if it was
  already enabled before the project ran; restore only changes this project made.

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

- SEC requests need a real contact email from `ACIA_SEC_CONTACT_EMAIL` or gitignored
  `config/local/aciaconfig.yaml`; requests are limited to <=8 per second.
- AWS credentials come from the environment (`AWS_PROFILE` or standard AWS env/SSO) or
  gitignored local config; real profile names and tokens are never committed.
- Synthetic restricted docs are clearly labelled `SYNTHETIC` and exist only to exercise
  ACL-aware retrieval.
