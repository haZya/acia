# Data foundation runbook

Builds the frozen public snapshot and loads it into S3, S3 Tables, DynamoDB and a Bedrock
Managed Knowledge Base. Run commands from `acia/`. Mutating AWS commands require explicit
approval for that action (see `AGENTS.md`).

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

Start with `example.com` placeholders if you like; replace them with real primary emails
before running identity-aware ACL checks and re-run `make publish` / `make sync-kb`.

## 2. Local snapshot (public network; no AWS writes)

```sh
uv sync
make test
uv run python scripts/fetch_sec.py --metadata-only   # cache SEC metadata for planning
make snapshot-plan     # write data/plan/snapshot_plan.json; review before fetching
make snapshot          # fetch SEC + press/news, build curated data/KB docs, validate, build golden set
```

`make snapshot` fetches and validates local snapshot data for the frozen snapshot
(`2026-12-19`) and writes a DRAFT golden set plus verified SQL to untracked
`artifacts/ground_truth/`. It does not overwrite tracked `evals/` or
`data/manifests/` files; updating the tracked frozen golden set requires an explicit
`python scripts/build_ground_truth.py --freeze`. Table semantics and known caveats live
in `context/data_dictionary.md`.

## 3. Deploy and operate (explicit approval required)

Prerequisite: Glue Data Catalog auto-discovery must be `OPTED_IN` in the account/region
before `make up` so AWS Context can ingest the structured tables. Run `make preflight` first
(read-only) to record the original mode in `artifacts/context/glue-discovery-pre-state.json`,
then enable discovery with approval (for example
`aws glue put-catalog-discovery --mode OPTED_IN` or the Glue console). `make down` restores
the recorded mode.

```sh
# local/read-only checks
make preflight                         # read-only AWS/environment checks -> artifacts/preflight/
uv run python scripts/publish_snapshot.py   # dry run
uv run python scripts/sync_kb.py            # dry run
uv run python scripts/up.py                 # dry run
uv run python scripts/teardown.py           # dry run

# approved mutations
make up          # full rebuild: data stack + publish + KB sync + Context + AgentCore/policies (+ optional hosted UI)
make publish     # publish raw/curated/KB data, Iceberg tables and DynamoDB events
make sync-kb     # ingest both KB data sources and run Retrieve smoke checks
make down        # full teardown; restores Glue discovery and Transaction Search pre-states
```

`make up` (`scripts/up.py --apply`) exports stack outputs to untracked
`artifacts/stack-outputs.json`, then applies KB identity settings, publishes the snapshot,
syncs the Managed KB, provisions Context, deploys AgentCore with Gateway policies, and (only
when `ENABLE_HOSTED_UI=true`) deploys the optional hosted UI. On a fresh stack it first
deploys base resources, uploads generated `restricted/global-acl.json`, then updates the
stack to create the Managed KB data sources (the restricted data source validates that the
ACL object exists at creation time). Pass `--skip-agentcore` for a data/Context-only rebuild,
or `--skip-context` to stop before Context.

`make down` deletes the optional hosted UI stack, Gateway policies and the AgentCore stack,
PoC-owned Context resources, empties versioned buckets, drops the Iceberg tables, destroys
`corp-intel-poc-data`, removes the Glue federated catalog only if this project created it,
restores the Glue catalog discovery and Transaction Search pre-states, and verifies no PoC
resources remain. Local snapshot, curated data, KB docs, state and artifacts stay untracked
so `make up` can rebuild. See [consumer-ops.md](consumer-ops.md) for the full lifecycle
details and rebuild timing.

Reports are written under untracked `artifacts/data/` (for example `data_quality_report.md`,
`publish_report.json`, `kb_sync.json`) plus `artifacts/up_report.json` and
`artifacts/teardown_report.json`.
