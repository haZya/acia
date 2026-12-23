"""Unit tests for context_provision helpers and idempotent stage logic (no live AWS)."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from context_provision import (
    AGENT_CONTEXT_NAME,
    CONNECTION_NAMES,
    ONTOLOGY_NAME,
    ContextProvisioner,
    analyze_grounding_proposal,
    build_connection_specs,
    build_s3tables_federated_catalog_input,
    build_s3tables_selectors,
    build_table_arns,
    cleanup_context_resources,
    connection_matches,
    ensure_s3tables_glue_catalog,
    load_ontology_terms,
    mappings_match,
    normalize_ontology_token,
    parse_query_examples,
    parse_s3tables_identity,
    render_query_examples,
    s3tables_table_arn,
    validate_retrieval_instructions,
    verify_context_clean,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ONTOLOGY_PATH = PROJECT_ROOT / "ontology" / "corporate-intelligence.ttl"
QUERY_TEMPLATE = PROJECT_ROOT / "context" / "query_examples.sql"
INSTRUCTIONS_PATH = PROJECT_ROOT / "context" / "retrieval_instructions.md"
ALLOWLIST_PATH = PROJECT_ROOT / "context" / "grounding_allowlist.yaml"

ACCOUNT = "111122223333"
REGION = "us-east-1"
BUCKET = f"corp-intel-poc-tables-{ACCOUNT}-{REGION}"
OUTPUTS = {
    "TableBucketName": BUCKET,
    "TableBucketArn": f"arn:aws:s3tables:{REGION}:{ACCOUNT}:bucket/{BUCKET}",
    "GlueS3TablesCatalogArn": f"arn:aws:glue:{REGION}:{ACCOUNT}:catalog/s3tablescatalog/{BUCKET}",
    "NamespaceName": "corp_intel",
    "GlueConnectionArn": f"arn:aws:glue:{REGION}:{ACCOUNT}:connection/corp-intel-poc-dynamodb",
    "DynamoDbTableArn": f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/corp-intel-poc-corporate-events",
    "KnowledgeBaseArn": f"arn:aws:bedrock:{REGION}:{ACCOUNT}:knowledge-base/KB12345678",
    "ContextKbIngestRoleArn": f"arn:aws:iam::{ACCOUNT}:role/corp-intel-poc-context-kb-ingest-role",
    "ContextGlueIngestRoleArn": f"arn:aws:iam::{ACCOUNT}:role/corp-intel-poc-context-glue-ingest-role",
    "ContextDataAccessRoleArn": f"arn:aws:iam::{ACCOUNT}:role/corp-intel-poc-context-data-role",
}


class FakeGlueCatalogClient:
    def __init__(self):
        self.catalogs: dict[str, dict[str, Any]] = {}

    def get_catalog(self, CatalogId):
        if CatalogId not in self.catalogs:
            raise FakeClientError("EntityNotFoundException")
        return {"Catalog": self.catalogs[CatalogId]}

    def create_catalog(self, Name, CatalogInput):
        if Name in self.catalogs:
            raise FakeClientError("AlreadyExistsException")
        self.catalogs[Name] = {"Name": Name, **CatalogInput}
        return {}


def test_build_s3tables_federated_catalog_input():
    ci = build_s3tables_federated_catalog_input(ACCOUNT, REGION)
    assert ci["FederatedCatalog"] == {
        "Identifier": f"arn:aws:s3tables:{REGION}:{ACCOUNT}:bucket/*",
        "ConnectionName": "aws:s3tables",
    }
    assert ci["CreateDatabaseDefaultPermissions"][0]["Principal"]["DataLakePrincipalIdentifier"] == "IAM_ALLOWED_PRINCIPALS"


def test_ensure_s3tables_glue_catalog_create_and_reuse():
    glue = FakeGlueCatalogClient()
    dry = ensure_s3tables_glue_catalog(glue, account_id=ACCOUNT, region=REGION, apply=False)
    assert dry.get("dry_run") is True and glue.catalogs == {}
    created = ensure_s3tables_glue_catalog(glue, account_id=ACCOUNT, region=REGION, apply=True)
    assert created["created_by_poc"] is True and created["present_before"] is False
    assert "s3tablescatalog" in glue.catalogs
    reused = ensure_s3tables_glue_catalog(glue, account_id=ACCOUNT, region=REGION, apply=True)
    assert reused["created_by_poc"] is False and reused["present_before"] is True


def test_stack_identity_and_table_arns():
    assert parse_s3tables_identity(OUTPUTS) == (ACCOUNT, BUCKET)
    arn = s3tables_table_arn(OUTPUTS, REGION, "financial_facts")
    assert arn == f"arn:aws:glue:{REGION}:{ACCOUNT}:table/s3tablescatalog/{BUCKET}/corp_intel/financial_facts"
    assert set(build_table_arns(OUTPUTS, REGION)) == {"financial_facts", "filings_index", "segment_quarterly"}


def test_build_connection_specs():
    specs = build_connection_specs(OUTPUTS, REGION, s3tables_scope_mode="catalog")
    assert set(specs) == {"s3tables", "dynamodb", "kb"}
    s3 = specs["s3tables"]
    assert s3["name"] == "glue-s3tables-financials"
    assert s3["dataSource"] == {"type": "GLUE_DATA_CATALOG", "location": {"arn": OUTPUTS["GlueS3TablesCatalogArn"]}}
    assert s3["scope"]["selectors"][0]["path"] == [
        {"level": "glueCatalog", "id": OUTPUTS["GlueS3TablesCatalogArn"]},
        {"level": "glueDatabase", "id": "corp_intel"},
    ]
    ddb = specs["dynamodb"]
    assert ddb["name"] == "glue-dynamodb-events"
    assert ddb["dataSource"]["location"]["arn"] == OUTPUTS["GlueConnectionArn"]
    assert ddb["scope"]["selectors"][0]["path"] == [
        {"level": "glueService", "id": "DYNAMODB"},
        {"level": "dynamoDbTable", "id": OUTPUTS["DynamoDbTableArn"]},
    ]
    kb = specs["kb"]
    assert kb["name"] == "kb-corp-docs"
    assert kb["dataSource"] == {"type": "BEDROCK_KNOWLEDGE_BASE", "location": {"arn": OUTPUTS["KnowledgeBaseArn"]}}
    assert "scope" not in kb
    assert s3["accessConfig"]["iamRole"]["roleArn"] == OUTPUTS["ContextDataAccessRoleArn"]
    assert s3["ingestionConfig"]["roleArn"] == OUTPUTS["ContextGlueIngestRoleArn"]
    assert kb["ingestionConfig"]["roleArn"] == OUTPUTS["ContextKbIngestRoleArn"]

    assert build_s3tables_selectors(OUTPUTS["GlueS3TablesCatalogArn"], "corp_intel", "database")[0]["path"] == [
        {"level": "glueDatabase", "id": "corp_intel"}
    ]
    assert build_s3tables_selectors(OUTPUTS["GlueS3TablesCatalogArn"], "corp_intel", "none") == []


def test_connection_matches_normalizes_optional_fields():
    spec = build_connection_specs(OUTPUTS, REGION)["s3tables"]
    existing = {
        "dataSource": copy.deepcopy(spec["dataSource"]),
        "scope": copy.deepcopy(spec["scope"]),
        "accessConfig": copy.deepcopy(spec["accessConfig"]),
        "ingestionConfig": copy.deepcopy(spec["ingestionConfig"]),
    }
    assert connection_matches(existing, spec)
    changed = copy.deepcopy(existing)
    changed["scope"]["selectors"][0]["path"][0]["id"] = "other-bucket"
    assert not connection_matches(changed, spec)
    changed2 = copy.deepcopy(existing)
    changed2["accessConfig"]["iamRole"]["roleArn"] = "arn:aws:iam::111122223333:role/other"
    assert not connection_matches(changed2, spec)
    # KB spec has no scope; service returning no scope field or empty scope matches.
    kb_spec = build_connection_specs(OUTPUTS, REGION)["kb"]
    kb_existing = {
        "dataSource": copy.deepcopy(kb_spec["dataSource"]),
        "accessConfig": copy.deepcopy(kb_spec["accessConfig"]),
        "ingestionConfig": copy.deepcopy(kb_spec["ingestionConfig"]),
    }
    assert connection_matches(kb_existing, kb_spec)
    kb_existing["scope"] = {"selectors": []}
    assert connection_matches(kb_existing, kb_spec)


def test_render_query_examples_and_placeholders():
    template = QUERY_TEMPLATE.read_text(encoding="utf-8")
    arns = build_table_arns(OUTPUTS, REGION)
    rendered, docs = render_query_examples(template, arns)
    assert "{{" not in rendered
    assert len(docs) == 10
    assert len({d["name"] for d in docs}) == 10
    assert all(d["contentType"] == "SQL" for d in docs)
    assert all(isinstance(d["content"], bytes) for d in docs)
    assert all(arns["financial_facts"] in d["content"].decode("utf-8") for d in docs if d["name"] in ("q01_latest_annual_net_sales.sql", "q10_trailing_four_quarter_capex.sql"))
    q05 = next(d for d in docs if d["name"] == "q05_latest_four_quarters_segments.sql")
    assert arns["segment_quarterly"] in q05["content"].decode("utf-8")
    parsed = parse_query_examples(template)
    assert [p["name"] for p in parsed] == [d["name"].removesuffix(".sql") for d in docs]
    assert all(p["question"] for p in parsed)
    with pytest.raises(KeyError):
        render_query_examples(template, {"financial_facts": "x"})


def test_validate_retrieval_instructions():
    text = INSTRUCTIONS_PATH.read_text(encoding="utf-8").strip()
    assert 1 <= validate_retrieval_instructions(text) <= 2048
    with pytest.raises(ValueError):
        validate_retrieval_instructions("")
    with pytest.raises(ValueError):
        validate_retrieval_instructions("x" * 2049)
    with pytest.raises(ValueError):
        validate_retrieval_instructions("Use [CUSTOMER_ID] here")
    with pytest.raises(ValueError):
        validate_retrieval_instructions("Use {REGION} here")
    with pytest.raises(ValueError):
        validate_retrieval_instructions("Do not use <examples> tags")
    with pytest.raises(ValueError):
        validate_retrieval_instructions("Do not use </ Format_Rules > tags")


def test_mapping_normalization_and_match():
    ontology_id = "ont-abc123"
    desired = [
        {"connectionId": "conn-1", "ontologyMappings": [{"ontologyId": f"arn:aws:context:{REGION}::ontology/data"}]},
        {"connectionId": "conn-2", "ontologyMappings": [{"ontologyId": ontology_id}, {"ontologyId": f"arn:aws:context:{REGION}::ontology/enterprise"}, {"ontologyId": f"arn:aws:context:{REGION}::ontology/business-process"}]},
    ]
    existing = [
        {"connectionId": "conn-1", "ontologyMappings": [{"ontologyId": f"arn:aws:context:{REGION}::ontology/data"}]},
        {"connectionId": "conn-2", "ontologyMappings": [{"ontologyId": f"arn:aws:context:{REGION}:111122223333:ontology/{ontology_id}"}, {"ontologyId": f"arn:aws:context:{REGION}::ontology/enterprise"}, {"ontologyId": f"arn:aws:context:{REGION}::ontology/business-process"}]},
    ]
    assert normalize_ontology_token(existing[1]["ontologyMappings"][0]["ontologyId"], ontology_id) == "custom"
    assert mappings_match(existing, desired, ontology_id)
    # Reordering ontology mappings changes semantics (custom first is required).
    reordered = copy.deepcopy(existing)
    reordered[1]["ontologyMappings"] = [reordered[1]["ontologyMappings"][1], reordered[1]["ontologyMappings"][0], reordered[1]["ontologyMappings"][2]]
    assert not mappings_match(reordered, desired, ontology_id)
    # Different connection order is significant.
    assert not mappings_match([existing[1], existing[0]], desired, ontology_id)


def _edge_op(frm: str, to: str, edge_type: str = "MAPPED_TO") -> dict[str, Any]:
    return {"put": {"entity": {"edgeId": {"from": frm, "to": to}}, "properties": {"edgeType": {"stringValue": edge_type}}}}


def test_analyze_grounding_proposal_accepts_and_drops():
    classes, properties = load_ontology_terms(ONTOLOGY_PATH)
    import yaml

    allowlist = yaml.safe_load(ALLOWLIST_PATH.read_text(encoding="utf-8"))
    table_node = "glue-table:corp_intel.segment_quarterly"
    class_node = "ontology-schema:https://example.org/corp-intel#SegmentQuarterlyMetric"
    ops = [
        _edge_op(table_node, class_node),
        _edge_op("glue-column:corp_intel.segment_quarterly.segment", "ontology-schema:https://example.org/corp-intel#segment"),
        _edge_op("glue-column:corp_intel.segment_quarterly.revenue_usd", "ontology-schema:https://example.org/corp-intel#segmentRevenueUsd"),
        _edge_op("glue-column:corp_intel.segment_quarterly.verified_by", "ontology-schema:https://example.org/corp-intel#verifiedBy"),
        # Not allowlisted column
        _edge_op("glue-column:corp_intel.segment_quarterly.notes", "ontology-schema:https://example.org/corp-intel#metricNotesX"),
    ]
    analysis = analyze_grounding_proposal(ops, allowlist, classes, properties)
    assert analysis["table"] == "segment_quarterly"
    assert analysis["suggested_class"] == "SegmentQuarterlyMetric"
    assert analysis["decision"] == "accept_with_drops"
    assert analysis["rejection_reason"] is None
    kept = {(k["column"], k["property"]) for k in analysis["kept_column_links"]}
    assert ("segment", "segment") in kept and ("revenue_usd", "segmentRevenueUsd") in kept and ("verified_by", "verifiedBy") in kept
    dropped = {d["column"]: d["reason"] for d in analysis["dropped_column_links"]}
    assert "notes" in dropped
    # Only the disallowed column link is scheduled for removal; table link stays.
    assert len(analysis["drops"]) == 1
    assert analysis["drops"][0]["put"]["entity"]["edgeId"]["from"].endswith("notes")


def _check(name: str, expected: bool, allowlist: dict[str, Any], classes: set[str], props: set[str]) -> None:
    table_node = {
        "segment_quarterly": "s3Table:arn%3Aaws%3As3tables%3Aus-east-1%3A111122223333%3Abucket%2Fbucket:corp_intel:segment_quarterly",
        "financial_facts": "s3Table:arn%3Aaws%3As3tables%3Aus-east-1%3A111122223333%3Abucket%2Fbucket:corp_intel:financial_facts",
        "filings_index": "s3Table:arn%3Aaws%3As3tables%3Aus-east-1%3A111122223333%3Abucket%2Fbucket:corp_intel:filings_index",
        "corporate_events": "dynamoDbTable:arn%3Aaws%3Adynamodb%3Aus-east-1%3A111122223333%3Atable%2Fcorp-intel-poc-corporate-events",
    }[name]
    class_node = f"iri:https://example.org/corp-intel%23{allowlist['tables'][name]['allowed_classes'][0]}"
    ops = [_edge_op(table_node, class_node)]
    for col, prop in list(allowlist["tables"][name]["columns"].items())[:2]:
        col_node = f"s3TableColumn:s3Table:arn:aws:s3tables:us-east-1:111122223333:bucket:bucket:corp_intel:{name}:{col}"
        ops.append(_edge_op(col_node, f"iri:https://example.org/corp-intel%23{prop}"))
    analysis = analyze_grounding_proposal(ops, allowlist, classes, props)
    assert analysis["table"] == name, (name, analysis["table"])
    assert analysis["suggested_class"] == allowlist["tables"][name]["allowed_classes"][0], analysis["suggested_class"]
    assert analysis["decision"] == "accept", analysis
    assert expected is True


def test_analyze_grounding_proposal_iri_encoded_context_nodes():
    """Live AWS Context grounding proposals use iri: + URL-encoded node ids."""
    classes, properties = load_ontology_terms(ONTOLOGY_PATH)
    import yaml

    allowlist = yaml.safe_load(ALLOWLIST_PATH.read_text(encoding="utf-8"))
    for name in ("segment_quarterly", "financial_facts", "filings_index", "corporate_events"):
        _check(name, True, allowlist, classes, properties)


def test_analyze_grounding_proposal_rejects_wrong_class_or_table():
    classes, properties = load_ontology_terms(ONTOLOGY_PATH)
    import yaml

    allowlist = yaml.safe_load(ALLOWLIST_PATH.read_text(encoding="utf-8"))
    wrong_class = [
        _edge_op("glue-table:corp_intel.segment_quarterly", "ontology-schema:https://example.org/corp-intel#CorporateEvent"),
    ]
    a = analyze_grounding_proposal(wrong_class, allowlist, classes, properties)
    assert a["table"] == "segment_quarterly" and a["suggested_class"] == "CorporateEvent"
    assert a["decision"] == "reject" and a["rejection_reason"] == "class_not_allowed_for_table"

    unknown_table = [
        _edge_op("glue-table:corp_intel.other_table", "ontology-schema:https://example.org/corp-intel#CorporateEvent"),
    ]
    b = analyze_grounding_proposal(unknown_table, allowlist, classes, properties)
    assert b["decision"] == "reject" and b["rejection_reason"] == "table_not_in_allowlist"

    # corporate_events accepts a typed subclass.
    subclass = [
        _edge_op("dynamodb-table:corp_intel.corporate_events", "ontology-schema:https://example.org/corp-intel#AcquisitionEvent"),
    ]
    c = analyze_grounding_proposal(subclass, allowlist, classes, properties)
    assert c["decision"] == "accept"
    assert c["suggested_class"] == "AcquisitionEvent"


def test_analyze_grounding_proposal_column_property_mismatch_and_delete():
    classes, properties = load_ontology_terms(ONTOLOGY_PATH)
    import yaml

    allowlist = yaml.safe_load(ALLOWLIST_PATH.read_text(encoding="utf-8"))
    ops = [
        _edge_op("glue-table:corp_intel.segment_quarterly", "ontology-schema:https://example.org/corp-intel#SegmentQuarterlyMetric"),
        _edge_op("glue-column:corp_intel.segment_quarterly.revenue_usd", "ontology-schema:https://example.org/corp-intel#segment"),
    ]
    a = analyze_grounding_proposal(ops, allowlist, classes, properties)
    assert a["decision"] == "accept_with_drops"
    assert a["dropped_column_links"][0]["reason"] == "column_property_mismatch"
    # A removal (delete) of a table link cannot be edited; reject for manual review.
    removal = [{"delete": {"entity": {"edgeId": {"from": "glue-table:corp_intel.segment_quarterly", "to": "ontology-schema:https://example.org/corp-intel#SegmentQuarterlyMetric"}}, "properties": {"edgeType": {"stringValue": "MAPPED_TO"}}}}]
    b = analyze_grounding_proposal(removal, allowlist, classes, properties)
    assert b["decision"] == "reject"


# ---------------------------------------------------------------------------
# Fake Context client for idempotency tests
# ---------------------------------------------------------------------------


class FakeContextClient:
    def __init__(self):
        self.calls: list[str] = []
        self.ontologies: dict[str, dict[str, Any]] = {}
        self.connections: dict[str, dict[str, Any]] = {}
        self.agent_contexts: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, list[dict[str, Any]]] = {}
        self.policies: dict[str, dict[str, Any]] = {}
        self.policy_associations: set[tuple[str, str]] = set()
        self.instructions_text: str | None = None
        self.change_sets: dict[str, dict[str, Any]] = {}
        self.proposals: list[dict[str, Any]] = []
        self.ops_by_changeset: dict[str, list[dict[str, Any]]] = {}
        self.proposal_details: dict[str, dict[str, Any]] = {}
        self.delete_order: list[str] = []
        self._counter = 0

    def _id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter:04d}"

    # ontology
    def list_ontologies(self, **kw):
        self.calls.append("list_ontologies")
        return {"items": [dict(o, id=i) for i, o in self.ontologies.items()]}

    def create_ontology(self, **kw):
        self.calls.append("create_ontology")
        oid = self._id("ont")
        self.ontologies[oid] = {"name": kw["name"], "arn": f"arn:aws:context:us-east-1:111122223333:ontology/{oid}", "version": "1.0.0", "status": "PUBLISHED", "source": kw["source"], "validationIssues": []}
        return {"id": oid, "arn": self.ontologies[oid]["arn"], "version": "1.0.0", "validationIssues": []}

    def get_ontology(self, ontologyId, **kw):
        self.calls.append("get_ontology")
        if ontologyId not in self.ontologies:
            raise FakeClientError("ResourceNotFoundException")
        return {"id": ontologyId, **self.ontologies[ontologyId]}

    # connections
    def list_connections(self, **kw):
        self.calls.append("list_connections")
        return {"items": [dict(c, id=i) for i, c in self.connections.items()]}

    def get_connection(self, connectionId):
        self.calls.append("get_connection")
        if connectionId not in self.connections:
            raise FakeClientError("ResourceNotFoundException")
        return {"id": connectionId, **self.connections[connectionId]}

    def create_connection(self, **kw):
        self.calls.append("create_connection")
        cid = self._id("conn")
        self.connections[cid] = {k: copy.deepcopy(v) for k, v in kw.items() if k != "tags"} | {"arn": f"arn:aws:context:us-east-1:111122223333:connection/{cid}", "status": "ACTIVE"}
        return {"id": cid, "arn": self.connections[cid]["arn"], "status": "ACTIVE"}

    def update_connection(self, **kw):
        self.calls.append("update_connection")
        cid = kw["connectionId"]
        conn = self.connections[cid]
        for key in ("name", "scope", "accessConfig", "ingestionConfig"):
            if key in kw:
                conn[key] = copy.deepcopy(kw[key])
        return {"id": cid, **conn}

    # agent contexts
    def list_agent_contexts(self, **kw):
        self.calls.append("list_agent_contexts")
        return {"items": [{"id": i, "name": c["name"], "arn": c["arn"], "status": c["status"]} for i, c in self.agent_contexts.items()]}

    def get_agent_context(self, agentContextId):
        self.calls.append("get_agent_context")
        if agentContextId not in self.agent_contexts:
            raise FakeClientError("ResourceNotFoundException")
        return {"id": agentContextId, **self.agent_contexts[agentContextId]}

    def create_agent_context(self, **kw):
        self.calls.append("create_agent_context")
        ac_id = self._id("ac")
        self.agent_contexts[ac_id] = {
            "name": kw["name"],
            "description": kw.get("description", ""),
            "connectionMappings": copy.deepcopy(kw["connectionMappings"]),
            "trustedIdentitySources": copy.deepcopy(kw.get("trustedIdentitySources") or []),
            "status": "ACTIVE",
            "arn": f"arn:aws:context:us-east-1:111122223333:agent-context/{ac_id}",
            "mcpServerUrl": None,
        }
        return {"id": ac_id, "arn": self.agent_contexts[ac_id]["arn"], "status": "ACTIVE"}

    def update_agent_context(self, **kw):
        self.calls.append("update_agent_context")
        ac_id = kw["agentContextId"]
        ac = self.agent_contexts[ac_id]
        if "connectionMappings" in kw:
            ac["connectionMappings"] = copy.deepcopy(kw["connectionMappings"])
        if "trustedIdentitySources" in kw:
            ac["trustedIdentitySources"] = copy.deepcopy(kw["trustedIdentitySources"])
        ac["status"] = "ACTIVE"
        return {"id": ac_id, **ac}

    # tasks
    def list_tasks(self, agentContextId, type=None, **kw):
        self.calls.append("list_tasks")
        items = list(reversed(self.tasks.get(agentContextId, [])))
        if type:
            items = [t for t in items if t.get("type") == type]
        return {"items": [dict(t) for t in items]}

    def start_task(self, **kw):
        self.calls.append("start_task")
        ac_id = kw["agentContextId"]
        ic = kw["inputConfiguration"]
        if "importDataDictionary" in ic:
            ttype = "IMPORT_DATA_DICTIONARY"
        elif "importVerifiedQueries" in ic:
            ttype = "IMPORT_VERIFIED_QUERIES"
        else:
            ttype = "IMPORT_ONTOLOGY"
        tid = self._id("task")
        task = {
            "id": tid,
            "arn": f"arn:aws:context:us-east-1:111122223333:agent-context/{ac_id}/task/{tid}",
            "agentContextId": ac_id,
            "type": ttype,
            "status": "COMPLETED",
            "description": kw.get("description"),
            "statistics": {"numberOfDocumentsAnalyzed": 1, "numberOfChangeSetsCreated": 1, "numberOfChangeSetsAutoApproved": 1},
            "outputs": [],
            "inputConfiguration": {},
        }
        self.tasks.setdefault(ac_id, []).append(task)
        return dict(task)

    def get_task(self, agentContextId, taskId):
        self.calls.append("get_task")
        for t in self.tasks.get(agentContextId, []):
            if t["id"] == taskId:
                return dict(t)
        raise FakeClientError("ResourceNotFoundException")

    # curation proposals / change sets
    def list_curation_proposals(self, agentContextId, status=None, **kw):
        self.calls.append("list_curation_proposals")
        items = [p for p in self.proposals if p.get("agentContextId") == agentContextId and (status is None or p.get("status") == status)]
        return {"items": [dict(p) for p in items]}

    def get_curation_proposal(self, agentContextId, curationProposalId):
        self.calls.append("get_curation_proposal")
        return dict(self.proposal_details[curationProposalId])

    def list_change_set_operations(self, agentContextId, changeSetId, **kw):
        self.calls.append("list_change_set_operations")
        return {"items": copy.deepcopy(self.ops_by_changeset.get(changeSetId, []))}

    def get_change_set(self, agentContextId, changeSetId):
        self.calls.append("get_change_set")
        return dict(self.change_sets[changeSetId])

    def update_change_set(self, agentContextId, changeSetId, changeSetVersion, operationsToRemove, **kw):
        self.calls.append("update_change_set")
        self.change_sets[changeSetId]["changeSetVersion"] += 1
        return dict(self.change_sets[changeSetId])

    def accept_curation_proposal(self, agentContextId, curationProposalId, revisionId, **kw):
        self.calls.append("accept_curation_proposal")
        detail = self.proposal_details[curationProposalId]
        detail["status"] = "APPROVED"
        for p in self.proposals:
            if p["id"] == curationProposalId:
                p["status"] = "APPROVED"
        self.proposals = [p for p in self.proposals if p["id"] != curationProposalId]
        return dict(detail)

    def reject_curation_proposal(self, agentContextId, curationProposalId, revisionId, **kw):
        self.calls.append("reject_curation_proposal")
        detail = self.proposal_details[curationProposalId]
        detail["status"] = "REJECTED"
        self.proposals = [p for p in self.proposals if p["id"] != curationProposalId]
        return dict(detail)

    # curation policies
    def list_curation_policies(self, **kw):
        self.calls.append("list_curation_policies")
        return {"items": [dict(p, id=i) for i, p in self.policies.items()]}

    def get_curation_policy(self, curationPolicyId, **kw):
        self.calls.append("get_curation_policy")
        return {"id": curationPolicyId, **self.policies[curationPolicyId]}

    def create_curation_policy(self, **kw):
        self.calls.append("create_curation_policy")
        pid = self._id("pol")
        self.policies[pid] = {"name": kw["name"], "description": kw.get("description", ""), "policyDocument": kw["policyDocument"], "status": "DRAFT", "revisionId": "rev-1", "lastPublishedVersion": None, "arn": f"arn:aws:context:us-east-1:111122223333:curation-policy/{pid}"}
        return self.get_curation_policy(pid)

    def create_curation_policy_version(self, curationPolicyId, revisionId, **kw):
        self.calls.append("create_curation_policy_version")
        pol = self.policies[curationPolicyId]
        pol["status"] = "ACTIVE"
        pol["lastPublishedVersion"] = "1"
        return self.get_curation_policy(curationPolicyId)

    def associate_curation_policy(self, agentContextId, curationPolicyId):
        self.calls.append("associate_curation_policy")
        self.policy_associations.add((agentContextId, curationPolicyId))
        return {"agentContextId": agentContextId, "curationPolicyId": curationPolicyId}

    # search / instructions
    def search_agent_context(self, agentContextId, query, searchType="SEMANTIC", maxResults=5, filter=None, **kw):
        self.calls.append("search_agent_context")
        if self.instructions_text is not None and "retrieval instruction" in query.lower():
            return {"items": [{"nodeId": "https://ontology.context.aws.dev/retrievalInstruction:default", "entityType": "NODE", "score": 1.0, "properties": {"retrievalInstructionText": {"stringValue": self.instructions_text}}}]}
        # Structured table nodes are visible once the context has been created
        # with the structured connection mappings.
        for ac in self.agent_contexts.values():
            conn_ids = {m["connectionId"] for m in ac.get("connectionMappings", [])}
            if len(conn_ids) >= 2 and any(tok in query.lower() for tok in ("financial_facts", "filings_index", "segment_quarterly", "corporate-events")):
                name = query
                return {"items": [{"nodeId": f"s3Table:{name}", "entityType": "NODE", "score": 1.0, "properties": {"nodeType": {"stringValue": "AWS::CONTEXT::TABLE"}, "name": {"stringValue": name}}}]}
        return {"items": []}

    def create_change_set(self, agentContextId, operations, **kw):
        self.calls.append("create_change_set")
        cs_id = self._id("cs")
        op = operations[0]["update"]
        self.instructions_text = op["properties"]["retrievalInstructionText"]["stringValue"]
        self.change_sets[cs_id] = {"status": "PUBLISHED", "changeSetVersion": 1, "id": cs_id}
        return {"id": cs_id, "status": "PUBLISHED"}

    # teardown
    def delete_agent_context(self, agentContextId):
        self.calls.append("delete_agent_context")
        self.delete_order.append("agent_context")
        if agentContextId not in self.agent_contexts:
            raise FakeClientError("ResourceNotFoundException")
        del self.agent_contexts[agentContextId]
        return {}

    def delete_curation_policy(self, curationPolicyId):
        self.calls.append("delete_curation_policy")
        self.delete_order.append("curation_policy")
        if self.policy_associations:
            raise FakeClientError("ConflictException")
        if curationPolicyId not in self.policies:
            raise FakeClientError("ResourceNotFoundException")
        del self.policies[curationPolicyId]
        return {}

    def disassociate_curation_policy(self, agentContextId, curationPolicyId):
        self.calls.append("disassociate_curation_policy")
        self.policy_associations.discard((agentContextId, curationPolicyId))
        return {}

    def delete_connection(self, connectionId):
        self.calls.append("delete_connection")
        self.delete_order.append("connection")
        if connectionId not in self.connections:
            raise FakeClientError("ResourceNotFoundException")
        if any(connectionId in {m["connectionId"] for m in ac["connectionMappings"]} for ac in self.agent_contexts.values()):
            raise FakeClientError("ConflictException")
        del self.connections[connectionId]
        return {}

    def delete_ontology(self, ontologyId):
        self.calls.append("delete_ontology")
        self.delete_order.append("ontology")
        if ontologyId not in self.ontologies:
            raise FakeClientError("ResourceNotFoundException")
        if any(
            any(ontologyId in str(o["ontologyId"]) for m in ac["connectionMappings"] for o in m["ontologyMappings"])
            for ac in self.agent_contexts.values()
        ):
            raise FakeClientError("ConflictException")
        del self.ontologies[ontologyId]
        return {}


class FakeClientError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": code}}


def _provisioner(client: FakeContextClient, tmp_path: Path, **kw) -> ContextProvisioner:
    return ContextProvisioner(
        client,
        region=REGION,
        outputs=OUTPUTS,
        state_path=tmp_path / "context-state.json",
        ids_path=tmp_path / "context-ids.json",
        grounding_artifact=tmp_path / "grounding_decisions.json",
        proposals_artifact=tmp_path / "grounding_proposals.json",
        apply=True,
        sleep=lambda _: None,
        poll_interval=0.0,
        grounding_timeout=0.0,
        grounding_quiet_rounds=1,
        **kw,
    )


def test_full_stages_and_idempotent_second_run(tmp_path: Path):
    client = FakeContextClient()
    p1 = _provisioner(client, tmp_path)
    onto = p1.stage_ontology()
    assert onto["status"] == "PUBLISHED" and onto["validation_issues"] == []
    assert onto["name"] == ONTOLOGY_NAME
    conns = p1.stage_connections()
    assert {c["status"] for c in conns.values()} == {"ACTIVE"}
    ac = p1.stage_agent_context()
    assert ac["status"] == "ACTIVE"
    # mappings: custom first in KB mapping; Data for Glue connections
    ac_full = client.agent_contexts[ac["id"]]
    assert len(ac_full["connectionMappings"]) == 3
    kb_map = ac_full["connectionMappings"][2]
    assert normalize_ontology_token(kb_map["ontologyMappings"][0]["ontologyId"], onto["id"]) == "custom"
    assert ac_full["connectionMappings"][0]["ontologyMappings"][0]["ontologyId"].endswith("::ontology/data")

    # customization (data dictionary + verified queries)
    custom = p1.stage_customization()
    assert custom["data_dictionary"]["status"] == "COMPLETED"
    assert custom["verified_queries"]["status"] == "COMPLETED"
    assert len(client.tasks[ac["id"]]) == 2

    # instructions direct publish
    inst = p1.stage_instructions()
    assert inst["status"] == "PUBLISHED" and inst["verified"] is True
    assert client.instructions_text == INSTRUCTIONS_PATH.read_text(encoding="utf-8").strip()

    # grounding with one allowed proposal (with drop), one disallowed proposal (reject)
    table_node = "glue-table:corp_intel.segment_quarterly"
    class_node = "ontology-schema:https://example.org/corp-intel#SegmentQuarterlyMetric"
    ops_ok = [
        _edge_op(table_node, class_node),
        _edge_op("glue-column:corp_intel.segment_quarterly.segment", "ontology-schema:https://example.org/corp-intel#segment"),
        _edge_op("glue-column:corp_intel.segment_quarterly.bad_col", "ontology-schema:https://example.org/corp-intel#segment"),
    ]
    client.proposals = [
        {"id": "prop-ok", "agentContextId": ac["id"], "changeSetId": "cs-g1", "revisionId": "r1", "status": "PENDING_REVIEW", "generatedBy": "ONTOLOGY_GROUNDING", "title": "Ground segment_quarterly"},
        {"id": "prop-bad", "agentContextId": ac["id"], "changeSetId": "cs-g2", "revisionId": "r2", "status": "PENDING_REVIEW", "generatedBy": "ONTOLOGY_GROUNDING", "title": "Ground unknown"},
    ]
    client.proposal_details = {
        "prop-ok": dict(client.proposals[0], revisionId="r1", status="PENDING_REVIEW"),
        "prop-bad": dict(client.proposals[1], revisionId="r2", status="PENDING_REVIEW"),
    }
    client.ops_by_changeset = {
        "cs-g1": ops_ok,
        "cs-g2": [_edge_op("glue-table:corp_intel.other", "ontology-schema:https://example.org/corp-intel#CorporateEvent")],
    }
    client.change_sets = {"cs-g1": {"changeSetVersion": 1, "status": "PENDING"}, "cs-g2": {"changeSetVersion": 1, "status": "PENDING"}}
    summary = p1.stage_grounding()
    assert summary["accepted"] == 1 and summary["rejected"] == 1
    assert "update_change_set" in client.calls and "accept_curation_proposal" in client.calls and "reject_curation_proposal" in client.calls
    decisions = json.loads((tmp_path / "grounding_decisions.json").read_text(encoding="utf-8"))["decisions"]
    ok_decision = next(d for d in decisions if d["proposal_id"] == "prop-ok")
    assert ok_decision["decision"] == "accepted_with_drops"
    assert ok_decision["kept_column_links"] == [{"column": "segment", "property": "segment"}]
    assert len(ok_decision["dropped_column_links"]) == 1
    # state/ids files written
    assert (tmp_path / "context-state.json").exists()
    ids = json.loads((tmp_path / "context-ids.json").read_text(encoding="utf-8"))
    assert ids["agent_context_id"] == ac["id"]

    # Second run should reuse instead of creating duplicates.
    counts_before = {k: client.calls.count(k) for k in ("create_ontology", "create_connection", "create_agent_context", "start_task", "create_change_set")}
    p2 = _provisioner(client, tmp_path)
    onto2 = p2.stage_ontology()
    conns2 = p2.stage_connections()
    ac2 = p2.stage_agent_context()
    custom2 = p2.stage_customization()
    inst2 = p2.stage_instructions()
    assert onto2["id"] == onto["id"]
    assert conns2["kb"]["id"] == conns["kb"]["id"]
    assert ac2["id"] == ac["id"]
    assert custom2["data_dictionary"]["id"] == custom["data_dictionary"]["id"]
    assert inst2["status"] == "UNCHANGED"
    counts_after = {k: client.calls.count(k) for k in counts_before}
    assert counts_after == counts_before


def test_optional_curation_policy_holds_and_accepts_instruction_change(tmp_path: Path):
    client = FakeContextClient()
    p = _provisioner(client, tmp_path)
    p.stage_ontology(); p.stage_connections(); p.stage_agent_context()
    policy = p.stage_curation_policy()
    assert policy["status"] == "ACTIVE" and policy["lastPublishedVersion"] == "1"
    ac_id = (p.state["agent_context"])["id"]
    assert (ac_id, policy["id"]) in client.policy_associations
    # Simulate a POLICY holding the instruction change set as PENDING.
    orig_create = client.create_change_set

    def held_create(agentContextId, operations, **kw):
        cs_id = "cs-held"
        text = operations[0]["update"]["properties"]["retrievalInstructionText"]["stringValue"]
        client.change_sets[cs_id] = {"status": "PENDING", "changeSetVersion": 1, "id": cs_id}
        client.pending_instruction_text = text
        client.proposals.append({"id": "prop-instr", "agentContextId": agentContextId, "changeSetId": cs_id, "revisionId": "rev-a", "status": "PENDING_REVIEW", "generatedBy": "DIRECT_MODIFICATION", "title": "Update retrieval instructions"})
        client.proposal_details["prop-instr"] = {"id": "prop-instr", "agentContextId": agentContextId, "changeSetId": cs_id, "revisionId": "rev-a", "status": "PENDING_REVIEW"}
        return {"id": cs_id, "status": "PENDING"}

    client.create_change_set = held_create
    # Wait for proposal acceptance to publish the change set and set the text.
    orig_accept = client.accept_curation_proposal

    def accept(agentContextId, curationProposalId, revisionId, **kw):
        resp = orig_accept(agentContextId, curationProposalId, revisionId)
        client.change_sets["cs-held"]["status"] = "PUBLISHED"
        client.instructions_text = client.pending_instruction_text
        return resp

    client.accept_curation_proposal = accept
    inst = p.stage_instructions()
    assert inst["status"] == "PUBLISHED_AFTER_REVIEW"
    assert inst["held_by_curation_policy"] is True
    assert inst["curation_proposal_id"] == "prop-instr"
    assert inst["verified"] is True
    assert "accept_curation_proposal" in client.calls
    client.create_change_set = orig_create


def test_agent_context_trusted_identity_sources(tmp_path: Path):
    client = FakeContextClient()
    identity_arn = "arn:aws:identitystore::111122223333:identitystore/d-example123"
    p = _provisioner(client, tmp_path, trusted_identity_store_arn=identity_arn)
    p.stage_ontology(); p.stage_connections()
    ac = p.stage_agent_context()
    assert ac["trusted_identity_source_present"] is True
    assert ac["trusted_identity_source_count"] == 1
    stored = client.agent_contexts[ac["id"]]
    assert stored["trustedIdentitySources"] == [{"identityStoreArn": identity_arn}]
    # A second run with the same identity source reuses the Agent Context (no extra update).
    updates_before = client.calls.count("update_agent_context")
    p2 = _provisioner(client, tmp_path, trusted_identity_store_arn=identity_arn)
    ac2 = p2.stage_agent_context()
    assert ac2["id"] == ac["id"]
    assert client.calls.count("update_agent_context") == updates_before
    # Missing trusted identity source on an existing Agent Context triggers one update.
    stored["trustedIdentitySources"] = []
    p3 = _provisioner(client, tmp_path, trusted_identity_store_arn=identity_arn)
    ac3 = p3.stage_agent_context()
    assert ac3["id"] == ac["id"]
    assert client.calls.count("update_agent_context") == updates_before + 1
    assert stored["trustedIdentitySources"] == [{"identityStoreArn": identity_arn}]


def test_run_all_with_no_grounding_proposals(tmp_path: Path):
    client = FakeContextClient()
    p = _provisioner(client, tmp_path)
    out = p.run("all")
    assert out["ontology"]["status"] == "PUBLISHED"
    assert out["agent_context"]["status"] == "ACTIVE"
    assert out["grounding"]["processed_this_run"] == 0
    assert out["instructions"]["status"] == "PUBLISHED"
    assert "curation_policy" not in out


def test_grounding_import_only_then_apply(tmp_path: Path):
    client = FakeContextClient()
    p = _provisioner(client, tmp_path)
    p.stage_ontology(); p.stage_connections(); p.stage_agent_context()
    info = p.stage_grounding_import()
    assert info["type"] == "IMPORT_ONTOLOGY" and info["status"] == "COMPLETED"
    assert client.calls.count("start_task") == 1
    # A second import-only run reuses the completed task without starting another.
    info2 = p.stage_grounding_import()
    assert info2["id"] == info["id"]
    assert client.calls.count("start_task") == 1


def test_grounding_import_treats_already_loaded_conflict_as_success(tmp_path: Path):
    def _raise_ctx_error(code: str, message: str):
        exc = FakeClientError(code)
        exc.args = (message,)
        exc.response["Error"]["Message"] = message
        raise exc

    class AlreadyLoadedClient(FakeContextClient):
        def start_task(self, **kw):
            _raise_ctx_error(
                "ConflictException",
                "Ontology arn:aws:context:us-east-1:111122223333:ontology/ont-1 is already loaded through connection conn-kb",
            )

    client = AlreadyLoadedClient()
    p = _provisioner(client, tmp_path)
    p.stage_ontology(); p.stage_connections(); p.stage_agent_context()
    info = p.stage_grounding_import()
    assert info["status"] == "ALREADY_LOADED"
    assert info["statusReasonCode"] == "LOADED_VIA_CONNECTION"
    assert p.state["tasks"]["ontology_import"]["status"] == "ALREADY_LOADED"


def test_cleanup_context_resources_dependency_order(tmp_path: Path):
    client = FakeContextClient()
    p = _provisioner(client, tmp_path, hold_direct_changes=True)
    p.run("all")
    assert client.agent_contexts and client.connections and client.ontologies and client.policies
    result = cleanup_context_resources(client, state_path=tmp_path / "context-state.json", timeout=1.0, interval=0.0, sleep=lambda _: None)
    assert result["clean"], result
    assert not client.agent_contexts and not client.connections and not client.ontologies and not client.policies
    # Agent context must be deleted before its connections/ontology; policy after disassociation.
    order = client.delete_order
    assert order.index("agent_context") < order.index("connection")
    assert order.index("agent_context") < order.index("ontology")
    assert order.index("curation_policy") < order.index("connection")
    check = verify_context_clean(client)
    assert check["context_clean"] is True
    assert check["context_agent_contexts"] == [] and check["context_connections"] == [] and check["context_ontologies"] == []
