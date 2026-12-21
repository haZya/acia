# Phase 1 data foundation runbook

Phase 1 builds the frozen public snapshot and loads it into S3, S3 Tables,
DynamoDB and a Bedrock Managed Knowledge Base. All commands run from `acia/`.
Mutating AWS commands require explicit approval for that action (see `AGENTS.md`).

## 1. Local-only prerequisites (never committed)

`config/local/aciaconfig.yaml` (gitignored):

```yaml
sec_contact_email: "<approved contact email for SEC User-Agent>"
aws_profile: "<operator SSO profile for the target account>"
region: "us-east-1"
```

`config/local/acl-users.yaml` (gitignored) maps logical roles to the emails used
only to generate the untracked `global-acl.json`:

```yaml
roles:
  analyst: "<analyst primary email or placeholder analyst@example.com>"
  lead: "<lead primary email or placeholder ir-lead@example.com>"
```

Phase 1 can use `example.com` placeholders; replace with real primary emails before
Phase 4 and re-run `make publish` / `make sync-kb`.

## 2. Snapshot pipeline (local + public network; no AWS writes)

```sh
uv sync
make test
make snapshot
```

`make snapshot` runs:

1. `fetch_sec.py --metadata-only` - submissions, companyfacts and 8-K filing indexes.
2. `plan_snapshot.py` - prints the exact selection and writes `data/plan/snapshot_plan.json`.
   Review it before the next fetch.
3. `fetch_sec.py` - downloads the 25 selected SEC documents (3 10-K, 4 10-Q, 8 earnings
   8-K Ex. 99.1, 1 DEF 14A, 9 curated non-earnings 8-K) with <=8 req/s, retries and SHA-256
   manifest entries.
4. `fetch_press.py` - Playwright snapshot of 61 Press Center items and 20 About Amazon News
   posts (10s crawl delay for About Amazon News); raw HTML + cleaned Markdown; failures logged
   to `artifacts/phase1/press_fetch_failures.json`.
5. `build_structured.py` - writes `data/curated/` Parquet/JSON + concept discovery report;
   also writes the sanitized committed manifest copy `data/manifests/snapshot_2026-12-19.json`.
6. `build_kb_docs.py` - writes `data/kb/public/...`, `data/kb/restricted/...`, metadata
   sidecars, generated `global-acl.json` and `data/kb/kb_docs_manifest.json` (all gitignored).
7. `validate_data.py` - all plan/03 §7 invariants -> `artifacts/phase1/data_quality_report.md`.
8. `build_ground_truth.py` - draft `evals/golden_set.yaml` (38 CQs, 12 core) + `evals/gt/*.sql`,
   SQL verified with DuckDB against the curated Parquet files.

Expected local results (snapshot `2026-12-19`):

| Artifact | Count |
|---|---|
| Manifest artifacts | 116 (10 SEC metadata/index + 25 SEC docs + 61 press + 20 news) |
| financial_facts | 8,005 rows, 38 concepts |
| filings_index | 61 rows |
| segment_quarterly | 33 rows (8 quarters + 3 annual periods x 3 segments) |
| corporate_events | 59 rows across 9 populated categories (8 plan categories + `FINANCING`; `CAPITAL_RETURN` is allowed but has 0 rows) |
| KB documents | 109 (106 public + 3 synthetic restricted) |

## 3. AWS lifecycle (explicit approval required)

```sh
# dry runs (no AWS writes)
uv run python scripts/publish_snapshot.py
uv run python scripts/sync_kb.py
uv run python scripts/up.py
uv run python scripts/teardown.py

# approved mutations
make up          # cdk deploy PocDataStack + publish + KB ingestion/smoke
make publish     # publish only (raw/curated/KB S3, S3 Tables, DynamoDB, KB bucket)
make sync-kb     # start ingestion for both data sources + smoke Retrieve
make down        # empty buckets, delete Iceberg tables, cdk destroy, verify clean, tracing post-state
```

`make up` runs `scripts/up.py --apply`. On a fresh stack it deploys `corp-intel-poc-data` in
two phases: first the base resources (buckets, S3 Tables bucket/namespace, DynamoDB, Glue,
Managed KB, IAM roles), then uploads the generated `restricted/global-acl.json`, then updates
the stack to create the two Managed KB data sources. This two-phase step is required because
`RestrictedDemoDataSource` validates that the global ACL S3 URI already exists at creation time.
On an existing stack it deploys updates in place. `up.py` then exports outputs to untracked
`artifacts/stack-outputs.json`, runs `publish_snapshot.py --apply`, and runs `sync_kb.py --apply`.
`cdk synth` always synthesizes the full stack (both data sources).

Physical names keep the `corp-intel-poc-` prefix: raw/KB buckets, table bucket
`corp-intel-poc-tables-<account>-<region>`, DynamoDB table `corp-intel-poc-corporate-events`
(logical table `corporate_events`), Glue connection `corp-intel-poc-dynamodb`, Managed KB
`corp-intel-poc-kb` with data sources `corp-intel-poc-public-docs` and
`corp-intel-poc-restricted-demo`.

`publish_snapshot.py --apply` rebuilds KB docs and `global-acl.json` with the real KB bucket
name, validates with `--require-real-acl-bucket` semantics, uploads raw/curated/manifest to the
raw bucket, creates/overwrites Iceberg tables `corp_intel.financial_facts`,
`corp_intel.filings_index`, `corp_intel.segment_quarterly` via PyIceberg REST (SigV4 signing
name `s3tables`), batch-loads DynamoDB (removing stale keys), and uploads KB docs/sidecars/ACL.

`sync_kb.py --apply` starts ingestion for both data sources, polls to completion, lists KB
documents/statuses, runs public and metadata smoke `Retrieve` queries, and runs three
no-identity probes for restricted synthetic phrases (expected: 0 restricted hits). Report:
`artifacts/phase1/kb_sync.json`.

## 4. Gate checks and artifacts (untracked)

- `artifacts/phase1/data_quality_report.md` / `.json`, `manifest_hash.txt`
- `artifacts/phase1/publish_report.json`
- `artifacts/phase1/kb_sync.json`, `kb_documents_public.json`, `kb_documents_restricted.json`
- `artifacts/phase1/up_report.json`, `teardown_report.json`
- `artifacts/stack-outputs.json` (contains account IDs/ARNs - never commit)
- `evals/golden_set.yaml`, `evals/golden_set_meta.yaml`, `evals/gt/*.sql` (committed, sanitized)

After `make publish`, confirm `data_quality_report.md` passes with no ACL placeholder warning
(`validate_data.py` is re-run inside publish with the real bucket). After `make down`, verify
`teardown_report.json` shows `clean: true` and Transaction Search post-state is `XRay`/no-op.

## 5. Known data notes and Phase 2 inputs

- `financial_facts` includes 10-K/10-Q/8-K forms only; DEF 14A facts are excluded to keep
  financial-statement provenance.
- `is_annual_duration` is duration >=300 days, which also matches trailing-twelve-month facts
  in 10-Qs. FY queries should also filter `form='10-K'` and `fiscal_period='FY'`.
- `is_latest_for_period` is global latest (including later filings/restatements). For
  point-in-time questions, filter `filed_date <= cutoff` first, then pick the latest period.
- Q4 2025 consolidated net sales and capex are derived as FY2025 10-K fact minus 9-month 2025
  YTD fact because XBRL companyfacts has no standalone 90-day Q4 fact. The Q4 segment rows come
  from the Q4 earnings release (Ex. 99.1).
- Segment revenue/operating income sums reconcile exactly to consolidated XBRL facts for all
  11 periods (0 delta); margin arithmetic is recomputed on every row.
- ACQUISITION has 4 events (MGM, One Medical, iRobot, Globalstar) vs the plan's suggested 8-12:
  only four named transactions are documented in the frozen snapshot; none were fabricated.
  Debt/credit events (term loan, revolving credit, note redemption, delayed-draw term loan,
  convertible notes) use an added `FINANCING` category; the AWS $230M startup credits program
  is `OTHER`. `CAPITAL_RETURN` remains in the enum but has no rows (no dividends/buybacks in
  the snapshot).
- `global-acl.json` and metadata sidecars live under `restricted/` and `public/` respectively,
  but Managed KB ingestion does not count them as documents: verified ingestion scans
  106 public + 3 restricted documents (109 total, matching the KB manifest) with 0 failures.
- After CDK deploy, verify the Glue connection is schema version 2 and `READY`:
  `aws glue get-connection --name corp-intel-poc-dynamodb --query 'Connection.[ConnectionSchemaVersion,Status]'`.
  AWS Glue sets the schema version; CFN does not expose it as an input.
- Glue catalog discovery is still `OPTED_OUT` in the target account; opt-in is an account-level
  change requiring approval before Phase 2 structured ingestion.
- Segment rows carry `verified_by` = automated cross-check + agent review only; human
  reviewer initials/date sign-off is still pending and is required before the Phase 3 freeze
  of the golden set.
- Public press releases fetched into untracked KB docs include public media contact emails;
  these are not tracked. Run `make hygiene` before every commit.
