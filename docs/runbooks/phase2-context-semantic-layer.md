# Phase 2 semantic layer runbook

Phase 2 provisions the AWS Context ontology, connections, Agent Context, grounding
review, customization artifacts and direct-retrieval smoke validation. Commands run
from `acia/`. Context `Create*`/`Update*`/`StartTask`/`Accept*`/`Reject*` calls and
smoke retrieval are paid/mutating AWS actions and need explicit approval; dry runs
and local tests never call AWS.

## 1. Local artifacts and checks

- `ontology/corporate-intelligence.ttl` - 36-class custom ontology (rules R1-R7,
  SHACL shapes, per-class identity and label properties, FY2025 Form 10-K Note 10
  citation for R2).
- `context/data_dictionary.md` - table/column dictionary, units, duration and
  point-in-time rules, DynamoDB access pattern, known gaps.
- `context/query_examples.sql` - 10 single-statement verified SQL examples. Table
  ARNs are `{{TABLE_ARN_*}}` placeholders in the tracked template; provisioning
  renders real ARNs into untracked `artifacts/context/query_examples.rendered.sql`.
- `context/retrieval_instructions.md` - retrieval rules (1-2,048 characters, no
  placeholders or reserved tags).
- `context/grounding_allowlist.yaml` and `context/grounding_decisions.md` -
  allowlisted grounding links and decision record.

```sh
uv run pytest tests/test_ontology.py tests/test_context_docs.py tests/test_context_provision.py tests/test_context_smoke.py
uv run python scripts/context_provision.py                 # dry run
uv run python scripts/context_smoke.py                     # dry run
make hygiene
```

## 2. Prerequisites (approval required)

- Phase 1 data stack deployed and KB synced (`make up`; when rebuilding with
  `make up`, Phase 2 Context provisioning runs automatically unless `--skip-context`).
- Glue Data Catalog auto-discovery must be turned ON in the account before
  structured Glue metadata ingestion, then restored to its recorded pre-state
  (`OPTED_OUT`) afterward. Record the read-only pre-state with
  `aws glue get-catalog-discovery --region us-east-1`; do not change it without
  approval.
- Amazon S3 Tables must be mounted in the Glue Data Catalog through the
  `s3tablescatalog` federated catalog (the `s3TableBucket`/`s3Namespace` scope
  levels are not accepted by `CreateConnection`; the connection uses
  `glueCatalog` = the S3 Tables catalog ARN + `glueDatabase` = `corp_intel`).
  `scripts/context_provision.py --stage connections` checks and, with approval,
  creates the federated `s3tablescatalog` catalog if absent; record/restore the
  pre-state. See the AWS Glue S3 Tables integration documentation.
- Verify stack outputs exist in untracked `artifacts/stack-outputs.json`.
- Agent Context build order matters for grounding: structured tables must be
  ingested before the custom ontology is loaded, otherwise grounding's initial run
  sees no tables. When re-loading an ontology after ingestion, upload a new
  content-addressed ontology version and update the KB mapping (this triggers
  grounding); see `context/grounding_decisions.md` for the Phase 2 run.

## 3. AWS Context stages (approval required)

```sh
make context STAGE=ontology          # CreateOntology (reuses matching source)
make context STAGE=connections       # 3 connections; s3TableBucket selector falls back arn -> name -> whole catalog
make context STAGE=agent-context     # Agent Context corp-intel-poc + mappings; wait ACTIVE
# Grounding review loop:
make context STAGE=grounding         # or run steps individually below
uv run python scripts/context_provision.py --apply --stage grounding --import-only   # StartTask importOntology
make context-inspect                 # read-only: dump pending proposals to artifacts/phase2/grounding_proposals.json
make context STAGE=grounding         # accept allowlisted links/drop non-allowlisted columns, reject the rest
make context STAGE=customization     # StartTask importDataDictionary + importVerifiedQueries
make context STAGE=instructions      # CreateChangeSet retrieval instruction update
make context-status                  # local state summary (no AWS calls)
```

Optional review-loop demo: add `--hold-direct-changes` to `context_provision.py`
(or run `--stage curation-policy` before `--stage instructions`) to create and
associate the `corp-intel-hold-direct-modifications` curation policy. The
instruction changeset is then held as a `PENDING_REVIEW` proposal and the
instructions stage accepts it through `AcceptCurationProposal`.

State and IDs: untracked `artifacts/context-state.json` and
`artifacts/context-ids.json`. Never commit them.

## 4. Direct retrieval smoke (paid; approval required)

```sh
make context-smoke
# or: uv run python scripts/context_smoke.py --apply [--cqs core] [--max-iterations 8]
```

Runs `SearchAgentContext`/`TraverseAgentContext` graph checks, selected
`ExecuteSql` verified queries on `glue-s3tables-financials`, and
`AgenticRetrieveStream` for the 12 core CQs directly against the Agent Context.
Outputs untracked sanitized reports `artifacts/phase2/context_smoke.json` and
`context_smoke.md` with answers, citations, retrieved context excerpts, trace
event counts, latency, heuristic numeric/source checks, and an estimated trial
agent-unit/cost figure (the SDK does not expose actual agent-unit usage).

`StartEvaluation` is absent from the botocore `context` model (Phase 0 finding);
the direct smoke covers the Phase 2 validation instead of the built-in evaluation.

## 5. Iterating and teardown

- Ontology is versioned by content: an edited TTL creates a new ontology name
  suffix (`corp-intel-corporate-intelligence-<sha8>`) instead of mutating a
  published one. Update the Agent Context mapping, re-run the relevant stages,
  and record deviations in untracked phase reports.
- Grounding proposals outside the allowlist are rejected with a recorded reason;
  edit `context/grounding_allowlist.yaml` and re-run only for clear allowlist
  gaps, then update `context/grounding_decisions.md`.
- `make down` deletes ACIA-owned Context resources first (Agent Context ->
  curation policy -> connections -> custom ontologies, retrying the 5-minute
  ontology cooldown), then empties buckets, drops Iceberg tables, destroys the
  stack, verifies S3/S3 Tables/DynamoDB/Glue/KB/IAM/Context are clean, and
  applies the tracing post-state.
- After teardown, restore Glue catalog discovery to `OPTED_OUT` if Phase 2
  enabled it.
