# Phase 1 data foundation runbook

Phase 1 builds the frozen public snapshot and loads it into S3, S3 Tables, DynamoDB and a
Bedrock Managed Knowledge Base. Run commands from `acia/`. Mutating AWS commands require
explicit approval for that action (see `AGENTS.md`).

## 1. Local configuration (never committed)

`config/local/aciaconfig.yaml`:

```yaml
sec_contact_email: "<approved contact email for SEC User-Agent>"
aws_profile: "<operator SSO profile for the target account>"
region: "us-east-1"
```

`config/local/acl-users.yaml` maps logical roles to the emails used only to generate the
untracked `global-acl.json`:

```yaml
roles:
  analyst: "<analyst primary email or placeholder analyst@example.com>"
  lead: "<lead primary email or placeholder ir-lead@example.com>"
```

Phase 1 can use `example.com` placeholders; replace them with real primary emails before
Phase 4 and re-run `make publish` / `make sync-kb`.

## 2. Local snapshot (public network; no AWS writes)

```sh
uv sync
make test
uv run python scripts/fetch_sec.py --metadata-only   # cache SEC metadata for planning
make snapshot-plan     # write data/plan/snapshot_plan.json; review before fetching
make snapshot          # fetch SEC + press/news, build curated data/KB docs, validate, build golden set
```

`make snapshot` produces the frozen snapshot (`2026-12-19`), the sanitized committed manifest
`data/manifests/snapshot_2026-12-19.json`, `evals/golden_set.yaml` and `evals/gt/*.sql`.
Table semantics and known caveats live in `context/data_dictionary.md`.

## 3. Deploy and operate (explicit approval required)

```sh
# dry runs (no AWS writes)
uv run python scripts/publish_snapshot.py
uv run python scripts/sync_kb.py
uv run python scripts/up.py
uv run python scripts/teardown.py

# approved mutations
make up          # full rebuild: PocDataStack + publish + KB sync + Context + AgentCore (+ optional hosted UI)
make publish     # publish raw/curated/KB data, Iceberg tables and DynamoDB events
make sync-kb     # ingest both KB data sources and run Retrieve smoke checks
make down        # tear down optional hosted UI + AgentCore + Context + data stack, verify clean, apply post-states
```

`make up` (`scripts/up.py --apply`) exports stack outputs to untracked
`artifacts/stack-outputs.json`, then runs publish, KB sync, Context provisioning, the
AgentCore deploy with Gateway policy provisioning, and (only when `ENABLE_HOSTED_UI=true`) the
optional hosted UI. On a fresh stack it deploys the base resources, uploads the generated
`restricted/global-acl.json`, then updates the stack to create the Managed KB data sources (the
restricted data source validates that the ACL object exists at creation time). Pass
`--skip-agentcore` for a data/Context-only rebuild, or `--skip-context` to stop before Context;
`--with-agentcore` is kept as a legacy no-op because AgentCore now deploys by default.

`make down` (`scripts/teardown.py --apply`) deletes the optional hosted UI stack (if present),
Phase 4 Gateway policies and the AgentCore stack, PoC-owned Context resources, empties the
buckets, drops the Iceberg tables, destroys `corp-intel-poc-data`, removes the Glue federated
catalog only if the PoC created it, restores the Glue catalog discovery and Transaction Search
pre-states, and verifies no PoC stacks, AgentCore, hosted UI, data or Context resources remain.
Local snapshot, curated data, KB docs, state and artifacts stay untracked so `make up` can
rebuild.

Phase reports and sanitized data-quality reports are written under untracked
`artifacts/phase1/` (for example `data_quality_report.md`, `publish_report.json`,
`kb_sync.json`, `up_report.json`, `teardown_report.json`).
