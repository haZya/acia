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

## Quickstart

Prerequisites: Python 3.12-3.13 with `uv`, Node >= 20.12, GNU make, and an AWS profile selected
out-of-band via the environment (`AWS_PROFILE`, never committed).

```sh
uv sync                         # Python dependencies and lockfile (creates .venv)
(cd infra && npm ci)            # CDK dependencies from the lockfile
make test                       # local unit tests; no live AWS calls
make hygiene                    # scan git-tracked files for secrets and identifiers
make synth                      # synthesize the CDK app; no AWS calls
```

`make up`, `make down`, snapshot publish steps, `make context`, `make eval` and
`make tracing-on/off` touch AWS and require explicit approval for that action. See
`AGENTS.md` for the permission gate, budget, hygiene rules and MCP setup, and
`docs/runbooks/README.md` for operator conventions.

## Configuration

- Default model: `global.amazon.ergo-1.0` (`config/models.yaml`; override with `MODEL_ID` or
  `--model`). `us.amazon.ergo-1.0` is the US-routing option.
- Snapshot: `2026-12-19`; region `us-east-1`; name prefix `corp-intel-poc`.
- Harness limits for all arms: `maxIterations: 12`, `timeoutSeconds: 300`, `maxTokens: 4096`,
  idle session timeout 300 s, max lifetime 3,600 s; Memory disabled for scored runs.
- Optional features are off by default: Aurora (`ENABLE_AURORA=false`), hosted UI
  (`ENABLE_HOSTED_UI=false`), harness Memory, Context trace analysis, custom KMS keys,
  VPC-mode harness, COA, AWS Greenlight, GitHub Actions and identity-provider changes.
