# AWS Context semantic layer runbook

Provisions the AWS Context ontology, connections, Agent Context, grounding review,
customization uploads and direct-retrieval smoke. Run commands from `acia/`. Context
`Create*`/`Update*`/`StartTask`/`Accept*`/`Reject*` calls and smoke retrieval are
paid/mutating AWS actions and need explicit approval; dry runs and local tests never call
AWS.

## 1. Local checks

```sh
uv run pytest tests/test_ontology.py tests/test_context_docs.py tests/test_context_provision.py tests/test_context_smoke.py
uv run python scripts/context_provision.py          # dry run
uv run python scripts/context_smoke.py              # dry run
make hygiene
```

Inputs:

- `ontology/corporate-intelligence.ttl` - custom ontology.
- `context/data_dictionary.md`, `context/query_examples.sql` (table-ARN placeholders rendered
  at provisioning time), `context/retrieval_instructions.md` - runtime Context artifacts.
- `context/grounding_allowlist.yaml` - machine-readable grounding allowlist used by
  provisioning (accepted classes/columns and reject reasons).

## 2. Prerequisites (approval required)

- Data stack deployed and KB synced. `make up` provisions Context automatically unless
  `--skip-context` is passed to `scripts/up.py`; stack outputs are in untracked
  `artifacts/stack-outputs.json`.
- Glue Data Catalog auto-discovery must be `OPTED_IN` in the account/region before structured
  Glue metadata ingestion (required before `make up`; enable with approval). Run
  `make preflight` first (read-only) to record the original mode at
  `artifacts/context/glue-discovery-pre-state.json` (raw `aws glue get-catalog-discovery`
  JSON with `"Mode"` is also accepted there); do not change it without approval. `make down`
  restores the recorded mode.
- S3 Tables must be mounted in Glue Data Catalog through the `s3tablescatalog` federated
  catalog. `--stage connections` creates it if absent; `make down` deletes it only if this
  project created it.
- Build order matters: ingested structured tables must exist before the custom ontology is
  loaded, otherwise grounding's initial run sees no tables. To reload an edited ontology,
  upload a new content-addressed version and update the Agent Context mapping to trigger
  grounding.
- AWS Context grounding covers Glue catalog tables; the federated DynamoDB
  `corporate_events` table currently gets no `ONTOLOGY_GROUNDING` proposal and is served
  through agentic retrieval (see `context/data_dictionary.md`).

## 3. Provision (approval required)

```sh
make context STAGE=ontology       # CreateOntology (reuses matching source)
make context STAGE=connections    # glue-s3tables-financials, glue-dynamodb-events, kb-corp-docs
make context STAGE=agent-context  # corp-intel-poc + mappings; wait ACTIVE
make context-import               # StartTask importOntology only
make context-inspect              # dump pending proposals to artifacts/context/grounding_proposals.json
make context STAGE=grounding      # accept allowlisted links, drop other columns, reject rest
make context STAGE=customization  # importDataDictionary + importVerifiedQueries
make context STAGE=instructions   # set retrieval instructions via CreateChangeSet
make context-status               # local state summary
```

`make context` with the default `STAGE=all` runs the full chain. Provisioning is idempotent;
state and IDs stay in untracked `artifacts/context-state.json` and
`artifacts/context-ids.json`. Accepted/rejected grounding evidence stays in untracked
`artifacts/context/grounding_decisions.json`; modify `context/grounding_allowlist.yaml` only
for a deliberate allowlist gap.

## 4. Direct smoke (paid; approval required)

```sh
make context-smoke
# or: uv run python scripts/context_smoke.py --apply [--cqs core] [--max-iterations 8]
```

Runs graph checks, selected `ExecuteSql` verified queries and `AgenticRetrieveStream` for the
12 core CQs directly against the Agent Context. Sanitized reports are written to untracked
`artifacts/context/context_smoke.json` and `context_smoke.md`.

## 5. Iterating and teardown

- Ontologies are versioned by content; an edited TTL creates a new ontology name suffix
  instead of mutating a published one. Update the Agent Context mapping and re-run the
  relevant stages.
- Structured table ingestion can lag Glue catalog discovery by several minutes. The
  provisioner waits up to `--table-ingest-timeout` (default 900 s) before loading the custom
  ontology. If the custom ontology was loaded before tables appeared, reload a new
  content-addressed ontology copy and mapping with
  `context_provision.py --apply --stage agent-context --reload-ontology`, then re-run
  `--stage grounding`. Grounding decisions are scoped to the current Agent Context id and
  stale decisions from an earlier Agent Context are reset automatically.
- `make down` deletes PoC-owned Context resources (Agent Context, curation policy,
  connections, ontologies, waiting through the ontology cooldown), then completes the data
  teardown and pre-state restoration described in [consumer-ops.md](consumer-ops.md). Local
  state and artifacts remain for `make up`.
