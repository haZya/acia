# Amazon Corporate Intelligence Assistant (ACIA)

![AWS](https://img.shields.io/badge/AWS-FF9900?style=flat-square&logo=amazonwebservices&logoColor=white)
![Amazon Bedrock](https://img.shields.io/badge/Amazon%20Bedrock-232F3E?style=flat-square)
![AgentCore](https://img.shields.io/badge/AgentCore-0F766E?style=flat-square)
![AWS Context](https://img.shields.io/badge/AWS%20Context-1D4ED8?style=flat-square)
![Context Ontology](https://img.shields.io/badge/Context%20Ontology-7C3AED?style=flat-square)
![Agentic Harness](https://img.shields.io/badge/Agentic%20Harness-0E7490?style=flat-square)
![Context On/Off Eval](https://img.shields.io/badge/Context%20On%2FOff%20Eval-B45309?style=flat-square)

A production-shaped, cost-conscious proof of concept that puts **AWS Context** between an
analyst and a frozen, reproducible snapshot of Amazon.com, Inc. corporate data: SEC XBRL facts
and filings, Amazon press and news items, curated segment metrics and corporate events.

> **Research PoC only. Not investment advice.** The corpus is public data plus clearly
> labelled synthetic restricted notes used only for the access-control (ACL) demonstration.
> The managed harness/gateway path is public-only; per-user ACL enforcement is demonstrated
> with direct identity-enhanced KB/Context sessions.

## Highlights

- **Context ontology and semantic layer** - a custom Turtle ontology
  (`ontology/corporate-intelligence.ttl`) on top of AWS Context's built-in Data, Enterprise
  and Business Process ontologies, with grounding, a data dictionary, verified SQL examples
  and retrieval instructions (`context/`) connecting S3 Tables, DynamoDB and the Managed
  Knowledge Base.
- **Agentic harness and gateways** - Amazon Bedrock AgentCore Gateways expose AWS Context
  and Managed KB retrieval as tools to three config-only harnesses (`model_only`,
  `kb_only`, `context_on`) with explicit tool allowlists and Cedar policies
  (`assistant/`).
- **Context On/Off evaluation** - one 38-CQ golden set across all three arms, scored
  deterministically and with AgentCore judge metrics, with cost and latency tracking and
  pre-registered decision thresholds. See [Evaluation results](#evaluation-results) and
  [`evals/reports/full/report.md`](evals/reports/full/report.md).
- **Reproducible data foundation** - a hashed frozen snapshot, S3 Tables (Iceberg),
  DynamoDB, Glue catalog wiring, a Bedrock Managed Knowledge Base and CDK infrastructure.
- **Identity and ACL demonstrations** - identity-enhanced KB/Context sessions, Gateway Cedar
  policies, an ACL matrix and an optional Lake Formation spike for S3 Tables.

## Architecture

[![End-to-end architecture](docs/diagrams/01-end-to-end-architecture.png)](docs/diagrams/01-end-to-end-architecture.png)

*End-to-end architecture: public sources, data foundation, AWS Context semantic layer, AgentCore gateways and Cedar policy, three harness arms, consumers and evaluation.*

[![AWS Context semantic layer](docs/diagrams/02-aws-context-semantic-layer.png)](docs/diagrams/02-aws-context-semantic-layer.png)

*AWS Context semantic layer: ontologies and connections, Agent Context graph, grounding, curation and customization, MCP/Gateway interfaces and identity-scoped access.*

[![Harness arms, evaluation and identity-enhanced ACL path](docs/diagrams/03-harness-arms-evaluation-identity.png)](docs/diagrams/03-harness-arms-evaluation-identity.png)

*Harness arms, evaluation and identity-enhanced ACL path: config-only arms on Amazon Ergo, Gateway/Cedar policy, full evaluation and direct ACL sessions.*

Editable `.drawio` sources plus the data-pipeline ([diagram 4](docs/diagrams/04-data-pipeline-and-publication.png)) and identity/ACL/policy ([diagram 5](docs/diagrams/05-identity-acl-and-gateway-policy.png)) deep dives are in [`docs/diagrams/`](docs/diagrams/README.md).

[![AWS Context Agent Context graph](docs/screenshots/context-graph.png)](docs/screenshots/context-graph.png)

*Generated Agent Context graph for the frozen snapshot (top 1,046 of 1,051 entities): documents, financial and segment metrics, ontology types and retrieval rules linked in AWS Context.*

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
  three config-only harnesses (`model_only`, `kb_only`, `context_on`), all using Amazon Ergo
  (`global.amazon.ergo-1.0` by default; the model is configurable).
- **Evaluation and consumers** - AgentCore Evaluations and Observability score and trace the
  three arms. A CLI and a minimal React (Vite + TypeScript) UI (local or optional hosted) are
  the consumer surfaces.

## Evaluation results

Full run (`full`: 38 CQs x 3 arms, 114 runs; all-attempts view, sanitized aggregates only).
Cost figures are estimates from `config/pricing.yaml`. See
[`evals/reports/full/report.md`](evals/reports/full/report.md) for the full scorecard and
[`docs/runbooks/agentcore-evaluation.md`](docs/runbooks/agentcore-evaluation.md) for scoring
details; regenerate charts with `make charts RUN_ID=full`.

![Headline metrics by arm](evals/reports/full/charts/headline_metrics.svg)

![Correctness (GT) by category and arm](evals/reports/full/charts/category_correctness.svg)

![Accuracy vs. estimated cost per CQ](evals/reports/full/charts/cost_accuracy.svg)

![Latency and tool use by arm](evals/reports/full/charts/latency_and_tool_calls.svg)

## Repository layout

| Path | Purpose |
|---|---|
| `infra/` | CDK app (TypeScript): `PocDataStack` and optional `PocWebStack` (hosted UI) |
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
| `docs/` | Operator runbooks, demo script, design notes and [architecture diagrams](docs/diagrams/README.md) |

## Quickstart (local, no AWS writes)

Prerequisites: Python 3.12-3.13 with `uv`, Node >= 26, and GNU make (WSL/Git Bash on
Windows).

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

`make snapshot` needs a real SEC contact email via `ACIA_SEC_CONTACT_EMAIL` or gitignored
`config/local/aciaconfig.yaml` (see
[`data-foundation.md`](docs/runbooks/data-foundation.md#1-local-configuration-never-committed)).

## Quick deploy

Everything below mutates or spends on AWS and needs explicit approval for that action.
`make up` rebuilds the full stack from the local snapshot and config in roughly 30-40
minutes and writes `artifacts/up_report.json`; `make down` removes all stacks and resources
and writes `artifacts/teardown_report.json`.

Before the first `make up`:

- Create gitignored `config/local/aciaconfig.yaml` with `sec_contact_email`, `aws_profile`
  and `region`, and copy `config/acl-users.example.yaml` to
  `config/local/acl-users.yaml` (placeholder emails are fine for a first deploy).
- Use a CDK-bootstrapped account/region (`CDKToolkit`, checked by `make preflight`) with AWS
  credentials via `AWS_PROFILE` or `config/local/aciaconfig.yaml`, and install the
  `agentcore` CLI >= 1.8.0 on `PATH`.
- Enable Glue Data Catalog auto-discovery (`Mode=OPTED_IN`) in the account/region: AWS
  Context structured-table ingestion requires it before `make up`. Run `make preflight`
  first (read-only) so the original mode is recorded in
  `artifacts/context/glue-discovery-pre-state.json`, then opt in with approval (for example
  `aws glue put-catalog-discovery --mode OPTED_IN` or the Glue console). If discovery is
  already `OPTED_IN`, leave it; `make down` restores the recorded mode.
- Have the local snapshot built (`make snapshot`) and local checks passing.

```sh
make preflight                    # read-only AWS checks; records tracing + Glue discovery pre-states
aws glue put-catalog-discovery --mode OPTED_IN   # once per account/region; approval required
make up                           # data stack, publish, KB sync, Context, AgentCore + policies
ENABLE_HOSTED_UI=true make up     # full rebuild plus hosted public-corpus UI (PocWebStack)
make web-deploy                   # deploy/update only the hosted UI on an existing deployment
make down                         # remove all stacks/resources, including hosted UI
```

The optional hosted UI is off by default (`ENABLE_HOSTED_UI=false`). `PocWebStack` is a
public-corpus demo only: private S3 + CloudFront OAC + a private Lambda API, no AWS
credentials in the browser, no restricted docs and no per-user ACL claim; its origin timeout
is about 2 minutes. The URL and deploy report are written to untracked
`artifacts/web-outputs.json` and `artifacts/web/web-deploy-report.json`.

## Consumer CLI and local React UI

The `corp-intel` CLI and the minimal React (Vite + TypeScript) UI use the same local service
layer. Both read deployment state from untracked `artifacts/` and invoke the deployed harnesses
only when you explicitly run `ask` or `compare` (paid AWS calls; one fresh session per attempt).
The UI backend runs on localhost with the operator's credentials - zero hosting cost.

[![Minimal UI: Context On answer with cited sources](docs/screenshots/minimal-ui.png)](docs/screenshots/minimal-ui.png)

*Minimal UI: a Context On answer with structured figures, calculation, cited sources and latency/token/tool metadata.*

[![Minimal UI: side-by-side comparison of all three arms](docs/screenshots/minimal-ui-comparison.png)](docs/screenshots/minimal-ui-comparison.png)

*Minimal UI: side-by-side comparison of Model only (A), Vector KB only (B) and Context On (C) for the same question.*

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

On Windows use `apps\cli\corp-intel.cmd` (or set `PYTHONPATH=apps/cli/src` and run
`uv run python -m corp_intel ...`). `corp-intel status` reports the local deployment marker;
the stack may still be idle/not deployed after `make down` - run `make up` (with approval)
before asking. The managed harness/gateway path is public-corpus only and makes no per-user
ACL claim; per-user ACLs are demonstrated through direct identity-enhanced KB/Context
sessions. For the optional hosted UI (`PocWebStack`), see [Quick deploy](#quick-deploy);
localhost remains the full-featured UI and identity/ACL demo path.

Deploy and operate with the runbooks:

- [`docs/runbooks/data-foundation.md`](docs/runbooks/data-foundation.md) - snapshot
  pipeline, data stack deploy, publish, KB sync and rebuild/teardown overview.
- [`docs/runbooks/context-semantic-layer.md`](docs/runbooks/context-semantic-layer.md) -
  provision the AWS Context ontology, connections, Agent Context, grounding, customization
  and run the direct retrieval smoke.
- [`docs/runbooks/agentcore-evaluation.md`](docs/runbooks/agentcore-evaluation.md) -
  deploy the AgentCore gateways and three harnesses, run the evaluation, score runs and
  generate sanitized reports.
- [`docs/runbooks/identity-policy.md`](docs/runbooks/identity-policy.md) -
  apply identity-aware KB/Context settings, enforce Gateway Cedar policies and run the
  direct identity-enhanced ACL matrix (plus the optional Lake Formation spike).
- [`docs/runbooks/consumer-ops.md`](docs/runbooks/consumer-ops.md) - CLI and UI commands,
  full `make up` / `make down`, optional hosted UI, refresh/rebuild steps, troubleshooting
  and hygiene.
- [`docs/runbooks/README.md`](docs/runbooks/README.md) - operator conventions, permission
  gate and hygiene; `AGENTS.md` - approval, hygiene and agent rules.
- [`docs/demo.md`](docs/demo.md) - 10-minute demo script.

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
  (`ENABLE_HOSTED_UI=false`; optional low-cost S3 + CloudFront OAC path for manual demos),
  harness Memory, Context trace analysis, custom KMS keys, VPC-mode harness, COA and AWS
  Greenlight (not implemented; design note:
  [`docs/greenlight-policy-authoring.md`](docs/greenlight-policy-authoring.md)).
