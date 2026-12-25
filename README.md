# Amazon Corporate Intelligence Assistant (ACIA)

A production-shaped, cost-conscious proof of concept that puts **AWS Context** between an
analyst and a frozen, reproducible snapshot of Amazon.com, Inc. corporate data: SEC XBRL facts
and filings, Amazon press and news items, curated segment metrics and corporate events.

> **Research PoC only. Not investment advice.** The corpus is public data plus clearly
> labelled synthetic restricted notes used only for the Phase 4 ACL demonstration. The
> managed harness/gateway path is public-only; per-user ACL enforcement is demonstrated
> with direct identity-enhanced KB/Context sessions.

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
| `context/` | Runtime Context inputs: data dictionary, verified SQL examples, retrieval instructions, grounding allowlist |
| `evals/` | Golden set (logical ACL roles only), ground-truth queries, sanitized report summaries |
| `apps/cli/`, `apps/web/` | `corp-intel` CLI and minimal React UI with a small local FastAPI backend |
| `tests/` | Unit tests for transforms, validators, scoring, the web backend and hygiene (no live AWS calls by default) |
| `artifacts/` | Gitignored generated IDs, raw eval outputs and local evidence |
| `docs/` | Operator runbooks and conventions |

## Quickstart

Prerequisites: Python 3.12-3.13 with `uv`, Node >= 20.12, GNU make, and an AWS profile selected
out-of-band via the environment (`AWS_PROFILE`, never committed).

```sh
uv sync                         # Python dependencies and lockfile (creates .venv)
(cd infra && npm ci)            # CDK dependencies from the lockfile
(cd apps/web && npm ci)         # React UI dependencies from the lockfile
make test                       # Python + React UI tests; no live AWS calls
make hygiene                    # scan git-tracked files for secrets and identifiers
make synth                      # synthesize the CDK app; no AWS calls
make snapshot                   # local snapshot pipeline (public network; no AWS writes)
make web-build                  # build the React UI into apps/web/dist
```

## Consumer CLI and local React UI

The `corp-intel` CLI and the minimal React (Vite + TypeScript) UI use the same local service
layer. Both read deployment state from untracked `artifacts/` and invoke the deployed harnesses
only when you explicitly run `ask` or `compare` (paid AWS calls; one fresh session per attempt).
The UI backend runs on localhost with the operator's credentials - zero hosting cost.

```sh
apps/cli/corp-intel status                       # local state summary; no AWS calls
apps/cli/corp-intel ask "What were FY2025 net sales?" --arm context
apps/cli/corp-intel ask "..." --arm kb --model us.amazon.ergo-1.0 --json
apps/cli/corp-intel compare "..."                # side-by-side columns for all three arms
apps/cli/corp-intel ui                           # FastAPI + React UI at http://127.0.0.1:8000
make demo                                        # same local UI with curated demo questions
apps/cli/corp-intel eval run --arms all --cqs core   # dry run; add --apply + confirmation for paid runs
apps/cli/corp-intel snapshot plan
```

On Windows use `apps\cli\corp-intel.cmd` (or `PYTHONPATH=apps/cli/src uv run python -m corp_intel ...`).
`corp-intel status` reports the local deployment marker; the stack may still be idle/not deployed
after `make down` - run `make up` (with approval) before asking. The managed harness/gateway path
is public-corpus only and makes no per-user ACL claim; per-user ACLs are demonstrated through
direct identity-enhanced KB/Context sessions (Phase 4).

The optional hosted UI path is flag-off by default: `ENABLE_HOSTED_UI=true make up` or
`make web-deploy` deploys `PocWebStack` (private S3 + CloudFront OAC + a private Lambda API in
clearly labelled public-corpus demo mode); `make down` removes it. It never puts AWS credentials
in the browser and exposes no restricted docs.

Deploy and operate with the runbooks:

- [`docs/runbooks/phase1-data-foundation.md`](docs/runbooks/phase1-data-foundation.md) -
  publish the frozen snapshot, deploy `PocDataStack` and sync the Managed KB, re-publish/re-sync
  individual steps, and tear down.
- [`docs/runbooks/phase2-context-semantic-layer.md`](docs/runbooks/phase2-context-semantic-layer.md) -
  provision the AWS Context ontology, connections, Agent Context, grounding, customization and
  run the direct retrieval smoke.
- [`docs/runbooks/phase3-agentcore-evaluation.md`](docs/runbooks/phase3-agentcore-evaluation.md) -
  deploy the AgentCore gateways and three harnesses, run the pilot/full evaluation, score runs,
  generate sanitized reports and tear down.
- [`docs/runbooks/phase4-identity-policy.md`](docs/runbooks/phase4-identity-policy.md) -
  apply identity-aware KB/Context settings, provision and enforce Gateway Cedar policies, and
  run the direct identity-enhanced G1-G3 ACL matrix.
- [`docs/runbooks/phase5-consumer-ops.md`](docs/runbooks/phase5-consumer-ops.md) - CLI and UI
  commands, full `make up` / `make down`, optional hosted UI, refresh/rebuild steps,
  troubleshooting and hygiene.
- [`docs/runbooks/README.md`](docs/runbooks/README.md) - operator conventions; `AGENTS.md` -
  approval, hygiene and MCP conventions. Demo walkthrough: [`docs/demo.md`](docs/demo.md).
  Optional GitHub Actions design note: [`docs/github-actions.md`](docs/github-actions.md).

`make publish`, `make sync-kb`, `make up`, `make down`, `make context`, `make identity`,
`make acl-matrix`, `make policy`, `make policy-verify`, `make context-smoke`, `make eval`,
`make web-deploy` and `make tracing-on/off` mutate or spend on AWS and require explicit approval
for that action. Scripts that mutate AWS default to a dry run and require `--apply`.

## Configuration

- Default model: `global.amazon.ergo-1.0` (`config/models.yaml`; override with `MODEL_ID` or
  `--model`). `us.amazon.ergo-1.0` is the US-routing option.
- Snapshot: `2026-12-19`; region `us-east-1`; name prefix `corp-intel-poc`; corpus limits and
  curated source allowlists live in `config/sources.yaml`; XBRL concept roles in
  `config/concepts.yaml`. Real SEC contact email, AWS profile and ACL role-to-email mapping live
  only in gitignored `config/local/` (see `config/acl-users.example.yaml`).
- Optional features are off by default: Aurora (`ENABLE_AURORA=false`), hosted UI
  (`ENABLE_HOSTED_UI=false`; optional low-cost S3 + CloudFront OAC path for manual demos with
  approval), harness Memory, Context trace analysis, custom KMS keys, VPC-mode harness, COA,
  AWS Greenlight (Phase 4b; not implemented; see
  [`docs/greenlight-policy-authoring.md`](docs/greenlight-policy-authoring.md)), GitHub
  Actions and identity-provider changes.
