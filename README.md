# Amazon Corporate Intelligence Assistant (ACIA)

A production-shaped, cost-conscious proof of concept that puts **AWS Context** between an
analyst and a frozen, reproducible snapshot of Amazon.com, Inc. corporate data: SEC XBRL facts
and filings, Amazon press and news items, curated segment metrics and corporate events.

> **Research PoC only. Not investment advice.** Public data only. Phases 1-3 use a public
> corpus and a service-role retrieval path; per-user access control is deferred to Phase 4.
> Synthetic restricted notes exist only to exercise ACL-aware retrieval later.

## How it works

- **Frozen snapshot** - SEC EDGAR XBRL and filings, Amazon press/news, curated segment and
  event tables, plus clearly labelled synthetic restricted notes for ACL testing. Everything
  is hashed and stamped with a snapshot id and as-of date.
- **Data foundation** - CDK provisions private S3 buckets, S3 Tables (Iceberg), DynamoDB
  `corporate_events`, Glue catalog wiring, and an Amazon Bedrock Managed Knowledge Base with
  two S3 data sources (public docs and an ACL-enabled synthetic restricted subset).
- **Semantic layer** - an AWS Context Agent Context connects the structured sources and the
  Managed KB through the built-in Data, Enterprise and Business Process ontologies plus a
  small custom Turtle ontology, grounding, data dictionary, verified SQL examples and
  retrieval instructions.
- **Agents** - Amazon Bedrock AgentCore Gateways expose Context and the Managed KB as tools to
  three config-only harnesses (`model-only`, `kb-only`, `context-on`), all using Amazon Ergo
  (`global.amazon.ergo-1.0` by default; the model is configurable).
- **Evaluation and consumers** - AgentCore Evaluations and Observability score and trace the
  three arms. A CLI and a minimal React (Vite + TypeScript) UI served on localhost are the
  consumer surfaces.

## Repository layout

| Path | Purpose |
|---|---|
| `infra/` | CDK app (TypeScript): `PocDataStack` plus optional flag-gated stacks |
| `assistant/` | AgentCore CLI project: harnesses, gateways, targets, prompts, policies |
| `scripts/` | Snapshot, validation, KB, Context provisioning, eval, reporting, hygiene, teardown, tracing toggle |
| `config/` | Committed defaults (`sources.yaml`, `concepts.yaml`, `models.yaml`, `pricing.yaml`, `arms.yaml`); real overrides live in gitignored `config/local/` |
| `data/` | Synthetic seed docs and reviewed manifests; raw, curated and generated KB outputs are gitignored |
| `ontology/` | Custom `corporate-intelligence.ttl` and local validation tests |
| `context/` | Data dictionary, verified SQL examples, retrieval instructions, grounding decisions |
| `evals/` | Golden set (logical ACL roles only), ground-truth queries, sanitized report summaries |
| `apps/cli/`, `apps/web/` | `corp-intel` CLI and minimal React UI with a small local FastAPI backend |
| `tests/` | Unit tests for transforms, validators, scoring, the web backend and hygiene (no live AWS calls by default) |
| `artifacts/` | Gitignored generated IDs, raw eval outputs and local evidence |
| `docs/` | Operator runbooks and conventions |

Workspace-level `plan/`, `ontology/` (reference images) and `architecture.png` are planning
inputs and are not modified by this project.

## Phase 1 data foundation

The frozen snapshot (`2026-12-19`) is built locally from public sources and loaded into AWS:

- **Snapshot pipeline (local + public network, no AWS writes):** `make snapshot` runs SEC
  metadata/plan/fetch, Press Center + About Amazon News fetch (Playwright, polite delays),
  structured transforms, KB doc/sidecar/ACL generation, validation and the draft golden set.
  Review `data/plan/snapshot_plan.json` after `make snapshot-plan` before fetching.
- **Corpus:** 109 KB documents (25 SEC documents, 61 Press Center items, 20 About Amazon News
  posts, 3 clearly labelled synthetic restricted notes); 8,005 XBRL facts across 38 concepts;
  61 filings-index rows; 33 curated segment-quarterly rows; 59 curated corporate events.
- **AWS load:** `make up` deploys `PocDataStack` (raw + KB S3 buckets, S3 Tables bucket +
  `corp_intel` namespace, DynamoDB `corporate_events`, Glue DB + unified DYNAMODB connection,
  Managed KB + `public-docs`/`restricted-demo` data sources, KB/Context IAM roles), publishes
  raw/curated/KB data, creates/loads Iceberg tables and loads DynamoDB, then triggers KB
  ingestion and smoke retrieval. `make down` empties buckets, drops Iceberg tables, destroys
  the stack, verifies no `corp-intel-poc-*` resources remain and applies the tracing post-state.
- **Evidence (untracked):** `artifacts/phase1/data_quality_report.md`, `publish_report.json`,
  `kb_sync.json`, `up_report.json`, `teardown_report.json`; `artifacts/stack-outputs.json`
  holds deployed IDs/ARNs. Committed sanitized manifest: `data/manifests/snapshot_2026-12-19.json`.
- **Draft evaluation set:** `evals/golden_set.yaml` (38 CQs, 12 core) with computed numeric
  ground truth and cited narrative assertions; SQL in `evals/gt/` is verified with DuckDB.

See `docs/runbooks/phase1-data-foundation.md` for commands, expected counts and data notes.
`publish_snapshot.py`, `sync_kb.py`, `up.py` and `teardown.py` default to dry runs and require
`--apply` (the Makefile's `publish`, `sync-kb`, `up`, `down` targets) after explicit approval.

## Phase 2 AWS Context semantic layer

- **Ontology:** 36-class custom Turtle ontology (`ontology/corporate-intelligence.ttl`)
  with rules R1-R7, SHACL shapes, per-class identity/label properties and a citation to the
  FY2025 Form 10-K Note 10 for R2; validated locally with rdflib and pyshacl.
- **Context provisioning:** `scripts/context_provision.py` (idempotent, dry-run default,
  `--stage`) creates the custom ontology, three connections (`glue-s3tables-financials`,
  `glue-dynamodb-events`, `kb-corp-docs`), the `corp-intel-poc` Agent Context with
  Glue-to-Data and KB-to-custom+Enterprise+BusinessProcess mappings, reviews grounding
  proposals against `context/grounding_allowlist.yaml`, uploads the data dictionary and
  verified SQL examples, and sets retrieval instructions. State stays in untracked
  `artifacts/context-state.json` and `artifacts/context-ids.json`.
- **Customization:** `context/data_dictionary.md`, `context/query_examples.sql` (10
  single-statement queries with table-ARN placeholders rendered at provisioning time),
  `context/retrieval_instructions.md`, `context/grounding_allowlist.yaml`,
  `context/grounding_decisions.md`.
- **Direct validation:** `scripts/context_smoke.py` runs graph checks, ExecuteSql checks and
  `AgenticRetrieveStream` on the 12 core CQs directly against the Agent Context, writing
  untracked `artifacts/phase2/context_smoke.json` and `.md`.
- **Lifecycle:** `make context`, `make context-import`, `make context-inspect`,
  `make context-smoke`, `make context-status`; `make up` provisions Context after KB sync;
  `make down` deletes Context resources before destroying the data stack.

See `docs/runbooks/phase2-context-semantic-layer.md` for the approval-gated stage workflow,
grounding review loop and Glue catalog discovery opt-in/restore note.

## Quickstart

Prerequisites: Python 3.12-3.13 with `uv`, Node >= 20.12, GNU make, and an AWS profile selected
out-of-band via the environment (`AWS_PROFILE`, never committed).

```sh
uv sync                         # Python dependencies and lockfile (creates .venv)
(cd infra && npm ci)            # CDK dependencies from the lockfile
make test                       # local unit tests; no live AWS calls
make hygiene                    # scan git-tracked files for secrets and identifiers
make synth                      # synthesize the CDK app; no AWS calls
make snapshot                   # local snapshot pipeline (public network; no AWS writes)
```

`make up`, `make down`, snapshot publish steps, `make context` (and its stage targets),
`make context-smoke`, `make eval` and `make tracing-on/off` touch AWS and require explicit
approval for that action. See `AGENTS.md` for the permission gate, budget, hygiene rules and
MCP setup, and `docs/runbooks/README.md` for operator conventions.

## Configuration

- Default model: `global.amazon.ergo-1.0` (`config/models.yaml`; override with `MODEL_ID` or
  `--model`). `us.amazon.ergo-1.0` is the US-routing option.
- Snapshot: `2026-12-19`; region `us-east-1`; name prefix `corp-intel-poc`; corpus limits and
  curated source allowlists live in `config/sources.yaml`; XBRL concept roles in
  `config/concepts.yaml`. Real SEC contact email, AWS profile and ACL role-to-email mapping live
  only in gitignored `config/local/` (see `config/acl-users.example.yaml`).
- Harness limits for all arms: `maxIterations: 12`, `timeoutSeconds: 300`, `maxTokens: 4096`,
  idle session timeout 300 s, max lifetime 3,600 s; Memory disabled for scored runs.
- Optional features are off by default: Aurora (`ENABLE_AURORA=false`), hosted UI
  (`ENABLE_HOSTED_UI=false`), harness Memory, Context trace analysis, custom KMS keys,
  VPC-mode harness, COA, AWS Greenlight, GitHub Actions and identity-provider changes.
