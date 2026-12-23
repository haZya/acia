#!/usr/bin/env python3
"""Provision/update the AWS Context semantic layer for the ACIA PoC (Phase 2).

Default mode is a DRY RUN. Pass --apply only after explicit approval for the
specific Context Create*/Update*/StartTask/Accept*/Reject* calls.

Stages (--stage):
  ontology          Create (or reuse) the custom corporate-intelligence ontology.
  connections       Create/update glue-s3tables-financials, glue-dynamodb-events,
                    and kb-corp-docs connections and wait for ACTIVE.
  agent-context     Create/update Agent Context corp-intel-poc with the three
                    connection mappings and wait for ACTIVE.
  grounding         Ensure the custom ontology is imported (StartTask
                    importOntology if needed), poll curation proposals, accept
                    only allowlisted links (dropping non-allowlisted column
                    links), and reject the rest with recorded reasons.
  customization     StartTask importDataDictionary + importVerifiedQueries.
  instructions      Create/replace retrieval instructions via CreateChangeSet
                    (accepts the held proposal if a direct-modification curation
                    policy is active).
  curation-policy   Optional: create/associate a curation policy that holds
                    DIRECT_MODIFICATION changesets for the review-loop demo.
  status            Print local state summary (no AWS calls).
  all               Run ontology -> connections -> agent-context -> grounding ->
                    customization -> [curation-policy if --hold-direct-changes] ->
                    instructions.

State is persisted in untracked artifacts/context-state.json; a compact copy of
the IDs needed by Phase 3 is written to untracked artifacts/context-ids.json.
Real account IDs, ARNs, and emails are never written to tracked files or printed
to stdout/stderr; boto3 errors are passed through redact_aws_text.

Provisioned via SDK because no public CloudFormation resource types
(AWS::Context::*) or CDK L1/L2 constructs exist as of December 2026;
re-evaluate and migrate to IaC when CFN/CDK support ships.
Docs: automation/IaC status
  https://docs.aws.amazon.com/context/latest/userguide/automation-and-infrastructure.html
API reference (CreateOntology, CreateConnection, CreateAgentContext, StartTask,
curation proposals/change sets, AgenticRetrieveStream, ExecuteSql):
  https://docs.aws.amazon.com/context/latest/APIReference/Welcome.html
Grounding, customization and retrieval-instruction guides:
  https://docs.aws.amazon.com/context/latest/userguide/ontology-grounding-start.html
  https://docs.aws.amazon.com/context/latest/userguide/ontology-grounding-review.html
  https://docs.aws.amazon.com/context/latest/userguide/retrieval-instructions.html
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

import yaml

from aws_state import load_stack_outputs
from common import (
    PROJECT_ROOT,
    load_yaml,
    make_boto3_session,
    redact_aws_text,
    resolve_aws_profile,
    sha256_bytes,
    utc_now,
    write_json,
    write_text,
)
from identity_config import (
    identity_sources_match,
    resolve_identity_store_arn,
    trusted_identity_sources,
    validate_identity_store_arn,
)

ONTOLOGY_PATH = PROJECT_ROOT / "ontology" / "corporate-intelligence.ttl"
CONTEXT_DIR = PROJECT_ROOT / "context"
DATA_DICTIONARY_PATH = CONTEXT_DIR / "data_dictionary.md"
QUERY_EXAMPLES_PATH = CONTEXT_DIR / "query_examples.sql"
RETRIEVAL_INSTRUCTIONS_PATH = CONTEXT_DIR / "retrieval_instructions.md"
GROUNDING_ALLOWLIST_PATH = CONTEXT_DIR / "grounding_allowlist.yaml"

ARTIFACTS_DIR = PROJECT_ROOT / "artifacts"
STATE_PATH = ARTIFACTS_DIR / "context-state.json"
IDS_PATH = ARTIFACTS_DIR / "context-ids.json"
PHASE2_ARTIFACTS = ARTIFACTS_DIR / "phase2"
GROUNDING_ARTIFACT = PHASE2_ARTIFACTS / "grounding_decisions.json"
GROUNDING_PROPOSALS_ARTIFACT = PHASE2_ARTIFACTS / "grounding_proposals.json"
RENDERED_QUERIES_PATH = ARTIFACTS_DIR / "context" / "query_examples.rendered.sql"

ONTOLOGY_NAME = "corp-intel-corporate-intelligence"
ONTOLOGY_DESCRIPTION = (
    "ACIA custom business ontology for Amazon.com, Inc. corporate intelligence: "
    "reportable segments, financial metrics and facts, segment metrics, typed corporate events and documents."
)
AGENT_CONTEXT_NAME = "corp-intel-poc"
AGENT_CONTEXT_DESCRIPTION = (
    "ACIA Agent Context over S3 Tables financials, DynamoDB corporate events and the Managed Knowledge Base "
    "(public documents; restricted documents require end-user identity in Phase 4)."
)
CONNECTION_NAMES = {
    "s3tables": "glue-s3tables-financials",
    "dynamodb": "glue-dynamodb-events",
    "kb": "kb-corp-docs",
}
BUILTIN_ONTOLOGY_ARNS = {
    "data": "arn:aws:context:{region}::ontology/data",
    "enterprise": "arn:aws:context:{region}::ontology/enterprise",
    "business_process": "arn:aws:context:{region}::ontology/business-process",
}
TAGS = {"project": "corp-intel-poc", "env": "poc", "phase": "2"}
CURATION_POLICY_NAME = "corp-intel-hold-direct-modifications"
CURATION_POLICY_DOCUMENT = """forbid (
  principal,
  action == AWS::Context::Action::"PublishChangeSet",
  resource is AWS::Context::ChangeSet
)
when { resource has generatedBy && resource.generatedBy == AWS::Context::Activity::"DIRECT_MODIFICATION" };
"""
RETRIEVAL_NODE_ID = "https://ontology.context.aws.dev/retrievalInstruction:default"
RETRIEVAL_NODE_TYPE = "AWS::CONTEXT::RETRIEVAL_INSTRUCTION"
RETRIEVAL_ID_VALUE = "default"
TABLE_ARN_PLACEHOLDERS = {
    "financial_facts": "{{TABLE_ARN_FINANCIAL_FACTS}}",
    "filings_index": "{{TABLE_ARN_FILINGS_INDEX}}",
    "segment_quarterly": "{{TABLE_ARN_SEGMENT_QUARTERLY}}",
}
S3TABLES_TABLES = ("financial_facts", "filings_index", "segment_quarterly")
S3TABLES_GLUE_CATALOG_NAME = "s3tablescatalog"
RESERVED_INSTRUCTION_TAGS = (
    "strategies",
    "format_rules",
    "examples",
    "definition",
    "id",
    "long_term_memory",
    "space_metadata",
    "user_context",
)
_PLACEHOLDER_RE = re.compile(r"[\[{][A-Z0-9_]+[\]}]")
_RESERVED_TAG_RE = re.compile(
    r"<\s*/?\s*(" + "|".join(RESERVED_INSTRUCTION_TAGS) + r")\s*>", re.IGNORECASE
)

# ---------------------------------------------------------------------------
# Local state helpers
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return utc_now()


def load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state: dict[str, Any], path: Path = STATE_PATH) -> Path:
    state["updated_at"] = now_iso()
    return write_json(path, state)


def save_context_ids(state: dict[str, Any], path: Path = IDS_PATH) -> None:
    """Write the compact ID file consumed by Phase 3 harness config."""
    ids: dict[str, Any] = {
        "region": state.get("region"),
        "agent_context_id": (state.get("agent_context") or {}).get("id"),
        "agent_context_arn": (state.get("agent_context") or {}).get("arn"),
        "agent_context_name": (state.get("agent_context") or {}).get("name", AGENT_CONTEXT_NAME),
        "ontology_id": (state.get("ontology") or {}).get("id"),
        "ontology_arn": (state.get("ontology") or {}).get("arn"),
        "connections": {
            key: {"id": (state.get("connections") or {}).get(key, {}).get("id"), "name": CONNECTION_NAMES[key]}
            for key in CONNECTION_NAMES
        },
        "updated_at": state.get("updated_at") or now_iso(),
    }
    write_json(path, ids)


def err_code(exc: Exception) -> str:
    return getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)


def err_message(exc: Exception) -> str:
    return redact_aws_text(str(exc)[:600])


def is_not_found(exc: Exception) -> bool:
    code = err_code(exc)
    return code in ("ResourceNotFoundException", "NotFoundException", "NoSuchEntity", "ValidationException") and (
        code != "ValidationException" or "not found" in str(exc).lower() or "does not exist" in str(exc).lower()
    )


def _list_all(fn: Callable[..., Any], key: str, **kwargs: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        kw = dict(kwargs)
        if token:
            kw["nextToken"] = token
        resp = fn(**kw)
        items.extend(resp.get(key, []) or [])
        token = resp.get("nextToken")
        if not token:
            break
    return items


def poll_until(
    label: str,
    fn: Callable[[], Any],
    done: Callable[[Any], bool],
    *,
    timeout: float,
    interval: float,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while True:
        last = fn()
        if done(last):
            return last
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{label} did not reach the expected state within {timeout}s")
        sleep(interval)


# ---------------------------------------------------------------------------
# Pure builders/validators (unit tested without AWS)
# ---------------------------------------------------------------------------


def build_s3tables_federated_catalog_input(account_id: str, region: str) -> dict[str, Any]:
    """CatalogInput for the Glue federated s3tablescatalog (IAM access control)."""
    perms = [{"Principal": {"DataLakePrincipalIdentifier": "IAM_ALLOWED_PRINCIPALS"}, "Permissions": ["ALL"]}]
    return {
        "Description": "Federated catalog for S3 Tables",
        "FederatedCatalog": {
            "Identifier": f"arn:aws:s3tables:{region}:{account_id}:bucket/*",
            "ConnectionName": "aws:s3tables",
        },
        "CreateDatabaseDefaultPermissions": perms,
        "CreateTableDefaultPermissions": perms,
    }


def ensure_s3tables_glue_catalog(
    glue_client,
    *,
    account_id: str,
    region: str,
    apply: bool = False,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Ensure S3 Tables are mounted in Glue Data Catalog via s3tablescatalog.

    Context needs tables under the S3 Tables catalog ARN. If the federated catalog
    does not exist, create it with IAM access control (the documented Glue-only
    integration path); no Lake Formation registration role is required.
    """
    def say(msg: str) -> None:
        if log:
            log(redact_aws_text(msg))

    try:
        glue_client.get_catalog(CatalogId=S3TABLES_GLUE_CATALOG_NAME)
        say(f"Glue federated catalog {S3TABLES_GLUE_CATALOG_NAME} already exists")
        return {"catalog_name": S3TABLES_GLUE_CATALOG_NAME, "present_before": True, "created_by_poc": False}
    except Exception as exc:  # noqa: BLE001
        if err_code(exc) not in ("EntityNotFoundException", "ResourceNotFoundException"):
            raise
    if not apply:
        say(f"would create Glue federated catalog {S3TABLES_GLUE_CATALOG_NAME}")
        return {"catalog_name": S3TABLES_GLUE_CATALOG_NAME, "present_before": False, "created_by_poc": False, "dry_run": True}
    glue_client.create_catalog(
        Name=S3TABLES_GLUE_CATALOG_NAME,
        CatalogInput=build_s3tables_federated_catalog_input(account_id, region),
    )
    try:
        glue_client.get_catalog(CatalogId=S3TABLES_GLUE_CATALOG_NAME)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"created Glue catalog {S3TABLES_GLUE_CATALOG_NAME} but could not read it back ({err_code(exc)})") from exc
    say(f"created Glue federated catalog {S3TABLES_GLUE_CATALOG_NAME}")
    return {"catalog_name": S3TABLES_GLUE_CATALOG_NAME, "present_before": False, "created_by_poc": True}


def parse_s3tables_identity(outputs: dict[str, str]) -> tuple[str, str]:
    """Return (account_id, table_bucket_name) from stack outputs without printing them."""
    bucket = outputs.get("TableBucketName", "")
    catalog_arn = outputs.get("GlueS3TablesCatalogArn", "")
    m = re.match(r"^arn:aws:glue:([a-z0-9-]+):(\d{12}):catalog/s3tablescatalog/([^/]+)$", catalog_arn)
    if m:
        return m.group(2), bucket or m.group(3)
    bucket_arn = outputs.get("TableBucketArn", "")
    m2 = re.match(r"^arn:aws:s3tables:([a-z0-9-]+):(\d{12}):bucket/([^/]+)$", bucket_arn)
    if m2:
        return m2.group(2), bucket or m2.group(3)
    raise ValueError("stack outputs missing TableBucketName/GlueS3TablesCatalogArn/TableBucketArn")


def s3tables_table_arn(outputs: dict[str, str], region: str, table: str) -> str:
    account, bucket = parse_s3tables_identity(outputs)
    namespace = outputs.get("NamespaceName", "corp_intel")
    return f"arn:aws:glue:{region}:{account}:table/s3tablescatalog/{bucket}/{namespace}/{table}"


def build_table_arns(outputs: dict[str, str], region: str) -> dict[str, str]:
    return {table: s3tables_table_arn(outputs, region, table) for table in S3TABLES_TABLES}


def parse_query_examples(text: str) -> list[dict[str, str]]:
    """Split context/query_examples.sql into named examples with question + SQL."""
    pattern = re.compile(r"(?m)^-- === example: (?P<name>[a-z0-9_]+)\n(?P<body>.*?)(?=^-- === example: |\Z)", re.S)
    examples: list[dict[str, str]] = []
    for m in pattern.finditer(text):
        body = m.group("body").strip()
        question = ""
        for line in body.splitlines():
            if line.startswith("-- Question:"):
                question = line[len("-- Question:"):].strip()
                break
        examples.append({"name": m.group("name"), "question": question, "body": body})
    return examples


def render_query_examples(template_text: str, table_arns: dict[str, str]) -> tuple[str, list[dict[str, str]]]:
    """Render real table ARNs into the SQL template and return per-example StartTask docs."""
    rendered = template_text
    for table, placeholder in TABLE_ARN_PLACEHOLDERS.items():
        arn = table_arns.get(table)
        if not arn:
            raise KeyError(f"missing rendered table ARN for {table}")
        rendered = rendered.replace('"' + placeholder + '"', '"' + arn + '"')
    # All placeholders must have been replaced.
    leftover = re.findall(r"\{\{[A-Z0-9_]+\}\}", rendered)
    if leftover:
        raise ValueError(f"unresolved placeholders in rendered query examples: {sorted(set(leftover))}")
    docs: list[dict[str, Any]] = []
    for ex in parse_query_examples(rendered):
        if not ex["question"]:
            raise ValueError(f"query example {ex['name']} has no '-- Question:' line")
        docs.append(
            {
                "name": f"{ex['name']}.sql",
                "contentType": "SQL",
                "content": (ex["body"] + "\n").encode("utf-8"),
            }
        )
    if not 1 <= len(docs) <= 10:
        raise ValueError(f"importVerifiedQueries accepts 1-10 documents, got {len(docs)}")
    return rendered, docs


def validate_retrieval_instructions(text: str) -> int:
    """Validate AWS Context retrieval-instruction rules; returns Unicode code point count."""
    stripped = text.strip()
    length = len(stripped)
    if not 1 <= length <= 2048:
        raise ValueError(f"retrieval instructions must be 1-2048 characters, got {length}")
    m = _PLACEHOLDER_RE.search(stripped)
    if m:
        raise ValueError(f"retrieval instructions contain an uppercase bracketed placeholder: {m.group(0)}")
    m2 = _RESERVED_TAG_RE.search(stripped)
    if m2:
        raise ValueError(f"retrieval instructions contain reserved tag: {m2.group(0)}")
    return length


def build_s3tables_selectors(glue_catalog_arn: str, namespace: str, mode: str = "catalog") -> list[dict[str, Any]]:
    """Scope selectors for the S3 Tables catalog connection.

    Context CreateConnection rejects s3TableBucket/s3Namespace selector levels
    (those are mapping pathSegments, not connection scope levels). The accepted
    scoped selector is glueCatalog with the S3 Tables catalog ARN followed by
    glueDatabase for the namespace; fallbacks are database-only and whole catalog.
    """
    if mode == "none":
        return []
    if mode == "catalog":
        return [
            {
                "path": [
                    {"level": "glueCatalog", "id": glue_catalog_arn},
                    {"level": "glueDatabase", "id": namespace},
                ]
            }
        ]
    if mode == "database":
        return [{"path": [{"level": "glueDatabase", "id": namespace}]}]
    raise ValueError(f"unknown s3tables scope mode: {mode}")


def build_connection_specs(outputs: dict[str, str], region: str, *, s3tables_scope_mode: str = "catalog") -> dict[str, dict[str, Any]]:
    """Build CreateConnection/UpdateConnection specifications from stack outputs."""
    require = (
        "TableBucketArn",
        "TableBucketName",
        "GlueS3TablesCatalogArn",
        "GlueConnectionArn",
        "DynamoDbTableArn",
        "KnowledgeBaseArn",
        "ContextKbIngestRoleArn",
        "ContextGlueIngestRoleArn",
        "ContextDataAccessRoleArn",
    )
    missing = [k for k in require if not outputs.get(k)]
    if missing:
        raise KeyError(f"stack outputs missing required keys for Context connections: {missing}")
    namespace = outputs.get("NamespaceName", "corp_intel")
    data_role = outputs["ContextDataAccessRoleArn"]

    s3_selectors = build_s3tables_selectors(
        outputs["GlueS3TablesCatalogArn"], namespace, s3tables_scope_mode
    )
    specs: dict[str, dict[str, Any]] = {}
    specs["s3tables"] = {
        "name": CONNECTION_NAMES["s3tables"],
        "dataSource": {"type": "GLUE_DATA_CATALOG", "location": {"arn": outputs["GlueS3TablesCatalogArn"]}},
        "accessConfig": {"iamRole": {"roleArn": data_role}},
        "ingestionConfig": {"roleArn": outputs["ContextGlueIngestRoleArn"]},
        "tags": TAGS,
    }
    if s3_selectors:
        specs["s3tables"]["scope"] = {"selectors": s3_selectors}
    specs["dynamodb"] = {
        "name": CONNECTION_NAMES["dynamodb"],
        "dataSource": {"type": "GLUE_DATA_CATALOG", "location": {"arn": outputs["GlueConnectionArn"]}},
        "scope": {
            "selectors": [
                {
                    "path": [
                        {"level": "glueService", "id": "DYNAMODB"},
                        {"level": "dynamoDbTable", "id": outputs["DynamoDbTableArn"]},
                    ]
                }
            ]
        },
        "accessConfig": {"iamRole": {"roleArn": data_role}},
        "ingestionConfig": {"roleArn": outputs["ContextGlueIngestRoleArn"]},
        "tags": TAGS,
    }
    specs["kb"] = {
        "name": CONNECTION_NAMES["kb"],
        "dataSource": {"type": "BEDROCK_KNOWLEDGE_BASE", "location": {"arn": outputs["KnowledgeBaseArn"]}},
        "accessConfig": {"iamRole": {"roleArn": data_role}},
        "ingestionConfig": {"roleArn": outputs["ContextKbIngestRoleArn"]},
        "tags": TAGS,
    }
    return specs


def normalized_connection_spec(spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "dataSource": spec.get("dataSource"),
        "scope": spec.get("scope") if spec.get("scope") else None,
        "accessConfig": spec.get("accessConfig"),
        "ingestionConfig": spec.get("ingestionConfig"),
    }


def connection_matches(existing: dict[str, Any], spec: dict[str, Any]) -> bool:
    existing_norm = {
        "dataSource": {
            "type": (existing.get("dataSource") or {}).get("type"),
            "location": {"arn": ((existing.get("dataSource") or {}).get("location") or {}).get("arn")},
        },
        "scope": existing.get("scope") if (existing.get("scope") or {}).get("selectors") else None,
        "accessConfig": {
            "iamRole": {"roleArn": ((existing.get("accessConfig") or {}).get("iamRole") or {}).get("roleArn")}
        }
        if (existing.get("accessConfig") or {}).get("iamRole")
        else None,
        "ingestionConfig": {"roleArn": (existing.get("ingestionConfig") or {}).get("roleArn")}
        if existing.get("ingestionConfig")
        else None,
    }
    # The service may omit empty scope/accessConfig fields on read.
    want = normalized_connection_spec(spec)
    if want.get("scope") is None:
        existing_norm["scope"] = None
    return existing_norm == want


def normalize_ontology_token(token: str, custom_ontology_id: str | None) -> str:
    if custom_ontology_id and (token == custom_ontology_id or token.endswith("/" + custom_ontology_id)):
        return "custom"
    if token.startswith("arn:aws:context:") and ":ontology/" in token:
        return token.rsplit(":ontology/", 1)[-1]
    return token


def mappings_match(existing_mappings: list[dict[str, Any]], desired_mappings: list[dict[str, Any]], custom_ontology_id: str | None) -> bool:
    def norm(mappings: list[dict[str, Any]]) -> list[tuple[str, tuple[str, ...]]]:
        out: list[tuple[str, tuple[str, ...]]] = []
        for m in mappings:
            conn = str(m.get("connectionId", ""))
            if conn.startswith("arn:"):
                conn = conn.rsplit("/", 1)[-1]
            toks = tuple(normalize_ontology_token(str(o.get("ontologyId", "")), custom_ontology_id) for o in m.get("ontologyMappings", []))
            out.append((conn, toks))
        return out

    return norm(existing_mappings) == norm(desired_mappings)


def load_ontology_terms(path: Path = ONTOLOGY_PATH) -> tuple[set[str], set[str]]:
    """Return (class local names, property local names) from the TTL file."""
    from rdflib import Graph, OWL, RDF, RDFS

    g = Graph()
    g.parse(path, format="turtle")
    classes = set()
    for c in set(g.subjects(RDF.type, OWL.Class)) | set(g.subjects(RDF.type, RDFS.Class)):
        classes.add(str(c).rsplit("#", 1)[-1])
    props: set[str] = set()
    for ptype in (OWL.DatatypeProperty, OWL.ObjectProperty, OWL.AnnotationProperty, RDF.Property):
        for p in g.subjects(RDF.type, ptype):
            props.add(str(p).rsplit("#", 1)[-1])
    return classes, props


def flatten_property_value(value: Any) -> Any:
    """Convert a Context AnyValue dict to a Python scalar where possible."""
    if not isinstance(value, dict):
        return value
    for key in ("stringValue", "boolValue", "longValue", "intValue", "doubleValue", "floatValue"):
        if key in value:
            return value[key]
    if "stringListValue" in value:
        return list(value["stringListValue"] or [])
    return value


def flatten_properties(props: dict[str, Any] | None) -> dict[str, Any]:
    return {str(k): flatten_property_value(v) for k, v in (props or {}).items()}


def _extract_term_local(node_id: str) -> str:
    text = unquote(node_id)
    if text.startswith("iri:"):
        text = text[len("iri:"):]
    if "#" in text:
        return text.rsplit("#", 1)[-1]
    return text.rsplit("/", 1)[-1]


def _find_table_in_text(text: str, table_names: list[str]) -> str | None:
    for table in sorted(table_names, key=len, reverse=True):
        if table in text:
            return table
    return None


def _find_column_in_text(text: str, columns: list[str]) -> str | None:
    # Prefer token-boundary matches; longer names first to avoid prefixes.
    for col in sorted(columns, key=len, reverse=True):
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(col)}(?![A-Za-z0-9_])", text):
            return col
    return None


def analyze_grounding_proposal(
    operations: list[dict[str, Any]],
    allowlist: dict[str, Any],
    ontology_classes: set[str],
    ontology_properties: set[str],
) -> dict[str, Any]:
    """Map raw ListChangeSetOperations items to allowlist decisions.

    Grounding proposals contain edge operations (MAPPED_TO links) from a table
    node to a class node and from column nodes to property nodes. Edge endpoints
    are node IDs; ontology term node IDs are parsed for the class/property local
    name. Node operations (if any) are kept untouched.
    """
    table_names = list(allowlist.get("tables", {}).keys())
    result: dict[str, Any] = {
        "table": None,
        "classes_mentioned": [],
        "table_links": [],
        "column_links": [],
        "other_operations": [],
        "table_link": None,
        "suggested_class": None,
        "drops": [],
        "kept_column_links": [],
        "dropped_column_links": [],
        "unknown_links": [],
    }

    def endpoint_term(node_id: str) -> tuple[str | None, str | None]:
        """Return (kind, local) where kind is class/property/None."""
        decoded = unquote(node_id)
        local = _extract_term_local(node_id)
        is_ontology_node = (
            node_id.startswith(("iri:", "ontology-schema:", "ontology:", "https://example.org/corp-intel#", "http://example.org/corp-intel#"))
            or "ontology-schema:" in node_id
            or "ontology-schema:" in decoded
        )
        if is_ontology_node:
            if local in ontology_classes:
                return "class", local
            if local in ontology_properties:
                return "property", local
            return "term", local
        # Tolerate ontology term nodes without a scheme prefix in tests/other formats.
        if local in ontology_classes and "#" in node_id:
            return "class", local
        if local in ontology_properties and "#" in node_id:
            return "property", local
        return None, None

    parsed_ops: list[dict[str, Any]] = []
    for idx, op in enumerate(operations):
        if not isinstance(op, dict) or not op:
            result["other_operations"].append({"index": idx, "reason": "empty operation"})
            continue
        kind = next(iter(op.keys()))
        body = op.get(kind) or {}
        entity = body.get("entity") or {}
        props = flatten_properties(body.get("properties"))
        edge = entity.get("edgeId") if isinstance(entity, dict) else None
        node_id = entity.get("nodeId") if isinstance(entity, dict) else None
        parsed = {"index": idx, "kind": kind, "op": op, "props": props, "edge": edge, "node_id": node_id}
        parsed_ops.append(parsed)

        blob = json.dumps(op, default=str)
        table = _find_table_in_text(blob, table_names)
        if table and result["table"] is None:
            result["table"] = table

        if edge:
            frm = str(edge.get("from", ""))
            to = str(edge.get("to", ""))
            frm_kind, frm_local = endpoint_term(frm)
            to_kind, to_local = endpoint_term(to)
            link = {
                "index": idx,
                "op": op,
                "kind": kind,
                "edge_type": props.get("edgeType"),
                "from": frm,
                "to": to,
                "from_kind": frm_kind,
                "to_kind": to_kind,
                "from_term": frm_local,
                "to_term": to_local,
                "table": table or _find_table_in_text(frm + " " + to, table_names),
            }
            # Determine if this edge is a table->class link or a column->property link.
            if to_kind in ("class", "property", "term"):
                target_kind, target_local, source_node = to_kind, to_local, frm
            elif frm_kind in ("class", "property", "term"):
                target_kind, target_local, source_node = frm_kind, frm_local, to
            else:
                target_kind, target_local, source_node = None, None, to
            if target_kind == "class":
                result["classes_mentioned"].append(target_local)
                result["table_links"].append(link)
            elif target_kind in ("property", "term"):
                link["target_property"] = target_local
                link["source_node"] = source_node
                # Find the column name in the source node ID, then anywhere in the op.
                cols = list((allowlist.get("tables", {}).get(link["table"] or "", {}).get("columns") or {}).keys())
                # Also include all allowlist column names so rejected columns can be named.
                all_cols = sorted({c for t in allowlist.get("tables", {}).values() for c in (t.get("columns") or {})})
                col = _find_column_in_text(source_node, cols or all_cols)
                if col is None and source_node:
                    tail = re.split(r"[./:#]", source_node)[-1].strip()
                    if tail and tail not in ontology_properties:
                        col = tail
                link["column"] = col
                result["column_links"].append(link)
            else:
                result["unknown_links"].append(link)
        else:
            result["other_operations"].append(
                {"index": idx, "kind": kind, "node_id": node_id, "node_type": props.get("nodeType"), "node_name": props.get("nodeName") or props.get("name"), "table": table}
            )

    # Determine the table and class link decision.
    table = result["table"]
    for link in result["table_links"]:
        if link.get("table") and result["table"] is None:
            result["table"] = table = link["table"]
    table = result["table"]
    result["table"] = table
    allowed = allowlist.get("tables", {}).get(table or "", {})
    allowed_classes = set(allowed.get("allowed_classes", []))
    allowed_columns: dict[str, str] = allowed.get("columns", {}) or {}

    # A table link is an edge whose target term is a class; if none was parsed,
    # fall back to the class mentioned in node operations/properties of the proposal.
    class_link = None
    for link in result["table_links"]:
        if link["kind"] in ("put", "update") and (link["to_term"] in ontology_classes or link["from_term"] in ontology_classes):
            class_link = link
            break
    if class_link is None and result["table_links"]:
        class_link = result["table_links"][0]
    if class_link:
        result["table_link"] = class_link
        result["suggested_class"] = class_link.get("to_term") if (class_link.get("to_kind") == "class") else class_link.get("from_term")
        if result["suggested_class"] not in ontology_classes:
            # try whichever endpoint is a class
            for candidate in (class_link.get("to_term"), class_link.get("from_term")):
                if candidate in ontology_classes:
                    result["suggested_class"] = candidate
                    break

    # Decide column links.
    for link in result["column_links"]:
        col = link.get("column")
        prop = link.get("target_property")
        reason: str | None = None
        if not table or table not in allowlist.get("tables", {}):
            reason = "table_not_in_allowlist"
        elif link["kind"] not in ("put", "update"):
            reason = "column_link_dropped"
        elif not col:
            reason = "generic_or_wrong_column"
        elif col not in allowed_columns:
            reason = "generic_or_wrong_column"
        elif allowed_columns.get(col) != prop:
            reason = "column_property_mismatch"
        if reason is None:
            result["kept_column_links"].append({"column": col, "property": prop})
        else:
            result["dropped_column_links"].append({"column": col, "property": prop, "reason": reason})
            result["drops"].append(link["op"])

    # Decide whether the table-level link is allowed.
    rejection_reason: str | None = None
    if not table or table not in allowlist.get("tables", {}):
        rejection_reason = "table_not_in_allowlist"
    elif result["suggested_class"] not in allowed_classes:
        rejection_reason = "class_not_allowed_for_table"
    elif result["table_link"] is None or result["table_link"]["kind"] not in ("put", "update"):
        # If there is no parsed table link operation but a class was allowed, be conservative.
        rejection_reason = "class_not_allowed_for_table"
    elif any(link["kind"] == "delete" for link in result["table_links"]):
        # Removals cannot be dropped; reject the whole proposal for manual review.
        rejection_reason = "class_not_allowed_for_table"
    result["rejection_reason"] = rejection_reason
    result["decision"] = "reject" if rejection_reason else ("accept_with_drops" if result["drops"] else "accept")
    # All column links dropped is still fine: the table-to-class link remains.
    return result


def _redacted_json(obj: Any) -> Any:
    """Recursively scrub ARNs/account IDs/emails for untracked artifacts and logs."""
    if isinstance(obj, str):
        return redact_aws_text(obj)
    if isinstance(obj, list):
        return [_redacted_json(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _redacted_json(v) for k, v in obj.items()}
    return obj


def verify_task_completed(task: dict[str, Any], label: str) -> dict[str, Any]:
    status = task.get("status")
    if status != "COMPLETED":
        reason = task.get("statusReasonCode")
        message = redact_aws_text(str(task.get("statusMessage") or ""))
        raise RuntimeError(f"{label} task ended with status={status} reason={reason} message={message}")
    return task


# ---------------------------------------------------------------------------
# Provisioner
# ---------------------------------------------------------------------------


class ContextProvisioner:
    def __init__(
        self,
        client,
        *,
        region: str,
        outputs: dict[str, str],
        state_path: Path = STATE_PATH,
        ids_path: Path = IDS_PATH,
        grounding_artifact: Path = GROUNDING_ARTIFACT,
        proposals_artifact: Path = GROUNDING_PROPOSALS_ARTIFACT,
        apply: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        poll_interval: float = 8.0,
        grounding_timeout: float = 900.0,
        grounding_quiet_rounds: int = 4,
        task_timeout: float = 600.0,
        connection_timeout: float = 300.0,
        agent_context_timeout: float = 600.0,
        table_ingest_timeout: float = 900.0,
        s3tables_scope_mode: str = "catalog",
        hold_direct_changes: bool = False,
        reload_ontology: bool = False,
        glue_client=None,
        trusted_identity_store_arn: str | None = None,
    ):
        self.client = client
        self.glue_client = glue_client
        self.region = region
        self.outputs = outputs
        self.trusted_identity_store_arn = (
            validate_identity_store_arn(trusted_identity_store_arn) if trusted_identity_store_arn else None
        )
        self.state_path = state_path
        self.ids_path = ids_path
        self.grounding_artifact = grounding_artifact
        self.proposals_artifact = proposals_artifact
        self.apply = apply
        self.sleep = sleep
        self.poll_interval = poll_interval
        self.grounding_timeout = grounding_timeout
        self.grounding_quiet_rounds = grounding_quiet_rounds
        self.task_timeout = task_timeout
        self.connection_timeout = connection_timeout
        self.agent_context_timeout = agent_context_timeout
        self.table_ingest_timeout = table_ingest_timeout
        self.s3tables_scope_mode = s3tables_scope_mode
        self.hold_direct_changes = hold_direct_changes
        self.reload_ontology = reload_ontology
        self.state = load_state(state_path)
        self.state.setdefault("region", region)
        self.state.setdefault("steps", {})
        self._ontology_classes, self._ontology_properties = load_ontology_terms()

    # -- state / logging ----------------------------------------------------
    def _save(self) -> None:
        if self.apply:
            save_state(self.state, self.state_path)
            save_context_ids(self.state, self.ids_path)

    def log(self, stage: str, message: str) -> None:
        print(f"[{stage}] {redact_aws_text(message)}")

    def _record_step(self, name: str, info: dict[str, Any]) -> None:
        self.state.setdefault("steps", {})[name] = {"at": now_iso(), **_redacted_json(info)}
        self._save()

    def _require_apply(self, stage: str, actions: list[str]) -> None:
        if not self.apply:
            self.log(stage, "DRY RUN - would " + "; ".join(actions))
            return

    def _trusted_sources_kwargs(self) -> dict[str, Any]:
        sources = trusted_identity_sources(self.trusted_identity_store_arn)
        return {"trustedIdentitySources": sources} if sources else {}

    # -- stage: ontology ----------------------------------------------------
    def _find_ontology_by_name(self, name: str) -> dict[str, Any] | None:
        for item in _list_all(self.client.list_ontologies, "items", maxResults=100):
            if item.get("name") == name:
                return item
        return None

    def _get_ontology_source(self, ontology_id: str) -> dict[str, Any] | None:
        try:
            return self.client.get_ontology(ontologyId=ontology_id, sourceFormat="TURTLE")
        except Exception as exc:  # noqa: BLE001
            if is_not_found(exc):
                return None
            raise

    def stage_ontology(self) -> dict[str, Any]:
        stage = "ontology"
        source = ONTOLOGY_PATH.read_text(encoding="utf-8")
        digest = sha256_bytes(source.encode("utf-8"))
        existing_state = self.state.get("ontology") or {}

        if not self.apply:
            self.log(stage, f"DRY RUN - validate {ONTOLOGY_PATH.name} ({len(source)} bytes, sha256 {digest[:12]}) and CreateOntology(name={ONTOLOGY_NAME}) if absent/unchanged; persist ontology id/ARN")
            return {"dry_run": True, "sha256": digest}

        # 1. Reuse an ontology already recorded in state if its source matches.
        if existing_state.get("id"):
            got = self._get_ontology_source(existing_state["id"])
            if (
                got
                and got.get("status") == "PUBLISHED"
                and existing_state.get("source_sha256") == digest
                and (not got.get("source") or got.get("source") == source)
            ):
                return self._record_ontology(got, digest)

        # 2. Reuse an ontology with the base name if source matches; otherwise
        # create a new content-addressed name so we never mutate/delete a
        # possibly-mapped ontology in place.
        candidates = [ONTOLOGY_NAME, f"{ONTOLOGY_NAME}-{digest[:8]}"]
        chosen = None
        for name in candidates:
            found = self._find_ontology_by_name(name)
            if not found:
                if chosen is None:
                    chosen = name
                continue
            got = self._get_ontology_source(found["id"])
            if got and got.get("status") == "PUBLISHED" and (got.get("source") or "") == source:
                self.log(stage, f"reused ontology name={got.get('name')} version={got.get('version')}")
                return self._record_ontology(got, digest)
        if chosen is None:
            chosen = f"{ONTOLOGY_NAME}-{digest[:12]}"

        resp = self.client.create_ontology(
            name=chosen,
            description=ONTOLOGY_DESCRIPTION,
            sourceFormat="TURTLE",
            source=source,
            tags=TAGS,
        )
        ontology_id = resp["id"]
        got = self.client.get_ontology(ontologyId=ontology_id, sourceFormat="TURTLE")
        if got.get("status") != "PUBLISHED":
            raise RuntimeError(f"ontology {ontology_id} was created but status is {got.get('status')}")
        issues = resp.get("validationIssues") or got.get("validationIssues") or []
        self.log(
            stage,
            f"created name={chosen} version={got.get('version')} warnings={len(issues)} "
            + (" ".join(str(i.get("code")) for i in issues[:6]) if issues else ""),
        )
        return self._record_ontology(got, digest, validation_issues=issues)

    def _record_ontology(
        self, got: dict[str, Any], digest: str, validation_issues: list[dict[str, Any]] | None = None, *, source_bytes: int | None = None
    ) -> dict[str, Any]:
        issues = validation_issues if validation_issues is not None else (got.get("validationIssues") or [])
        issue_summary = [
            {
                "code": i.get("code"),
                "message": redact_aws_text(str(i.get("message") or ""))[:400],
                "line": i.get("line"),
                "subject": redact_aws_text(str(i.get("subject") or "")),
            }
            for i in issues
        ]
        code_list = [i.get("code") for i in issues]
        self.state["ontology"] = {
            "id": got.get("id"),
            "arn": got.get("arn"),
            "name": got.get("name"),
            "version": got.get("version"),
            "status": got.get("status"),
            "source_sha256": digest,
            "source_bytes": source_bytes if source_bytes is not None else ONTOLOGY_PATH.stat().st_size,
            "validation_issues": issue_summary,
            "recorded_at": now_iso(),
        }
        self._save()
        self._record_step("ontology", {"ok": True, "id": got.get("id"), "reason": "created-or-verified"})
        if any(c in ("SYNTHESIZED_NODE_ID", "SYNTHESIZED_LABEL") for c in code_list):
            self.log("ontology", "WARNING: identity/label validation warnings present; inspect before mapping: " + ",".join(str(c) for c in code_list))
        else:
            self.log("ontology", f"ready name={got.get('name')} version={got.get('version')} warnings={len(issues)}")
        return self.state["ontology"]

    # -- stage: connections -------------------------------------------------
    def _list_connections(self) -> list[dict[str, Any]]:
        return _list_all(self.client.list_connections, "items", maxResults=100)

    def _wait_connection_active(self, connection_id: str) -> dict[str, Any]:
        def get() -> dict[str, Any]:
            return self.client.get_connection(connectionId=connection_id)

        conn = poll_until(
            f"connection {connection_id}",
            get,
            lambda c: c.get("status") in ("ACTIVE", "FAILED"),
            timeout=self.connection_timeout,
            interval=self.poll_interval,
            sleep=self.sleep,
        )
        if conn.get("status") == "FAILED":
            failure = conn.get("failure") or {}
            raise RuntimeError(
                f"connection {connection_id} FAILED code={failure.get('code')} message={redact_aws_text(str(failure.get('message') or ''))[:300]}"
            )
        return conn

    def _ensure_one_connection(self, key: str, spec: dict[str, Any]) -> dict[str, Any]:
        connections = self._list_connections()
        existing = next((c for c in connections if c.get("name") == spec["name"]), None)
        if existing is None:
            created = self.client.create_connection(**{k: v for k, v in spec.items() if v is not None})
            conn_id = created["id"]
            conn = self._wait_connection_active(conn_id)
            self.log("connections", f"created {spec['name']} status={conn.get('status')}")
        else:
            conn_id = existing["id"]
            if existing.get("status") in ("CREATING", "UPDATING"):
                existing = self._wait_connection_active(conn_id)
            if existing.get("status") == "FAILED":
                raise RuntimeError(f"connection {spec['name']} exists in FAILED state; delete it before continuing")
            if connection_matches(existing, spec):
                conn = existing
                self.log("connections", f"reused {spec['name']} status={conn.get('status')}")
            else:
                update_kw: dict[str, Any] = {
                    "connectionId": conn_id,
                    "name": spec["name"],
                    "accessConfig": spec["accessConfig"],
                    "ingestionConfig": spec["ingestionConfig"],
                }
                if spec.get("scope"):
                    update_kw["scope"] = spec["scope"]
                else:
                    # Clear any prior scope by sending an empty selector list.
                    update_kw["scope"] = {"selectors": []}
                self.client.update_connection(**update_kw)
                conn = self._wait_connection_active(conn_id)
                self.log("connections", f"updated {spec['name']} status={conn.get('status')}")
        info = {
            "id": conn.get("id") or conn_id,
            "arn": conn.get("arn"),
            "name": spec["name"],
            "status": conn.get("status"),
            "dataSourceType": (conn.get("dataSource") or {}).get("type"),
            "scope": conn.get("scope"),
            "updated_at": now_iso(),
        }
        self.state.setdefault("connections", {})[key] = info
        return info

    def stage_connections(self) -> dict[str, Any]:
        stage = "connections"
        specs = build_connection_specs(self.outputs, self.region, s3tables_scope_mode=self.s3tables_scope_mode)
        if not self.apply:
            self._require_apply(stage, [
                f"create/update connections {CONNECTION_NAMES['s3tables']}, {CONNECTION_NAMES['dynamodb']}, {CONNECTION_NAMES['kb']} (scope mode {self.s3tables_scope_mode}) and wait ACTIVE"
            ])
            return {"dry_run": True}

        # S3 Tables are exposed to Context through the Glue s3tablescatalog federated
        # catalog. Ensure it exists before creating the Glue catalog connection.
        if self.glue_client is not None:
            account_id, _ = parse_s3tables_identity(self.outputs)
            prev = self.state.get("s3tables_glue_integration") or {}
            info = ensure_s3tables_glue_catalog(
                self.glue_client,
                account_id=account_id,
                region=self.region,
                apply=self.apply,
                log=lambda m: self.log(stage, m),
            )
            info["created_by_poc"] = bool(prev.get("created_by_poc") or info.get("created_by_poc"))
            info["recorded_at"] = now_iso()
            self.state["s3tables_glue_integration"] = info
            self._save()

        # S3 Tables selector fallback: try requested mode, then database-only, then whole catalog.
        modes = [self.s3tables_scope_mode] + [m for m in ("database", "none") if m != self.s3tables_scope_mode]
        last_error: Exception | None = None
        for mode in modes:
            try:
                specs = build_connection_specs(self.outputs, self.region, s3tables_scope_mode=mode)
                info = self._ensure_one_connection("s3tables", specs["s3tables"])
                info["scope_mode"] = mode
                self.state["connections"]["s3tables"] = info
                self._save()
                break
            except Exception as exc:  # noqa: BLE001
                code = err_code(exc)
                if code in ("ValidationException", "ConflictException") and mode != modes[-1]:
                    self.log(stage, f"s3tables scope mode={mode} rejected ({code}): {err_message(exc)}; trying fallback")
                    last_error = exc
                    continue
                raise
        else:  # pragma: no cover - loop always breaks or raises
            raise last_error or RuntimeError("s3tables connection failed")

        self._ensure_one_connection("dynamodb", specs["dynamodb"])
        self._ensure_one_connection("kb", specs["kb"])
        self._save()
        self._record_step("connections", {"ok": True, "names": list(CONNECTION_NAMES.values()), "s3tables_scope_mode": self.state["connections"]["s3tables"].get("scope_mode")})
        return self.state["connections"]

    # -- stage: agent-context ----------------------------------------------
    def _find_agent_context(self, name: str = AGENT_CONTEXT_NAME) -> dict[str, Any] | None:
        for item in _list_all(self.client.list_agent_contexts, "items", maxResults=100):
            if item.get("name") == name:
                return item
        return None

    def _wait_agent_context_active(self, agent_context_id: str) -> dict[str, Any]:
        ac = poll_until(
            f"agent context {agent_context_id}",
            lambda: self.client.get_agent_context(agentContextId=agent_context_id),
            lambda c: c.get("status") in ("ACTIVE", "FAILED"),
            timeout=self.agent_context_timeout,
            interval=self.poll_interval,
            sleep=self.sleep,
        )
        if ac.get("status") == "FAILED":
            raise RuntimeError(f"agent context {agent_context_id} FAILED")
        return ac

    def _resolve_ids_for_agent_context(self) -> dict[str, Any]:
        ontology = self.state.get("ontology") or {}
        if not ontology.get("id"):
            raise RuntimeError("ontology is not provisioned in context-state.json; run --stage ontology first")
        # Discover connections by name if state is missing entries.
        connections = self._list_connections()
        by_name = {c.get("name"): c for c in connections}
        conn_ids: dict[str, str] = {}
        for key, name in CONNECTION_NAMES.items():
            entry = (self.state.get("connections") or {}).get(key) or {}
            conn_id = entry.get("id")
            if not conn_id or name not in by_name:
                found = by_name.get(name)
                if not found:
                    raise RuntimeError(f"connection {name} not found; run --stage connections first")
                conn_id = found["id"]
                self.state.setdefault("connections", {})[key] = {
                    "id": conn_id,
                    "arn": found.get("arn"),
                    "name": name,
                    "status": found.get("status"),
                }
            conn_ids[key] = conn_id
        return {"ontology_id": ontology["id"], "connections": conn_ids}

    def build_mappings(self, ontology_id: str, connection_ids: dict[str, str], *, include_custom: bool = True) -> list[dict[str, Any]]:
        data = BUILTIN_ONTOLOGY_ARNS["data"].format(region=self.region)
        enterprise = BUILTIN_ONTOLOGY_ARNS["enterprise"].format(region=self.region)
        business = BUILTIN_ONTOLOGY_ARNS["business_process"].format(region=self.region)
        kb_ontologies = [{"ontologyId": enterprise}, {"ontologyId": business}]
        if include_custom:
            # Custom ontology first within the KB mapping's ontologies.
            kb_ontologies.insert(0, {"ontologyId": ontology_id})
        return [
            {"connectionId": connection_ids["s3tables"], "ontologyMappings": [{"ontologyId": data}]},
            {"connectionId": connection_ids["dynamodb"], "ontologyMappings": [{"ontologyId": data}]},
            {"connectionId": connection_ids["kb"], "ontologyMappings": kb_ontologies},
        ]

    STRUCTURED_TABLE_TOKENS = (
        "financial_facts",
        "filings_index",
        "segment_quarterly",
        "corp-intel-poc-corporate-events",
    )

    def _tables_ready(self, ac_id: str) -> bool:
        """True when all four structured tables are visible in the Agent Context."""
        for token in self.STRUCTURED_TABLE_TOKENS:
            try:
                resp = self.client.search_agent_context(
                    agentContextId=ac_id, query=token, searchType="KEYWORD", maxResults=20
                )
            except Exception:  # noqa: BLE001
                return False
            found = False
            for item in resp.get("items") or []:
                props = item.get("properties") or {}
                node_type = flatten_property_value(props.get("nodeType"))
                name = str(flatten_property_value(props.get("name")) or "")
                if node_type == "AWS::CONTEXT::TABLE" and token in name.lower():
                    found = True
                    break
            if not found:
                return False
        return True

    def _wait_for_structured_tables(self, ac_id: str, *, timeout: float | None = None) -> bool:
        """Wait for Glue/DynamoDB metadata ingestion before loading the custom ontology.

        Loading the custom ontology triggers grounding. If it is loaded at Agent
        Context creation before structured ingestion finishes, grounding's initial
        run sees no tables; loading it after ingestion guarantees proposals cover
        the catalog tables.
        """
        wait = self.table_ingest_timeout if timeout is None else timeout
        deadline = time.monotonic() + wait
        while True:
            if self._tables_ready(ac_id):
                return True
            if time.monotonic() >= deadline:
                self.log("agent-context", "WARNING: structured table ingestion not confirmed before timeout; continuing")
                return False
            self.sleep(self.poll_interval if self.poll_interval > 0 else 0.05)

    def _reload_ontology_version(self) -> dict[str, Any]:
        """Create a content-addressed ontology copy so mapping it reloads the ontology.

        AWS Context runs grounding when an ontology is loaded. If the custom ontology was
        first mapped before structured tables were visible, reloading a new content-addressed
        copy after table ingestion triggers grounding against the current tables.
        """
        stage = "ontology"
        base_source = ONTOLOGY_PATH.read_text(encoding="utf-8").rstrip()
        previous = self.state.get("ontology") or {}
        marker = f"# grounding reload {previous.get('source_sha256', '')[:12]} {now_iso()}\n"
        source = base_source + "\n" + marker
        digest = sha256_bytes(source.encode("utf-8"))
        name = f"{ONTOLOGY_NAME}-{digest[:8]}"
        found = self._find_ontology_by_name(name)
        if found:
            got = self._get_ontology_source(found["id"])
            if got and got.get("status") == "PUBLISHED" and (got.get("source") or "") == source:
                self.log(stage, f"reused reload ontology name={got.get('name')}")
                return self._record_ontology(got, digest, source_bytes=len(source.encode("utf-8")))
        resp = self.client.create_ontology(
            name=name,
            description=ONTOLOGY_DESCRIPTION,
            sourceFormat="TURTLE",
            source=source,
            tags=TAGS,
        )
        ontology_id = resp["id"]
        got = self.client.get_ontology(ontologyId=ontology_id, sourceFormat="TURTLE")
        if got.get("status") != "PUBLISHED":
            raise RuntimeError(f"reload ontology {ontology_id} was created but status is {got.get('status')}")
        issues = resp.get("validationIssues") or got.get("validationIssues") or []
        self.log(stage, f"created reload ontology name={name} version={got.get('version')} warnings={len(issues)}")
        return self._record_ontology(got, digest, validation_issues=issues, source_bytes=len(source.encode("utf-8")))

    def stage_agent_context(self) -> dict[str, Any]:
        stage = "agent-context"
        if not self.apply:
            self._require_apply(stage, [
                f"create/update Agent Context {AGENT_CONTEXT_NAME}: create with structured mappings + KB[Enterprise,BusinessProcess], wait for tables, then add custom ontology first in KB mapping [custom,Enterprise,BusinessProcess] and wait ACTIVE"
            ])
            return {"dry_run": True}

        if self.reload_ontology:
            self._reload_ontology_version()
        resolved = self._resolve_ids_for_agent_context()
        mappings = self.build_mappings(resolved["ontology_id"], resolved["connections"], include_custom=True)
        bootstrap_mappings = self.build_mappings(resolved["ontology_id"], resolved["connections"], include_custom=False)
        identity_kwargs = self._trusted_sources_kwargs()
        existing = self._find_agent_context()
        if existing is None:
            previous_ac_id = (self.state.get("agent_context") or {}).get("id")
            resp = self.client.create_agent_context(
                name=AGENT_CONTEXT_NAME,
                description=AGENT_CONTEXT_DESCRIPTION,
                connectionMappings=bootstrap_mappings,
                tags=TAGS,
                **identity_kwargs,
            )
            ac_id = resp["id"]
            if previous_ac_id != ac_id:
                # Decisions belong to the previous Agent Context instance; reset stale state.
                self.state["grounding"] = {}
            ac = self._wait_agent_context_active(ac_id)
            self.log(stage, f"created {AGENT_CONTEXT_NAME} (structured + built-in ontologies) status={ac.get('status')}")
            # Wait for structured tables, then add the custom ontology to the KB mapping
            # so grounding is triggered with the tables already ingested.
            tables_ready = self._wait_for_structured_tables(ac_id)
            self.log(stage, f"structured tables ready before custom ontology load: {tables_ready}")
            self.client.update_agent_context(
                agentContextId=ac_id,
                name=AGENT_CONTEXT_NAME,
                description=AGENT_CONTEXT_DESCRIPTION,
                connectionMappings=mappings,
                **identity_kwargs,
            )
            ac = self._wait_agent_context_active(ac_id)
            self.log(stage, f"added custom ontology to KB mapping on {AGENT_CONTEXT_NAME} status={ac.get('status')}")
        else:
            ac_id = existing["id"]
            ac = self.client.get_agent_context(agentContextId=ac_id)
            if ac.get("status") in ("CREATING", "UPDATING"):
                ac = self._wait_agent_context_active(ac_id)
            if ac.get("status") == "FAILED":
                raise RuntimeError(f"agent context {AGENT_CONTEXT_NAME} exists in FAILED state; delete it before continuing")
            identity_ok = (not identity_kwargs) or identity_sources_match(
                ac.get("trustedIdentitySources"), identity_kwargs.get("trustedIdentitySources", [])
            )
            mappings_ok = mappings_match(ac.get("connectionMappings") or [], mappings, resolved["ontology_id"])
            if self.reload_ontology:
                # Remove the custom ontology, then re-add it after tables are present so the
                # service reloads the ontology and runs grounding against the ingested tables.
                self._wait_for_structured_tables(ac_id)
                self.client.update_agent_context(
                    agentContextId=ac_id,
                    name=AGENT_CONTEXT_NAME,
                    description=AGENT_CONTEXT_DESCRIPTION,
                    connectionMappings=bootstrap_mappings,
                    **identity_kwargs,
                )
                self._wait_agent_context_active(ac_id)
                self.client.update_agent_context(
                    agentContextId=ac_id,
                    name=AGENT_CONTEXT_NAME,
                    description=AGENT_CONTEXT_DESCRIPTION,
                    connectionMappings=mappings,
                    **identity_kwargs,
                )
                ac = self._wait_agent_context_active(ac_id)
                self.state["grounding"] = {"agent_context_id": ac_id, "decisions": []}
                self.log(stage, f"reloaded custom ontology mapping on {AGENT_CONTEXT_NAME} status={ac.get('status')}")
            elif mappings_ok and identity_ok:
                self.log(stage, f"reused {AGENT_CONTEXT_NAME} status={ac.get('status')}")
            else:
                # Wait for tables before (re)loading the custom ontology so grounding
                # sees them; then update to the full mapping.
                if not mappings_ok:
                    self._wait_for_structured_tables(ac_id)
                self.client.update_agent_context(
                    agentContextId=ac_id,
                    name=AGENT_CONTEXT_NAME,
                    description=AGENT_CONTEXT_DESCRIPTION,
                    connectionMappings=mappings,
                    **identity_kwargs,
                )
                ac = self._wait_agent_context_active(ac_id)
                what = []
                if not identity_ok:
                    what.append("trusted identity sources")
                if not mappings_ok:
                    what.append("mappings")
                self.log(stage, f"updated {' + '.join(what) or 'agent context'} on {AGENT_CONTEXT_NAME} status={ac.get('status')}")
        trusted_sources = ac.get("trustedIdentitySources") or []
        info = {
            "id": ac.get("id") or ac_id,
            "arn": ac.get("arn"),
            "name": AGENT_CONTEXT_NAME,
            "status": ac.get("status"),
            "mcpServerUrl": ac.get("mcpServerUrl"),
            "trusted_identity_source_count": len(trusted_sources),
            "trusted_identity_source_present": bool(trusted_sources),
            "mappings_summary": {
                key: [normalize_ontology_token(o["ontologyId"], resolved["ontology_id"]) for o in m["ontologyMappings"]]
                for key, m in zip(("s3tables", "dynamodb", "kb"), mappings)
            },
            "connection_ids": resolved["connections"],
            "ontology_id": resolved["ontology_id"],
            "updated_at": now_iso(),
        }
        self.state["agent_context"] = info
        self._save()
        self._record_step(
            "agent_context",
            {
                "ok": True,
                "id": info["id"],
                "status": info["status"],
                "trusted_identity_source_count": info["trusted_identity_source_count"],
            },
        )
        return info

    # -- tasks --------------------------------------------------------------
    def _list_tasks(self, agent_context_id: str, task_type: str) -> list[dict[str, Any]]:
        return _list_all(
            self.client.list_tasks,
            "items",
            agentContextId=agent_context_id,
            type=task_type,
            maxResults=50,
        )

    def _wait_task(self, agent_context_id: str, task_id: str) -> dict[str, Any]:
        return poll_until(
            f"task {task_id}",
            lambda: self.client.get_task(agentContextId=agent_context_id, taskId=task_id),
            lambda t: t.get("status") in ("COMPLETED", "FAILED", "CANCELLED"),
            timeout=self.task_timeout,
            interval=self.poll_interval,
            sleep=self.sleep,
        )

    def _ensure_import_task(
        self,
        *,
        key: str,
        task_type: str,
        description: str,
        input_configuration: dict[str, Any],
        allow_already_imported: bool = False,
    ) -> dict[str, Any]:
        ac_id = (self.state.get("agent_context") or {}).get("id")
        if not ac_id:
            raise RuntimeError("agent context is not provisioned; run --stage agent-context first")
        tasks = self._list_tasks(ac_id, task_type)
        matching = [t for t in tasks if t.get("description") == description]
        if matching:
            newest = matching[0]
            if newest.get("status") == "COMPLETED":
                full = self.client.get_task(agentContextId=ac_id, taskId=newest["id"])
                self.log("tasks", f"reused completed {task_type} task {newest['id']}")
                return self._record_task(key, full)
            if newest.get("status") in ("PENDING", "IN_PROGRESS"):
                full = self._wait_task(ac_id, newest["id"])
                return self._finish_task(key, task_type, full, allow_already_imported)
            # FAILED/CANCELLED: if it was an already-imported ontology, keep the record.
            full = self.client.get_task(agentContextId=ac_id, taskId=newest["id"])
            if allow_already_imported and full.get("statusReasonCode") == "ONTOLOGY_ALREADY_IMPORTED":
                self.log("tasks", f"ontology already imported for {task_type}; reusing task record")
                return self._record_task(key, full)
        try:
            resp = self.client.start_task(
                agentContextId=ac_id,
                description=description,
                inputConfiguration=input_configuration,
                accessControlConfig={"accessControlList": [{"access": "ALLOW", "principalId": "*"}]},
            )
        except Exception as exc:  # noqa: BLE001
            # The custom ontology is already loaded through the KB connection
            # mapping; StartTask importOntology then fails with ConflictException
            # ("already loaded through connection"). Treat that as success and
            # proceed to grounding proposal review.
            if (
                allow_already_imported
                and err_code(exc) == "ConflictException"
                and "already loaded" in str(exc).lower()
            ):
                self.log("tasks", f"{task_type} skipped: ontology already loaded through connection mapping")
                info = {
                    "id": None,
                    "type": task_type,
                    "status": "ALREADY_LOADED",
                    "statusReasonCode": "LOADED_VIA_CONNECTION",
                    "description": description,
                    "statistics": {},
                    "outputs": [],
                    "recorded_at": now_iso(),
                }
                self.state.setdefault("tasks", {})[key] = info
                self._save()
                return info
            raise
        task_id = resp["id"]
        self.log("tasks", f"started {task_type} task {task_id}")
        full = self._wait_task(ac_id, task_id)
        return self._finish_task(key, task_type, full, allow_already_imported)

    def _finish_task(self, key: str, task_type: str, full: dict[str, Any], allow_already_imported: bool) -> dict[str, Any]:
        if full.get("status") == "FAILED" and allow_already_imported and full.get("statusReasonCode") == "ONTOLOGY_ALREADY_IMPORTED":
            self.log("tasks", f"{task_type} task reports ONTOLOGY_ALREADY_IMPORTED; recording and continuing")
            return self._record_task(key, full)
        verify_task_completed(full, task_type)
        self.log("tasks", f"{task_type} task {full.get('id')} COMPLETED stats={full.get('statistics')}")
        return self._record_task(key, full)

    def _record_task(self, key: str, task: dict[str, Any]) -> dict[str, Any]:
        info = {
            "id": task.get("id"),
            "arn": task.get("arn"),
            "type": task.get("type"),
            "status": task.get("status"),
            "statusReasonCode": task.get("statusReasonCode"),
            "statusMessage": redact_aws_text(str(task.get("statusMessage") or ""))[:400],
            "description": task.get("description"),
            "statistics": task.get("statistics"),
            "outputs": _redacted_json(task.get("outputs") or []),
            "recorded_at": now_iso(),
        }
        self.state.setdefault("tasks", {})[key] = info
        self._save()
        return info

    # -- stage: grounding ---------------------------------------------------
    def _ensure_ontology_import(self) -> dict[str, Any]:
        ontology = self.state.get("ontology") or {}
        if not ontology.get("id"):
            raise RuntimeError("ontology is not provisioned; run --stage ontology first")
        digest = str(ontology.get("source_sha256") or "")[:12]
        description = f"ACIA importOntology {ONTOLOGY_NAME} {digest}"
        return self._ensure_import_task(
            key="ontology_import",
            task_type="IMPORT_ONTOLOGY",
            description=description,
            input_configuration={"importOntology": {"ontologies": [{"ontologyId": ontology["id"]}]}},
            allow_already_imported=True,
        )

    def _list_pending_proposals(self, ac_id: str) -> list[dict[str, Any]]:
        return _list_all(
            self.client.list_curation_proposals,
            "items",
            agentContextId=ac_id,
            status="PENDING_REVIEW",
            maxResults=50,
        )

    def _proposal_operations(self, ac_id: str, change_set_id: str) -> list[dict[str, Any]]:
        return _list_all(
            self.client.list_change_set_operations,
            "items",
            agentContextId=ac_id,
            changeSetId=change_set_id,
            maxResults=100,
        )

    def _load_allowlist(self) -> dict[str, Any]:
        data = load_yaml(GROUNDING_ALLOWLIST_PATH)
        if not isinstance(data, dict) or "tables" not in data:
            raise ValueError("invalid grounding allowlist")
        return data

    def _inspect_pending(self, ac_id: str, *, wait_for_any: bool) -> list[dict[str, Any]]:
        deadline = time.monotonic() + (self.grounding_timeout if wait_for_any else 0)
        while True:
            pending = [p for p in self._list_pending_proposals(ac_id) if p.get("generatedBy") == "ONTOLOGY_GROUNDING"]
            if pending or time.monotonic() >= deadline:
                break
            self.sleep(self.poll_interval)
        allowlist = self._load_allowlist()
        details: list[dict[str, Any]] = []
        for proposal in pending:
            detail = self.client.get_curation_proposal(agentContextId=ac_id, curationProposalId=proposal["id"])
            ops = self._proposal_operations(ac_id, detail["changeSetId"])
            analysis = analyze_grounding_proposal(ops, allowlist, self._ontology_classes, self._ontology_properties)
            details.append(
                {
                    "proposal_id": proposal["id"],
                    "change_set_id": detail["changeSetId"],
                    "revision_id": detail["revisionId"],
                    "title": detail.get("title"),
                    "generated_by": detail.get("generatedBy"),
                    "table": analysis["table"],
                    "suggested_class": analysis["suggested_class"],
                    "decision_preview": analysis["decision"],
                    "rejection_reason": analysis["rejection_reason"],
                    "kept_column_links": analysis["kept_column_links"],
                    "dropped_column_links": analysis["dropped_column_links"],
                    "unknown_links": [
                        {k: v for k, v in link.items() if k not in ("op", "from", "to")}
                        | {"from": redact_aws_text(str(link.get("from", ""))), "to": redact_aws_text(str(link.get("to", "")))}
                        for link in analysis["unknown_links"]
                    ],
                    "operations": ops,
                }
            )
        write_json(self.proposals_artifact, _redacted_json({"captured_at": now_iso(), "pending_count": len(details), "proposals": details}))
        return details

    def stage_grounding_import(self) -> dict[str, Any]:
        stage = "grounding"
        if not self.apply:
            self._require_apply(stage, ["ensure custom ontology imported via StartTask importOntology (and wait for the task)"])
            return {"dry_run": True}
        info = self._ensure_ontology_import()
        self._record_step("grounding_import", {"ok": True, "task_id": info.get("id"), "status": info.get("status")})
        self.log(stage, f"import-only: ontology import task status={info.get('status')} reason={info.get('statusReasonCode')}")
        return info

    def stage_grounding(self, *, inspect_only: bool = False) -> dict[str, Any]:
        stage = "grounding"
        ac_id = (self.state.get("agent_context") or {}).get("id")
        if not self.apply:
            self._require_apply(stage, [
                "ensure custom ontology imported (StartTask importOntology if needed), poll ONTOLOGY_GROUNDING proposals, accept allowlisted links (dropping non-allowlisted column links) and reject the rest"
            ])
            return {"dry_run": True}
        if not ac_id:
            raise RuntimeError("agent context is not provisioned; run --stage agent-context first")

        if not inspect_only:
            import_info = self._ensure_ontology_import()
            self.log(stage, f"ontology import task status={import_info.get('status')} reason={import_info.get('statusReasonCode')}")

        if inspect_only:
            details = self._inspect_pending(ac_id, wait_for_any=True)
            self.log(stage, f"inspect-only: pending grounding proposals={len(details)} -> {self.proposals_artifact.name}")
            return {"inspect_only": True, "pending": len(details)}

        allowlist = self._load_allowlist()
        grounding_state = self.state.setdefault("grounding", {})
        if grounding_state.get("agent_context_id") != ac_id:
            # Decisions from a previous Agent Context instance are stale.
            grounding_state.clear()
            grounding_state["agent_context_id"] = ac_id
            self._save()
        decisions = grounding_state.setdefault("decisions", [])
        seen_proposals: set[str] = {str(d.get("proposal_id")) for d in decisions if d.get("proposal_id")}
        processed_this_run = 0
        quiet_rounds = 0
        deadline = time.monotonic() + self.grounding_timeout

        while True:
            pending = self._list_pending_proposals(ac_id)
            grounding_pending = [p for p in pending if p.get("generatedBy") == "ONTOLOGY_GROUNDING" and p.get("id") not in seen_proposals]
            if not grounding_pending:
                quiet_rounds += 1
                if quiet_rounds >= self.grounding_quiet_rounds and (processed_this_run > 0 or decisions):
                    break
                if time.monotonic() >= deadline:
                    break
                self.sleep(self.poll_interval)
                continue
            quiet_rounds = 0
            for item in grounding_pending:
                proposal_id = item["id"]
                seen_proposals.add(proposal_id)
                detail = self.client.get_curation_proposal(agentContextId=ac_id, curationProposalId=proposal_id)
                change_set_id = detail["changeSetId"]
                ops = self._proposal_operations(ac_id, change_set_id)
                analysis = analyze_grounding_proposal(ops, allowlist, self._ontology_classes, self._ontology_properties)
                decision_record: dict[str, Any] = {
                    "proposal_id": proposal_id,
                    "change_set_id": change_set_id,
                    "title": redact_aws_text(str(detail.get("title") or ""))[:200],
                    "generated_by": detail.get("generatedBy"),
                    "table": analysis["table"],
                    "suggested_class": analysis["suggested_class"],
                    "decision": None,
                    "rejection_reason": analysis["rejection_reason"],
                    "kept_table_link": {
                        "from": redact_aws_text(str((analysis["table_link"] or {}).get("from", ""))),
                        "to": redact_aws_text(str((analysis["table_link"] or {}).get("to", ""))),
                        "edge_type": (analysis["table_link"] or {}).get("edge_type"),
                    }
                    if analysis.get("table_link")
                    else None,
                    "kept_column_links": analysis["kept_column_links"],
                    "dropped_column_links": analysis["dropped_column_links"],
                    "unknown_links": [redact_aws_text(json.dumps({k: v for k, v in l.items() if k not in ("op", "from", "to")}, default=str)) for l in analysis["unknown_links"]],
                    "at": now_iso(),
                }
                try:
                    if analysis["decision"] == "reject":
                        resp = self.client.reject_curation_proposal(
                            agentContextId=ac_id,
                            curationProposalId=proposal_id,
                            revisionId=detail["revisionId"],
                        )
                        decision_record["decision"] = "rejected"
                        decision_record["resulting_status"] = resp.get("status")
                        self.log(
                            stage,
                            f"rejected proposal {proposal_id} table={analysis['table']} class={analysis['suggested_class']} reason={analysis['rejection_reason']}",
                        )
                    else:
                        revision_id = detail["revisionId"]
                        if analysis["drops"]:
                            cs = self.client.get_change_set(agentContextId=ac_id, changeSetId=change_set_id)
                            self.client.update_change_set(
                                agentContextId=ac_id,
                                changeSetId=change_set_id,
                                changeSetVersion=cs["changeSetVersion"],
                                operationsToRemove=analysis["drops"],
                                clientToken=str(uuid.uuid4()),
                            )
                            refreshed = self.client.get_curation_proposal(agentContextId=ac_id, curationProposalId=proposal_id)
                            revision_id = refreshed["revisionId"]
                            decision_record["drops_applied"] = len(analysis["drops"])
                        resp = self.client.accept_curation_proposal(
                            agentContextId=ac_id,
                            curationProposalId=proposal_id,
                            revisionId=revision_id,
                        )
                        decision_record["decision"] = "accepted_with_drops" if analysis["drops"] else "accepted"
                        decision_record["resulting_status"] = resp.get("status")
                        self.log(
                            stage,
                            f"{decision_record['decision']} proposal {proposal_id} table={analysis['table']} class={analysis['suggested_class']} "
                            f"kept_columns={len(analysis['kept_column_links'])} dropped_columns={len(analysis['dropped_column_links'])}",
                        )
                except Exception as exc:  # noqa: BLE001
                    decision_record["decision"] = "error"
                    decision_record["error"] = {"code": err_code(exc), "message": err_message(exc)}
                    decisions.append(decision_record)
                    self._save()
                    write_json(self.grounding_artifact, _redacted_json({"updated_at": now_iso(), "decisions": decisions}))
                    raise
                decisions.append(decision_record)
                processed_this_run += 1
                self._save()
                write_json(self.grounding_artifact, _redacted_json({"updated_at": now_iso(), "decisions": decisions}))

        summary = {
            "processed_this_run": processed_this_run,
            "total_decisions": len(decisions),
            "accepted": sum(1 for d in decisions if str(d.get("decision", "")).startswith("accepted")),
            "rejected": sum(1 for d in decisions if d.get("decision") == "rejected"),
            "errors": sum(1 for d in decisions if d.get("decision") == "error"),
        }
        self.state.setdefault("grounding", {})["last_run"] = {"at": now_iso(), **summary}
        self._save()
        write_json(self.grounding_artifact, _redacted_json({"updated_at": now_iso(), "decisions": decisions}))
        self._record_step("grounding", {"ok": True, **summary})
        self.log(stage, f"done processed={processed_this_run} total={len(decisions)} accepted={summary['accepted']} rejected={summary['rejected']}")
        return summary

    # -- stage: customization ----------------------------------------------
    def _input_documents(self, kind: str) -> tuple[str, list[dict[str, Any]], str]:
        if kind == "data_dictionary":
            content = DATA_DICTIONARY_PATH.read_bytes()
            docs = [{"name": DATA_DICTIONARY_PATH.name, "contentType": "MARKDOWN", "content": content}]
            return sha256_bytes(content), docs, "importDataDictionary"
        if kind == "verified_queries":
            table_arns = build_table_arns(self.outputs, self.region)
            template = QUERY_EXAMPLES_PATH.read_text(encoding="utf-8")
            rendered, docs = render_query_examples(template, table_arns)
            write_text(RENDERED_QUERIES_PATH, rendered)
            digest = sha256_bytes(rendered.encode("utf-8"))
            return digest, docs, "importVerifiedQueries"
        raise ValueError(kind)

    def stage_customization(self) -> dict[str, Any]:
        stage = "customization"
        dd_digest, dd_docs, dd_key = self._input_documents("data_dictionary")
        vq_digest, vq_docs, vq_key = self._input_documents("verified_queries")
        if not self.apply:
            self._require_apply(stage, [
                f"StartTask importDataDictionary ({len(dd_docs)} markdown doc sha256 {dd_digest[:12]}) and importVerifiedQueries ({len(vq_docs)} SQL docs sha256 {vq_digest[:12]}), wait COMPLETED"
            ])
            return {"dry_run": True}
        dd = self._ensure_import_task(
            key="data_dictionary",
            task_type="IMPORT_DATA_DICTIONARY",
            description=f"ACIA data_dictionary {dd_digest[:12]}",
            input_configuration={dd_key: {"documents": dd_docs}},
        )
        vq = self._ensure_import_task(
            key="verified_queries",
            task_type="IMPORT_VERIFIED_QUERIES",
            description=f"ACIA verified_queries {vq_digest[:12]}",
            input_configuration={vq_key: {"documents": vq_docs}},
        )
        self._record_step("customization", {"ok": True, "data_dictionary_task": dd.get("id"), "verified_queries_task": vq.get("id")})
        return {"data_dictionary": dd, "verified_queries": vq}

    # -- stage: curation-policy (optional demo) -----------------------------
    def _list_curation_policies(self) -> list[dict[str, Any]]:
        return _list_all(self.client.list_curation_policies, "items", maxResults=100)

    def _ensure_curation_policy(self) -> dict[str, Any]:
        policies = self._list_curation_policies()
        existing = next((p for p in policies if p.get("name") == CURATION_POLICY_NAME), None)
        if existing is None:
            created = self.client.create_curation_policy(
                name=CURATION_POLICY_NAME,
                description="ACIA Phase 2 optional demo policy: hold DIRECT_MODIFICATION changesets for curator review.",
                policyDocument=CURATION_POLICY_DOCUMENT,
                tags=TAGS,
            )
            policy_id = created["id"]
            revision_id = created["revisionId"]
            self.log("curation-policy", f"created {CURATION_POLICY_NAME} status={created.get('status')}")
            published = self.client.create_curation_policy_version(curationPolicyId=policy_id, revisionId=revision_id)
        else:
            policy_id = existing["id"]
            got = self.client.get_curation_policy(curationPolicyId=policy_id)
            if got.get("policyDocument") != CURATION_POLICY_DOCUMENT:
                updated = self.client.update_curation_policy(
                    curationPolicyId=policy_id,
                    revisionId=got["revisionId"],
                    policyDocument=CURATION_POLICY_DOCUMENT,
                    description=got.get("description") or "",
                )
                published = self.client.create_curation_policy_version(curationPolicyId=policy_id, revisionId=updated["revisionId"])
            elif got.get("status") != "ACTIVE" or not got.get("lastPublishedVersion"):
                published = self.client.create_curation_policy_version(curationPolicyId=policy_id, revisionId=got["revisionId"])
            else:
                published = got
            self.log("curation-policy", f"reused {CURATION_POLICY_NAME} status={published.get('status')}")
        ac_id = (self.state.get("agent_context") or {}).get("id")
        if ac_id:
            try:
                self.client.associate_curation_policy(agentContextId=ac_id, curationPolicyId=policy_id)
            except Exception as exc:  # noqa: BLE001
                # Association is idempotent-ish; ignore only if already associated via a conflict validation message.
                if "already" not in str(exc).lower():
                    raise
        info = {
            "id": policy_id,
            "arn": published.get("arn"),
            "name": CURATION_POLICY_NAME,
            "status": published.get("status"),
            "lastPublishedVersion": published.get("lastPublishedVersion"),
            "description": CURATION_POLICY_DOCUMENT,
            "associated_agent_context_id": ac_id,
            "recorded_at": now_iso(),
        }
        self.state["curation_policy"] = info
        self._save()
        return info

    def stage_curation_policy(self) -> dict[str, Any]:
        stage = "curation-policy"
        if not self.apply:
            self._require_apply(stage, [
                f"create/publish/associate optional curation policy {CURATION_POLICY_NAME} holding DIRECT_MODIFICATION changesets"
            ])
            return {"dry_run": True}
        info = self._ensure_curation_policy()
        self._record_step("curation_policy", {"ok": True, "id": info.get("id"), "status": info.get("status")})
        return info

    # -- stage: instructions ------------------------------------------------
    def _read_instructions(self, ac_id: str) -> str | None:
        resp = self.client.search_agent_context(
            agentContextId=ac_id,
            query="retrieval instruction",
            searchType="SEMANTIC",
            maxResults=1,
            filter={"equalTo": {"key": "entityId", "value": {"stringValue": RETRIEVAL_NODE_ID}}},
        )
        items = resp.get("items") or []
        if not items:
            # Fall back to unfiltered search in case the filter key differs.
            resp = self.client.search_agent_context(
                agentContextId=ac_id,
                query="retrieval instruction",
                searchType="SEMANTIC",
                maxResults=5,
            )
            items = [
                i for i in (resp.get("items") or [])
                if i.get("nodeId") == RETRIEVAL_NODE_ID
                or (i.get("properties") or {}).get("retrievalInstructionText")
            ]
        for item in items:
            text = ((item.get("properties") or {}).get("retrievalInstructionText") or {}).get("stringValue")
            if text is not None:
                return text
        return None

    def _wait_instructions_text(self, ac_id: str, expected: str, timeout: float = 120.0) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            current = self._read_instructions(ac_id)
            if current == expected:
                return True
            if time.monotonic() >= deadline:
                return False
            self.sleep(self.poll_interval)

    def stage_instructions(self) -> dict[str, Any]:
        stage = "instructions"
        text = RETRIEVAL_INSTRUCTIONS_PATH.read_text(encoding="utf-8").strip()
        length = validate_retrieval_instructions(text)
        digest = sha256_bytes(text.encode("utf-8"))
        if not self.apply:
            self._require_apply(stage, [
                f"CreateChangeSet update of retrieval instruction node https://ontology.context.aws.dev/retrievalInstruction:default ({length} chars, sha256 {digest[:12]})"
            ])
            return {"dry_run": True}
        ac_id = (self.state.get("agent_context") or {}).get("id")
        if not ac_id:
            raise RuntimeError("agent context is not provisioned; run --stage agent-context first")

        current = self._read_instructions(ac_id)
        if current == text:
            info = {
                "change_set_id": (self.state.get("instructions") or {}).get("change_set_id"),
                "status": "UNCHANGED",
                "sha256": digest,
                "length": length,
                "verified_at": now_iso(),
            }
            self.state["instructions"] = info
            self._save()
            self.log(stage, f"reused current instructions ({length} chars)")
            return info

        resp = self.client.create_change_set(
            agentContextId=ac_id,
            clientToken=str(uuid.uuid4()),
            operations=[
                {
                    "update": {
                        "entity": {"nodeId": RETRIEVAL_NODE_ID},
                        "properties": {
                            "nodeType": {"stringValue": RETRIEVAL_NODE_TYPE},
                            "retrievalInstructionId": {"stringValue": RETRIEVAL_ID_VALUE},
                            "retrievalInstructionText": {"stringValue": text},
                        },
                    }
                }
            ],
        )
        change_set_id = resp["id"]
        status = resp.get("status")
        decision: dict[str, Any] = {
            "change_set_id": change_set_id,
            "status": status,
            "sha256": digest,
            "length": length,
            "updated_at": now_iso(),
        }
        if status == "PENDING":
            # Held by a curation policy (optional demo): accept its proposal.
            proposal = None
            deadline = time.monotonic() + 120
            while proposal is None:
                pending = self._list_pending_proposals(ac_id)
                proposal = next((p for p in pending if p.get("changeSetId") == change_set_id), None)
                if proposal is not None or time.monotonic() >= deadline:
                    break
                self.sleep(self.poll_interval)
            if proposal is None:
                raise RuntimeError(f"instruction change set {change_set_id} is PENDING but no curation proposal was found")
            detail = self.client.get_curation_proposal(agentContextId=ac_id, curationProposalId=proposal["id"])
            accepted = self.client.accept_curation_proposal(
                agentContextId=ac_id,
                curationProposalId=proposal["id"],
                revisionId=detail["revisionId"],
            )
            decision.update(
                {
                    "held_by_curation_policy": True,
                    "curation_proposal_id": proposal["id"],
                    "proposal_status": accepted.get("status"),
                }
            )
            final = poll_until(
                f"change set {change_set_id}",
                lambda: self.client.get_change_set(agentContextId=ac_id, changeSetId=change_set_id),
                lambda cs: cs.get("status") in ("PUBLISHED", "FAILED", "SUPPRESSED"),
                timeout=120,
                interval=self.poll_interval,
                sleep=self.sleep,
            )
            if final.get("status") != "PUBLISHED":
                raise RuntimeError(f"instruction change set {change_set_id} ended {final.get('status')}")
            decision["status"] = "PUBLISHED_AFTER_REVIEW"
            self.log(stage, f"held change set accepted via proposal {proposal['id']} and published")
        elif status != "PUBLISHED":
            raise RuntimeError(f"instruction change set {change_set_id} returned unexpected status {status}")
        else:
            self.log(stage, f"published retrieval instructions ({length} chars) changeSet={change_set_id}")

        verified = self._wait_instructions_text(ac_id, text, timeout=120.0)
        decision["verified"] = verified
        self.state["instructions"] = decision
        self._save()
        self._record_step("instructions", {"ok": True, **{k: v for k, v in decision.items() if k != "sha256"}})
        if not verified:
            self.log(stage, "WARNING: instruction text not yet visible via SearchAgentContext after wait (search may lag)")
        return decision

    # -- orchestrator -------------------------------------------------------
    def run(self, stage: str) -> dict[str, Any]:
        if stage == "ontology":
            return self.stage_ontology()
        if stage == "connections":
            return self.stage_connections()
        if stage == "agent-context":
            return self.stage_agent_context()
        if stage == "grounding":
            return self.stage_grounding()
        if stage == "customization":
            return self.stage_customization()
        if stage == "curation-policy":
            return self.stage_curation_policy()
        if stage == "instructions":
            return self.stage_instructions()
        if stage == "status":
            return self.state
        if stage == "all":
            out = {
                "ontology": self.stage_ontology(),
                "connections": self.stage_connections(),
                "agent_context": self.stage_agent_context(),
                "grounding": self.stage_grounding(),
                "customization": self.stage_customization(),
            }
            if self.hold_direct_changes:
                out["curation_policy"] = self.stage_curation_policy()
            out["instructions"] = self.stage_instructions()
            return out
        raise ValueError(f"unknown stage {stage}")


# ---------------------------------------------------------------------------
# Teardown helpers (reused by scripts/teardown.py)
# ---------------------------------------------------------------------------


def _wait_gone(label: str, fn: Callable[[], Any], timeout: float, interval: float = 5.0, sleep: Callable[[float], None] = time.sleep) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            if is_not_found(exc):
                return True
            code = err_code(exc)
            if code in ("ResourceNotFoundException", "NotFoundException"):
                return True
        if time.monotonic() >= deadline:
            return False
        sleep(interval)


def _delete_ignore_not_found(fn: Callable[[], Any]) -> str:
    try:
        fn()
        return "deleted"
    except Exception as exc:  # noqa: BLE001
        if is_not_found(exc):
            return "already-absent"
        return f"error:{err_code(exc)}"


def cleanup_context_resources(
    client,
    *,
    state_path: Path = STATE_PATH,
    timeout: float = 420.0,
    interval: float = 8.0,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Delete ACIA-owned Context resources in dependency order.

    Order: agent contexts -> curation policies (after disassociate) -> connections
    -> custom ontologies. Deletion can be asynchronous; ontology deletion can
    return ConflictException for up to 5 minutes after an Agent Context mapped it,
    so retry until timeout.
    """
    def say(msg: str) -> None:
        if log:
            log(redact_aws_text(msg))

    state = load_state(state_path)
    result: dict[str, Any] = {"steps": {}, "errors": {}}

    def safe(label: str, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            result["errors"][label] = err_code(exc)
            return None

    # 1. Agent contexts: ours by name or recorded id.
    contexts = safe("list_agent_contexts", lambda: _list_all(client.list_agent_contexts, "items", maxResults=100)) or []
    ac_ids = {
        c["id"]
        for c in contexts
        if c.get("name") == AGENT_CONTEXT_NAME or c.get("name", "").startswith("corp-intel-")
    }
    recorded_ac = (state.get("agent_context") or {}).get("id")
    if recorded_ac:
        ac_ids.add(recorded_ac)
    for ac_id in sorted(ac_ids):
        delete_result = _delete_ignore_not_found(lambda ac_id=ac_id: client.delete_agent_context(agentContextId=ac_id))
        gone = _wait_gone("agent-context", lambda ac_id=ac_id: client.get_agent_context(agentContextId=ac_id), timeout, interval, sleep) if delete_result == "deleted" else True
        result["steps"][f"agent_context:{ac_id}"] = {"delete": delete_result, "gone": gone}
        say(f"agent context {ac_id}: {delete_result}, gone={gone}")

    # 2. Curation policies owned by the PoC.
    policies = safe("list_curation_policies", lambda: _list_all(client.list_curation_policies, "items", maxResults=100)) or []
    policy_ids = {p["id"] for p in policies if p.get("name") == CURATION_POLICY_NAME or str(p.get("name", "")).startswith("corp-intel-")}
    recorded_policy = (state.get("curation_policy") or {}).get("id")
    if recorded_policy:
        policy_ids.add(recorded_policy)
    for pid in sorted(policy_ids):
        for ac_id in sorted(ac_ids):
            _delete_ignore_not_found(lambda ac_id=ac_id, pid=pid: client.disassociate_curation_policy(agentContextId=ac_id, curationPolicyId=pid))
        delete_result = _delete_ignore_not_found(lambda pid=pid: client.delete_curation_policy(curationPolicyId=pid))
        result["steps"][f"curation_policy:{pid}"] = {"delete": delete_result}
        say(f"curation policy {pid}: {delete_result}")

    # 3. Connections: ours by name or recorded id.
    connections = safe("list_connections", lambda: _list_all(client.list_connections, "items", maxResults=100)) or []
    our_names = set(CONNECTION_NAMES.values())
    conn_ids = {c["id"] for c in connections if c.get("name") in our_names}
    for key in CONNECTION_NAMES:
        recorded_conn = ((state.get("connections") or {}).get(key) or {}).get("id")
        if recorded_conn:
            conn_ids.add(recorded_conn)
    for cid in sorted(conn_ids):
        delete_result = _delete_ignore_not_found(lambda cid=cid: client.delete_connection(connectionId=cid))
        gone = _wait_gone("connection", lambda cid=cid: client.get_connection(connectionId=cid), timeout, interval, sleep) if delete_result == "deleted" else True
        result["steps"][f"connection:{cid}"] = {"delete": delete_result, "gone": gone}
        say(f"connection {cid}: {delete_result}, gone={gone}")

    # 4. Custom ontologies: names starting with corp-intel- (never built-ins).
    ontologies = safe("list_ontologies", lambda: _list_all(client.list_ontologies, "items", maxResults=100)) or []
    ontology_ids = {
        o["id"]
        for o in ontologies
        if str(o.get("name", "")).startswith("corp-intel-")
    }
    recorded_ont = (state.get("ontology") or {}).get("id")
    if recorded_ont:
        ontology_ids.add(recorded_ont)
    deadline = time.monotonic() + timeout
    for oid in sorted(ontology_ids):
        deleted = False
        last_code = None
        while True:
            try:
                client.delete_ontology(ontologyId=oid)
                deleted = True
                break
            except Exception as exc:  # noqa: BLE001
                code = err_code(exc)
                last_code = code
                if is_not_found(exc):
                    deleted = True
                    break
                if code == "ConflictException" and time.monotonic() < deadline:
                    # Likely the 5-minute recent-mapping cooldown; wait and retry.
                    sleep(min(20.0, max(1.0, deadline - time.monotonic())))
                    continue
                break
        gone = _wait_gone("ontology", lambda oid=oid: client.get_ontology(ontologyId=oid), timeout, interval, sleep) if deleted else False
        result["steps"][f"ontology:{oid}"] = {"delete": "deleted" if deleted else f"error:{last_code}", "gone": gone}
        say(f"ontology {oid}: deleted={deleted}, gone={gone}")
        if not deleted:
            result["errors"][f"ontology:{oid}"] = last_code or "delete-failed"

    result["clean"] = not result["errors"] and all(
        v.get("gone", True) for v in result["steps"].values() if isinstance(v, dict)
    )
    return result


def verify_context_clean(client) -> dict[str, Any]:
    """List any ACIA-owned Context resources still present (for teardown verification)."""
    errors: dict[str, str] = {}

    def safe(label: str, fn: Callable[[], Any], default: Any) -> Any:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            errors[label] = err_code(exc)
            return default

    contexts = safe("context_agent_contexts", lambda: _list_all(client.list_agent_contexts, "items", maxResults=100), [])
    connections = safe("context_connections", lambda: _list_all(client.list_connections, "items", maxResults=100), [])
    ontologies = safe("context_ontologies", lambda: _list_all(client.list_ontologies, "items", maxResults=100), [])
    policies = safe("context_curation_policies", lambda: _list_all(client.list_curation_policies, "items", maxResults=100), [])
    our_names = set(CONNECTION_NAMES.values())
    remaining_contexts = [c.get("name") for c in contexts if c.get("name") == AGENT_CONTEXT_NAME or str(c.get("name", "")).startswith("corp-intel-")]
    remaining_connections = [c.get("name") for c in connections if c.get("name") in our_names]
    remaining_ontologies = [o.get("name") for o in ontologies if str(o.get("name", "")).startswith("corp-intel-")]
    remaining_policies = [p.get("name") for p in policies if p.get("name") == CURATION_POLICY_NAME or str(p.get("name", "")).startswith("corp-intel-")]
    return {
        "context_agent_contexts": remaining_contexts,
        "context_connections": remaining_connections,
        "context_ontologies": remaining_ontologies,
        "context_curation_policies": remaining_policies,
        "context_verification_errors": errors,
        "context_clean": not any([remaining_contexts, remaining_connections, remaining_ontologies, remaining_policies]),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def make_context_client(region: str, profile: str | None):
    from botocore.config import Config

    session = make_boto3_session(region, profile)
    client = session.client(
        "context",
        config=Config(read_timeout=220, connect_timeout=10, retries={"max_attempts": 3, "mode": "standard"}),
    )
    return session, client


def _print_status(state: dict[str, Any]) -> None:
    summary = {
        "region": state.get("region"),
        "updated_at": state.get("updated_at"),
        "ontology": {k: (state.get("ontology") or {}).get(k) for k in ("id", "name", "version", "status", "source_sha256")},
        "connections": {
            k: {kk: v.get(kk) for kk in ("id", "name", "status", "scope_mode")}
            for k, v in (state.get("connections") or {}).items()
        },
        "agent_context": {
            k: (state.get("agent_context") or {}).get(k)
            for k in ("id", "name", "status", "trusted_identity_source_count", "trusted_identity_source_present")
        },
        "tasks": {
            k: {kk: v.get(kk) for kk in ("id", "type", "status", "statusReasonCode")}
            for k, v in (state.get("tasks") or {}).items()
        },
        "grounding": (state.get("grounding") or {}).get("last_run"),
        "instructions": {k: (state.get("instructions") or {}).get(k) for k in ("status", "change_set_id", "verified", "sha256")},
        "curation_policy": {k: (state.get("curation_policy") or {}).get(k) for k in ("id", "name", "status", "lastPublishedVersion")},
    }
    print(redact_aws_text(json.dumps(summary, indent=2, default=str)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provision/update the ACIA AWS Context semantic layer (Phase 2)")
    parser.add_argument("--apply", action="store_true", help="actually mutate AWS (default: dry run, no AWS calls)")
    parser.add_argument("--dry-run", action="store_true", help="explicit dry run (default)")
    parser.add_argument(
        "--stage",
        default="all",
        choices=["all", "ontology", "connections", "agent-context", "grounding", "customization", "curation-policy", "instructions", "status"],
    )
    parser.add_argument("--inspect-only", action="store_true", help="grounding stage: only list/dump pending proposals (read-only)")
    parser.add_argument("--import-only", action="store_true", help="grounding stage: only ensure the ontology import task and return before reviewing proposals")
    parser.add_argument("--hold-direct-changes", action="store_true", help="optional demo: associate the direct-modification curation policy before instructions")
    parser.add_argument("--reload-ontology", action="store_true", help="agent-context stage: toggle the custom ontology mapping to reload it and trigger grounding")
    parser.add_argument("--table-ingest-timeout", type=float, default=900.0, help="seconds to wait for structured table metadata before loading custom ontology")
    parser.add_argument("--s3tables-scope", default="catalog", choices=["catalog", "database", "none"], help="S3 Tables connection scope mode (with automatic fallback)")
    parser.add_argument("--identity-store-arn", default=None, help="override trusted IAM Identity Center identity store ARN (otherwise env/local config or read-only discovery)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--grounding-timeout", type=float, default=900.0)
    parser.add_argument("--grounding-quiet-rounds", type=int, default=4)
    parser.add_argument("--grounding-poll", type=float, default=15.0)
    parser.add_argument("--state-path", default=str(STATE_PATH))
    parser.add_argument("--outputs-path", default=None, help="stack outputs JSON (default: artifacts/stack-outputs.json)")
    args = parser.parse_args(argv)

    state_path = Path(args.state_path)
    if args.stage == "status":
        _print_status(load_state(state_path))
        return 0

    apply = bool(args.apply and not args.dry_run)
    if apply:
        resolved_profile = resolve_aws_profile(args.profile)
        if resolved_profile:
            os.environ["AWS_PROFILE"] = resolved_profile
        os.environ["AWS_REGION"] = args.region
        os.environ["AWS_DEFAULT_REGION"] = args.region

    try:
        if args.outputs_path:
            from aws_state import load_stack_outputs as _load

            outputs = _load(Path(args.outputs_path))
        else:
            outputs = load_stack_outputs()
    except FileNotFoundError:
        if apply:
            print("context_provision: missing artifacts/stack-outputs.json; deploy the Phase 1 stack and export outputs first", file=sys.stderr)
            return 2
        outputs = {}

    if not apply:
        # Dry run never requires live credentials; connection specs show what would be created.
        if outputs:
            try:
                specs = build_connection_specs(outputs, args.region, s3tables_scope_mode=args.s3tables_scope)
                names = [s["name"] for s in specs.values()]
            except KeyError:
                names = list(CONNECTION_NAMES.values())
        else:
            print("context_provision: DRY RUN without artifacts/stack-outputs.json; showing generic plan")
            names = list(CONNECTION_NAMES.values())
        print("context_provision: DRY RUN - no AWS calls performed.")
        print(f"  stage: {args.stage}; connections: {', '.join(names)}")
        print("  steps: ontology -> connections -> agent-context -> grounding -> customization -> [curation-policy] -> instructions")
        if args.stage in ("agent-context", "all"):
            offline_arn = args.identity_store_arn or resolve_identity_store_arn(
                region=args.region, profile=args.profile, offline=True
            )
            print(
                "  trusted identity sources: "
                + ("configured (value hidden)" if offline_arn else "auto-discover via sso-admin ListInstances at --apply (if available)")
            )
        print("  validation (local): ontology TTL, retrieval instructions length/rules, query examples render; run pytest + scripts/context_provision.py --apply after approval")
        return 0

    if args.stage in ("grounding", "customization", "instructions") or args.stage == "all":
        # local validation before any AWS mutation
        if args.stage in ("instructions", "all"):
            validate_retrieval_instructions(RETRIEVAL_INSTRUCTIONS_PATH.read_text(encoding="utf-8").strip())

    _, client = make_context_client(args.region, args.profile)
    glue_client = None
    if args.stage in ("connections", "all"):
        glue_client = make_boto3_session(args.region, args.profile).client("glue")
    trusted_identity_store_arn = None
    if args.stage in ("agent-context", "all"):
        if args.identity_store_arn:
            trusted_identity_store_arn = validate_identity_store_arn(args.identity_store_arn)
        else:
            trusted_identity_store_arn = resolve_identity_store_arn(
                region=args.region, profile=args.profile, required=False
            )
        if trusted_identity_store_arn:
            print("Context trusted identity source configured (identity store ARN hidden).")
        else:
            print(
                "WARNING: no IAM Identity Center identity store ARN resolved; Agent Context will trust "
                "same-account identity sources only (set ACIA_IDENTITY_STORE_ARN or local config for Phase 4)."
            )
    provisioner = ContextProvisioner(
        client,
        region=args.region,
        outputs=outputs,
        state_path=state_path,
        apply=True,
        grounding_timeout=args.grounding_timeout,
        grounding_quiet_rounds=args.grounding_quiet_rounds,
        poll_interval=args.grounding_poll if args.stage == "grounding" else 8.0,
        s3tables_scope_mode=args.s3tables_scope,
        hold_direct_changes=args.hold_direct_changes,
        reload_ontology=args.reload_ontology,
        table_ingest_timeout=args.table_ingest_timeout,
        glue_client=glue_client,
        trusted_identity_store_arn=trusted_identity_store_arn,
    )
    try:
        if args.stage == "grounding" and args.import_only:
            out = provisioner.stage_grounding_import()
        elif args.stage == "grounding" and args.inspect_only:
            out = provisioner.stage_grounding(inspect_only=True)
        else:
            out = provisioner.run(args.stage)
    except Exception as exc:  # noqa: BLE001
        print(f"context_provision failed: {redact_aws_text(str(exc)[:800])}", file=sys.stderr)
        return 1
    print(redact_aws_text(f"context_provision stage={args.stage} ok"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
