# Operator runbooks

Full deploy, refresh, evaluation, teardown and rebuild runbooks are added as their phases
land. This file records the conventions that apply from Phase 0 onward.

- **Phase 1 data foundation:** see [`phase1-data-foundation.md`](phase1-data-foundation.md)
  for the snapshot pipeline, publish/KB sync, `make up` / `make down`, gate artifacts and
  known data notes.
- **Phase 2 semantic layer:** see [`phase2-context-semantic-layer.md`](phase2-context-semantic-layer.md)
  for the ontology, Context provisioning stages, grounding allowlist review, customization
  uploads, direct smoke validation and Context cleanup.

## Permission gate

Before any paid or mutating AWS action, get explicit approval for that action in the current
request. See `AGENTS.md` for the full permission-gate rules, budget and hygiene guardrails.
Scripts that mutate AWS default to a dry run and require `--apply`; the Makefile passes
`--apply` only in the explicit `up`, `down`, `publish`, `sync-kb` and tracing targets.

Before a paid run: check AWS Budgets and Context trial usage. After a working block: export
artifacts to untracked `artifacts/`, run `make down` (approved), verify no tagged billable
resources remain, and restore the Transaction Search pre-state if the PoC enabled it.

## Transaction Search

- Pre-state is recorded read-only in `artifacts/phase0/tracing-pre-state.json`; the setting is
  account- and region-wide.
- `make tracing-on` / `make tracing-off` wrap `scripts/toggle_tracing.py ... --apply`; without
  `--apply` the script is a dry run.
- If pre-state was already `CloudWatchLogs`, the account setting is never changed; the script
  only reports what it would do.
- If the PoC enabled it, `make tracing-off` restores `XRay`, waits and verifies, deletes
  `TransactionSearchXRayAccess` only if our state says we created it, and deletes `aws/spans`
  / `/aws/application-signals/data` log groups only with `--delete-owned-log-groups` and only
  those absent before enabling.

## Public-repo hygiene

- Run `make hygiene` before every commit. It scans git-tracked files for non-example 12-digit
  account IDs (bare or in ARNs), non-example emails, access keys, PEM private-key headers,
  JWT/bearer tokens, AWS SSO URLs, secret assignments and forbidden tracked paths.
- Allowed examples: `111122223333`, `123456789012`, `012345678901`, `210987654321`,
  `example.com`/`example.org`/`example.net`, `AKIAIOSFODNN7EXAMPLE`.
- Real values come only from environment variables or gitignored `config/local/`.
- The Phase 1 sanitized snapshot manifest is committed at
  `data/manifests/snapshot_2026-12-19.json`; raw files, curated Parquet, KB docs, generated
  `global-acl.json`, stack outputs and reports stay untracked under `data/` and `artifacts/`.

## Local MCP configuration

- `opencode.jsonc` registers the AWS Agent Toolkit MCP server and the GitHub MCP server. Local
  profile names and tokens stay in gitignored files under `config/local/`.
- The AWS MCP profile should assume a dedicated least-privilege role, never an administrator
  role. Mutating or paid AWS work uses the operator profile through the environment and
  remains behind the permission gate.

## Snapshot and KB documents

- SEC requests use a real contact email in `User-Agent` from `ACIA_SEC_CONTACT_EMAIL` or
  gitignored `config/local/aciaconfig.yaml` and stay at or below 10 requests per second
  (config uses 8).
- Raw buckets hold originals; curated KB docs, sidecars and the generated `global-acl.json`
  stay under gitignored `data/kb/` and are never committed or logged with real emails.
- Synthetic restricted docs are clearly labelled `SYNTHETIC` and exist only to exercise
  ACL-aware retrieval in Phase 4.
