# Operator runbooks

For the shortest end-to-end path (local setup, Glue Data Catalog discovery prerequisite and
`make up` with or without the hosted UI), start with the root
[`README.md`](../../README.md#quick-deploy). The runbooks below cover each stage in detail.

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

## Before deploying

- Local config lives in gitignored `config/local/aciaconfig.yaml` (`sec_contact_email`,
  `aws_profile`, `region`) and `config/local/acl-users.yaml` (copy from
  `config/acl-users.example.yaml`); see
  [`data-foundation.md`](data-foundation.md#1-local-configuration-never-committed).
- SEC requests need a real contact email from `ACIA_SEC_CONTACT_EMAIL` or
  `config/local/aciaconfig.yaml`; requests are limited to <=8 per second.
- AWS credentials come from the environment (`AWS_PROFILE` or standard AWS env/SSO) or
  gitignored local config; real profile names and tokens are never committed.
- Run `make preflight` (read-only) before changing account settings; it records the
  Transaction Search and Glue Data Catalog discovery pre-states under untracked `artifacts/`.
  Glue Data Catalog auto-discovery must be `OPTED_IN` before `make up`; enable it only with
  approval, and `make down` restores the recorded mode.
- Synthetic restricted docs are clearly labelled `SYNTHETIC` and exist only to exercise
  ACL-aware retrieval.
