#!/usr/bin/env python3
"""Shared consumer runtime for the ACIA CLI and local web backend.

Wraps deployed AgentCore harness invocation (one fresh session per question),
normalises answers, extracts clickable source citations, and exposes a
local-only status summary. No AWS calls happen at import time or in
``service_status``; harness invocation only happens when a caller explicitly
runs ``ask``/``compare`` (paid model + tool calls).
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import yaml
from botocore.config import Config

from common import (
    PROJECT_ROOT,
    load_config,
    make_boto3_session,
    read_deployment_status,
    redact_aws_text,
    utc_now,
)
from run_eval import _error_record, _is_retryable, _stop_error, _stream_error_retryable

GOLDEN_SET_PATH = PROJECT_ROOT / "evals" / "golden_set.yaml"
GOLDEN_META_PATH = PROJECT_ROOT / "evals" / "golden_set_meta.yaml"
RULES_PATH = PROJECT_ROOT / "evals" / "forbidden_claim_rules.yaml"
SNAPSHOT_MANIFEST_PATH = PROJECT_ROOT / "data" / "manifests" / "snapshot_2026-12-19.json"
KB_DOCS_MANIFEST_PATH = PROJECT_ROOT / "data" / "kb" / "kb_docs_manifest.json"
STACK_OUTPUTS_PATH = PROJECT_ROOT / "artifacts" / "stack-outputs.json"
CONTEXT_STATE_PATH = PROJECT_ROOT / "artifacts" / "context-state.json"
AGENTCORE_STATE_PATH = PROJECT_ROOT / "artifacts" / "agentcore-state.json"
KB_SYNC_PATH = PROJECT_ROOT / "artifacts" / "data" / "kb_sync.json"

DEFAULT_MAX_TOOL_RESULT_CHARS = 250_000
MAX_QUESTION_CHARS = 2000
MAX_TOOL_EXECUTIONS_DEFAULT = 2

ARM_ALIASES = {
    "a": "model",
    "model": "model",
    "model-only": "model",
    "model_only": "model",
    "b": "kb",
    "kb": "kb",
    "kb-only": "kb",
    "kb_only": "kb",
    "c": "context",
    "context": "context",
    "context-on": "context",
    "context_on": "context",
}

DEMO_CQ_IDS = ("A1", "D1", "G4")
RESEARCH_BANNER = (
    "Research PoC only - not investment advice. Local single-user UI. "
    "The managed harness/gateway path is public-corpus only and does not enforce "
    "per-user ACLs; ACLs are demonstrated with direct identity-enhanced sessions."
)
HOSTED_BANNER = (
    "Research PoC only - not investment advice. Hosted public-corpus demo mode: "
    "no restricted docs and no per-user ACL enforcement."
)
TABLE_NAMES = ("financial_facts", "filings_index", "segment_quarterly", "corporate_events")

URL_RE = re.compile(r"https?://[^\s<>()\[\]\"']+")
MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
S3_RE = re.compile(r"s3://[^\s<>()\[\]\"']+")
DOC_PATH_RE = re.compile(r"(?:public|restricted)/[A-Za-z0-9_./-]+\.md", re.I)
DOC_FILE_RE = re.compile(r"\b[A-Za-z0-9_][A-Za-z0-9_.-]*\.md\b")
TABLE_RE = re.compile(r"\b(?:corp_intel\.)?(financial_facts|filings_index|segment_quarterly|corporate_events)\b", re.I)
S3_KB_URL_RE = re.compile(
    r"https?://corp-intel-poc-kb-[A-Za-z0-9-]+\.s3[^\s/]*\.amazonaws\.com/([^\s)\]<>\"']+)"
)
S3_KB_URI_RE = re.compile(r"s3://corp-intel-poc-kb-[A-Za-z0-9-]+/([^\s)\]<>\"']+)")
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


class HarnessUnavailable(RuntimeError):
    """Raised when the deployed harness path cannot be used locally."""


# ---------------------------------------------------------------------------
# Config / state
# ---------------------------------------------------------------------------
def normalize_arm(value: str | None, arms_cfg: dict[str, Any] | None = None) -> str:
    cfg = arms_cfg or load_config("arms")
    arms = cfg.get("arms") or {}
    token = str(value or cfg.get("default_arm") or "context").strip().lower()
    key = ARM_ALIASES.get(token, token)
    if key not in arms:
        raise ValueError(f"unknown arm '{value}'; available: {', '.join(arms)}")
    return key


def normalize_arms(values: Any, arms_cfg: dict[str, Any] | None = None) -> list[str]:
    cfg = arms_cfg or load_config("arms")
    arms = list((cfg.get("arms") or {}).keys())
    if values is None or values == "all":
        return arms
    if isinstance(values, str):
        raw_items = [part for part in values.split(",") if part.strip()]
    else:
        raw_items = list(values)
    out: list[str] = []
    for raw in raw_items:
        key = normalize_arm(str(raw), cfg)
        if key not in out:
            out.append(key)
    if not out:
        raise ValueError("at least one arm is required")
    return out


def validate_question(question: Any) -> str:
    text = str(question or "").strip()
    if not text:
        raise ValueError("question must not be empty")
    if len(text) > MAX_QUESTION_CHARS:
        raise ValueError(f"question is too long (max {MAX_QUESTION_CHARS} characters)")
    return text


def validate_model_override(model: Any) -> str | None:
    if model is None:
        return None
    text = str(model).strip()
    if not text:
        return None
    if not MODEL_ID_RE.fullmatch(text):
        raise ValueError("model override contains unsupported characters or is too long")
    return text


def model_options() -> dict[str, Any]:
    cfg = load_config("models")
    env_var = str(cfg.get("model_env_var") or "MODEL_ID")
    configured_default = str(cfg.get("default_model") or "global.amazon.ergo-1.0")
    default_model = str(os.environ.get(env_var) or configured_default)
    options: list[dict[str, Any]] = []
    for key, item in (cfg.get("models") or {}).items():
        if not isinstance(item, dict) or not item.get("id"):
            continue
        options.append(
            {
                "key": key,
                "id": str(item["id"]),
                "provider": item.get("provider"),
                "routing": item.get("routing"),
                "default": str(item["id"]) == default_model,
            }
        )
    if not any(o["id"] == default_model for o in options):
        options.insert(0, {"key": "env_default", "id": default_model, "provider": None, "routing": None, "default": True})
    return {"default": default_model, "configured_default": configured_default, "env_var": env_var, "options": options}


def _snapshot_meta(root: Path = PROJECT_ROOT) -> dict[str, Any]:
    sources = load_config("sources")
    snapshot_id = str(sources.get("snapshot_id") or "2026-12-19")
    as_of = str(sources.get("as_of_date") or snapshot_id)
    meta_path = Path(root) / "evals" / "golden_set_meta.yaml"
    if meta_path.exists():
        try:
            data = yaml.safe_load(meta_path.read_text(encoding="utf-8")) or {}
            if isinstance(data, dict):
                snapshot_id = str(data.get("snapshot_id") or snapshot_id)
                as_of = str(data.get("as_of_date") or as_of)
        except ValueError:
            pass
    return {"snapshot_id": snapshot_id, "as_of_date": as_of}


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def load_deployment_state(root: Path = PROJECT_ROOT) -> dict[str, Any]:
    root = Path(root)
    return {
        "stack_outputs": _load_json(root / "artifacts" / "stack-outputs.json"),
        "context_state": _load_json(root / "artifacts" / "context-state.json"),
        "agentcore_state": _load_json(root / "artifacts" / "agentcore-state.json"),
        "kb_sync": _load_json(root / "artifacts" / "data" / "kb_sync.json"),
        "teardown_report": _load_json(root / "artifacts" / "teardown_report.json"),
        "marker": read_deployment_status(root),
    }


def is_deployed(state: dict[str, Any]) -> bool:
    marker = state.get("marker") or {}
    harnesses = (state.get("agentcore_state") or {}).get("harnesses") or {}
    if marker.get("deployed") is False:
        return False
    if "deployed" in marker:
        return bool(marker.get("deployed")) and bool(harnesses)
    if not harnesses:
        return False
    # Artifacts from before deployment markers existed carry no "deployed" field;
    # a newer successful teardown report means the recorded AgentCore state is stale.
    teardown = state.get("teardown_report") or {}
    if teardown.get("completed_at") and teardown.get("ok"):
        fetched = str((state.get("agentcore_state") or {}).get("fetched_at") or "")
        if not fetched or str(teardown["completed_at"]) >= fetched:
            return False
    return True


def _kb_sync_summary(kb_sync: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, item in (kb_sync.get("data_sources") or {}).items():
        if not isinstance(item, dict):
            continue
        job = item.get("ingestion_job") or {}
        stats = job.get("statistics") or {}
        out[key] = {
            "status": job.get("status"),
            "updated_at": job.get("updatedAt"),
            "updated_at_iso": job.get("updatedAt"),
            "expected_documents": item.get("expected_documents"),
            "indexed_documents": stats.get("numberOfNewDocumentsIndexed"),
            "scanned_documents": stats.get("numberOfDocumentsScanned"),
            "failed_documents": job.get("failed_documents"),
            "started_at": kb_sync.get("started_at"),
        }
    return out


def _harness_public_info(detail: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": detail.get("id"),
        "arn": detail.get("arn"),
        "version": detail.get("version"),
        "status": detail.get("status"),
        "allowed_tools": detail.get("allowed_tools") or [],
        "max_iterations": detail.get("max_iterations"),
        "max_tokens": detail.get("max_tokens"),
        "timeout_seconds": detail.get("timeout_seconds"),
    }


def service_status(root: Path = PROJECT_ROOT, *, include_ids: bool = True) -> dict[str, Any]:
    """Local-only summary. Never calls AWS."""
    root = Path(root)
    arms_cfg = load_config("arms")
    models = model_options()
    meta = _snapshot_meta(root)
    state = load_deployment_state(root)
    outputs = (state["stack_outputs"].get("outputs") or {}) if isinstance(state["stack_outputs"], dict) else {}
    ctx = (state["context_state"].get("agent_context") or {}) if isinstance(state["context_state"], dict) else {}
    ac = state["agentcore_state"] if isinstance(state["agentcore_state"], dict) else {}
    harnesses = ac.get("harnesses") or {}
    gateways = ac.get("gateways") or {}
    policy_engines = ac.get("policy_engines") or {}

    arms = []
    for key, cfg in (arms_cfg.get("arms") or {}).items():
        harness_name = cfg.get("harness")
        h = harnesses.get(harness_name) if isinstance(harnesses, dict) else None
        arms.append(
            {
                "key": key,
                "label": cfg.get("label") or key,
                "harness": harness_name,
                "default": key == arms_cfg.get("default_arm", "context"),
                "harness_ready": bool(h) and str((h or {}).get("status") or "").upper() == "READY",
                "harness_version": (h or {}).get("version"),
            }
        )

    deployed = is_deployed(state)
    marker = state.get("marker") or {}
    missing: list[str] = []
    if not deployed:
        missing.append("deployed harness path (run `make up` with explicit approval)")
    if not outputs.get("KnowledgeBaseId"):
        missing.append("stack outputs (artifacts/stack-outputs.json)")
    if not ctx.get("id"):
        missing.append("Agent Context state (artifacts/context-state.json)")

    harness_info: dict[str, Any] = {}
    for logical in ("model_only", "kb_only", "context_on"):
        if logical in harnesses:
            info = _harness_public_info(harnesses[logical])
            harness_info[logical] = info if include_ids else {k: v for k, v in info.items() if k != "arn"}
    gateway_info: dict[str, Any] = {}
    for logical, gw in gateways.items():
        if not isinstance(gw, dict):
            continue
        item = {
            "id": gw.get("id"),
            "arn": gw.get("arn"),
            "url": gw.get("url"),
            "status": gw.get("status"),
            "authorizer_type": gw.get("authorizer_type"),
            "targets": sorted((gw.get("targets") or {}).keys()),
        }
        gateway_info[logical] = item if include_ids else {k: v for k, v in item.items() if k not in ("arn", "url")}

    return {
        "deployed": deployed,
        "deployment_marker": marker,
        "region": str(outputs.get("region") or ac.get("region") or "us-east-1"),
        "snapshot_id": meta["snapshot_id"],
        "as_of_date": meta["as_of_date"],
        "generated_at": utc_now(),
        "models": models["options"],
        "default_model": models["default"],
        "configured_default_model": models["configured_default"],
        "arms": arms,
        "default_arm": arms_cfg.get("default_arm", "context"),
        "kb_sync": _kb_sync_summary(state["kb_sync"]),
        "missing": missing,
        "stack": {
            "name": state["stack_outputs"].get("stack_name"),
            "status": state["stack_outputs"].get("stack_status"),
            "output_keys": sorted(outputs.keys()),
        },
        "kb": {
            "id": outputs.get("KnowledgeBaseId"),
            "arn": outputs.get("KnowledgeBaseArn"),
            "mode": "direct-available-for-acl-demo",
        }
        if include_ids
        else {"present": bool(outputs.get("KnowledgeBaseId"))},
        "agent_context": {
            "id": ctx.get("id"),
            "arn": ctx.get("arn"),
            "name": ctx.get("name"),
            "status": ctx.get("status"),
            "trusted_identity_source_present": ctx.get("trusted_identity_source_present"),
        }
        if include_ids
        else {"present": bool(ctx.get("id")), "status": ctx.get("status")},
        "harnesses": harness_info,
        "gateways": gateway_info,
        "policy_engines": {
            name: {"id": (e or {}).get("id"), "status": (e or {}).get("status"), "policies": sorted(((e or {}).get("policies") or {}).keys())}
            for name, e in policy_engines.items()
            if isinstance(e, dict)
        },
    }


def demo_questions(root: Path = PROJECT_ROOT) -> list[dict[str, Any]]:
    """Load the small curated demo CQ set (structured, hybrid, unanswerable)."""
    path = Path(root) / "evals" / "golden_set.yaml"
    if not path.exists():
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    except ValueError:
        return []
    by_id = {str(q.get("id")): q for q in data if isinstance(q, dict)}
    out: list[dict[str, Any]] = []
    for cid in DEMO_CQ_IDS:
        q = by_id.get(cid)
        if not q:
            continue
        out.append(
            {
                "id": cid,
                "category": q.get("category"),
                "question": str(q.get("question") or ""),
                "core": bool(q.get("core")),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Document index + citations
# ---------------------------------------------------------------------------
def _norm_doc_id(value: str) -> str:
    text = str(value or "").strip().replace("\\", "/")
    text = text.split("?", 1)[0]
    m = DOC_PATH_RE.search(text)
    if m:
        return m.group(0).lower()
    return text.lstrip("/").lower()


def _doc_path_from_uri(value: str) -> str:
    text = str(value or "").strip()
    if text.startswith("s3://"):
        parts = text.split("/", 3)
        if len(parts) >= 4:
            text = parts[3]
    elif text.startswith("http://") or text.startswith("https://"):
        parsed = urlsplit(text)
        text = unquote(parsed.path or "").lstrip("/")
        # S3 path-style URLs may include the bucket as the first segment.
        if text.startswith("corp-intel-poc-kb-") and "/" in text:
            text = text.split("/", 1)[1]
    elif text.startswith("url:"):
        text = text[4:]
    m = DOC_PATH_RE.search(text)
    return m.group(0).lower() if m else ""


def _title_from_doc_id(doc_id: str, meta: dict[str, Any] | None = None) -> str:
    meta = meta or {}
    doc_type = str(meta.get("doc_type") or "")
    base = doc_id.rsplit("/", 1)[-1]
    stem = base[:-3] if base.lower().endswith(".md") else base
    if doc_type in ("10-K", "10-Q", "8-K", "8-K-earnings", "DEF 14A"):
        m = re.search(r"(?:FY(\d{4})|Q([1-4])_(\d{4})|(\d{4}-\d{2}-\d{2}))", stem)
        date = ""
        if m:
            date = m.group(4) or ""
        if date:
            return f"Amazon {doc_type} ({date})"
        return f"Amazon {doc_type}"
    if doc_type in ("press-release", "news-article"):
        title = stem
        title = re.sub(r"^\d{4}-\d{2}-\d{2}_", "", title)
        title = re.sub(r"-[0-9a-f]{8}$", "", title)
        title = title.replace("-", " ").replace("_", " ").strip()
        return title[:1].upper() + title[1:] if title else base
    return stem


def build_doc_index(root: Path = PROJECT_ROOT) -> dict[str, Any]:
    """Map snapshot document ids/basenames to official source URLs and titles."""
    root = Path(root)
    docs: dict[str, dict[str, Any]] = {}
    basenames: dict[str, dict[str, Any]] = {}
    urls: set[str] = set()

    def add(doc_id: str, url: str | None, title: str | None, meta: dict[str, Any] | None = None) -> None:
        key = _norm_doc_id(doc_id)
        if not key:
            return
        existing = docs.get(key) or {}
        clean_url = str(url or existing.get("url") or "").strip() or None
        clean_title = str(title or existing.get("title") or "").strip() or _title_from_doc_id(key, meta or existing.get("meta"))
        item = {"doc_id": key, "url": clean_url, "title": clean_title, "meta": meta or existing.get("meta") or {}}
        docs[key] = item
        basenames[key.rsplit("/", 1)[-1]] = item
        if clean_url:
            urls.add(_norm_url(clean_url))

    kb_manifest = root / "data" / "kb" / "kb_docs_manifest.json"
    if kb_manifest.exists():
        try:
            data = json.loads(kb_manifest.read_text(encoding="utf-8"))
        except ValueError:
            data = {}
        for doc in data.get("documents", []) or []:
            if not isinstance(doc, dict):
                continue
            doc_id = str(doc.get("doc_id") or "")
            meta = doc.get("metadata") or {}
            url = doc.get("source_url") or meta.get("source_url")
            title = meta.get("title") or _title_from_doc_id(_norm_doc_id(doc_id), meta)
            add(doc_id, url, title, meta)

    manifest = root / "data" / "manifests" / "snapshot_2026-12-19.json"
    if manifest.exists():
        try:
            mdata = json.loads(manifest.read_text(encoding="utf-8"))
        except ValueError:
            mdata = {}
        for art in mdata.get("artifacts", []) or []:
            if not isinstance(art, dict):
                continue
            url = art.get("url") or art.get("source_url")
            doc_id = art.get("kb_doc_id") or ""
            if doc_id:
                add(str(doc_id), url, str(art.get("title") or "").strip() or None, art)
            mpath = str(art.get("markdown_path") or "").replace("\\", "/")
            if mpath.endswith(".md"):
                # Raw press/news markdown basename matches the KB doc basename.
                base = mpath.rsplit("/", 1)[-1]
                if base and base not in basenames and url:
                    item = {"doc_id": base.lower(), "url": str(url), "title": str(art.get("title") or _title_from_doc_id(base, art)), "meta": art}
                    basenames[base.lower()] = item
                    docs[base.lower()] = item
                    urls.add(_norm_url(str(url)))

    return {"docs": docs, "basenames": basenames, "urls": urls, "tables": {t.lower() for t in TABLE_NAMES}}


def _norm_url(url: str) -> str:
    url = str(url or "").strip().rstrip(".,;:)")
    try:
        parsed = urlsplit(url)
    except ValueError:
        return url.lower()
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = unquote(parsed.path or "").lower().rstrip("/")
    if host == "sec.gov":
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 6 and parts[0] == "archives" and parts[1] == "edgar" and parts[2] == "data":
            parts[3] = parts[3].lstrip("0") or "0"
            parts[4] = parts[4].replace("-", "")
            path = "/" + "/".join(parts)
    return f"{host}{path}"


def _lookup_doc(index: dict[str, Any], value: str) -> dict[str, Any] | None:
    key = _doc_path_from_uri(value)
    if not key:
        key = _norm_doc_id(value)
    if key in index["docs"]:
        return index["docs"][key]
    base = key.rsplit("/", 1)[-1].lower()
    if base in index["basenames"]:
        return index["basenames"][base]
    return None


def _tool_result_objects(content: str) -> list[Any]:
    text = (content or "").strip()
    if not text:
        return []
    candidates = [text]
    if not text.startswith(("{", "[")):
        start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
        end = max(text.rfind("}"), text.rfind("]"))
        if start >= 0 and end > start:
            candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            return [json.loads(candidate)]
        except ValueError:
            continue
    return []


def _walk_json(obj: Any):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from _walk_json(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk_json(item)


def _decode_node_id(value: str) -> str:
    text = unquote(str(value or ""))
    for prefix in ("ontology-schema:", "concept:", "class:", "iri:"):
        if text.startswith(prefix):
            text = text[len(prefix) :]
    if "#" in text:
        text = text.rsplit("#", 1)[1]
    elif "/" in text and not text.startswith("http"):
        text = text.rstrip("/").rsplit("/", 1)[-1]
    return text.strip() or "concept"


def _is_meaningful_concept(title: str) -> bool:
    """Filter opaque graph node ids (hashes, table/doc node ids) out of UI citations."""
    text = str(title or "").strip()
    if not text or len(text) < 3 or len(text) > 80:
        return False
    if text.startswith(("corp-intel-", "<", "http")) or text.lower().endswith(".md"):
        return False
    if any(ch in text for ch in (":", "/", "\\", "\n", "\t")):
        return False
    if re.search(r"[0-9a-f]{8,}", text.lower()) and "_" not in text:
        return False
    if "_" in text and "." in text:
        return False
    if not text[0].isalpha():
        return False
    if text.islower() and " " not in text:
        return False
    return True


CITATION_LIMITS = {"document": 6, "table": 4, "concept": 3, "url": 4, "reference": 2}


class CitationCollector:
    def __init__(self, index: dict[str, Any]):
        self.index = index
        self.items: list[dict[str, Any]] = []
        self._seen: set[tuple[str, str]] = set()

    def add(
        self,
        *,
        kind: str,
        title: str | None = None,
        url: str | None = None,
        doc_id: str | None = None,
        source: str = "tool",
        verified: bool | None = None,
        snippet: str | None = None,
    ) -> None:
        if kind == "concept" and not _is_meaningful_concept(str(title or "")):
            return
        clean_url = str(url or "").strip() or None
        clean_doc = _norm_doc_id(doc_id) if doc_id else None
        lookup = _lookup_doc(self.index, clean_doc or clean_url or "") if (clean_doc or clean_url) else None
        if lookup and kind == "document":
            clean_doc = lookup["doc_id"]
            clean_url = clean_url or lookup.get("url")
            if lookup.get("title") and source == "tool":
                title = title or lookup["title"]
            if verified is None:
                verified = bool(lookup.get("url"))
        if verified is None:
            if kind == "table":
                verified = str(title or "").lower().split(".")[-1] in self.index["tables"]
            elif kind == "url":
                verified = bool(clean_url) and _norm_url(clean_url) in self.index["urls"]
            elif kind == "document":
                verified = bool(lookup and lookup.get("url"))
            else:
                verified = source == "tool"
        if not title:
            title = (lookup or {}).get("title") or (clean_doc.rsplit("/", 1)[-1] if clean_doc else None) or clean_url or kind
        key_value = clean_url or clean_doc or str(title).lower()
        dedupe = (kind, str(key_value).lower())
        if dedupe in self._seen:
            return
        self._seen.add(dedupe)
        item: dict[str, Any] = {
            "kind": kind,
            "title": redact_aws_text(str(title))[:300],
            "url": clean_url if clean_url and clean_url.lower().startswith(("http://", "https://")) else None,
            "doc_id": clean_doc,
            "source": source,
            "verified": bool(verified),
        }
        if snippet:
            item["snippet"] = redact_aws_text(str(snippet))[:240]
        self.items.append(item)

    def finalize(self, limits: dict[str, int] | None = None) -> list[dict[str, Any]]:
        caps = limits or CITATION_LIMITS
        counts: dict[str, int] = {}
        out: list[dict[str, Any]] = []
        for item in self.items:
            kind = str(item.get("kind") or "reference")
            limit = int(caps.get(kind, 4))
            if counts.get(kind, 0) >= limit:
                continue
            counts[kind] = counts.get(kind, 0) + 1
            out.append(item)
        return out

    def add_from_tool_results(self, tool_results: list[dict[str, Any]]) -> None:
        for result in tool_results:
            content = str(result.get("content") or "")
            if not content.strip():
                continue
            parsed_objects = _tool_result_objects(content)
            for root in parsed_objects:
                for obj in _walk_json(root):
                    self._consume_object(obj)
            # Context/KB results often embed markdown source references in text.
            for m in DOC_PATH_RE.finditer(content):
                doc = _lookup_doc(self.index, m.group(0))
                if doc:
                    self.add(kind="document", title=doc["title"], url=doc.get("url"), doc_id=doc["doc_id"], source="tool")

    def _consume_object(self, obj: dict[str, Any]) -> None:
        meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}

        doc_candidates: list[str] = []
        for key in ("documentId", "document_id", "doc_id"):
            if isinstance(obj.get(key), str) and obj.get(key):
                doc_candidates.append(obj[key])
        location = obj.get("location")
        if isinstance(location, dict):
            s3loc = location.get("s3Location")
            if isinstance(s3loc, dict):
                if s3loc.get("uri"):
                    doc_candidates.append(str(s3loc["uri"]))
            if location.get("uri"):
                doc_candidates.append(str(location["uri"]))
        location_meta = obj.get("_source_uri")
        if isinstance(location_meta, str):
            doc_candidates.append(location_meta)
        if meta.get("_source_uri"):
            doc_candidates.append(str(meta["_source_uri"]))
        if obj.get("source_url"):
            doc_candidates.append(str(obj["source_url"]))
        for candidate in doc_candidates:
            doc = _lookup_doc(self.index, candidate)
            if doc:
                snippet = None
                content_obj = obj.get("content")
                if isinstance(content_obj, dict) and isinstance(content_obj.get("text"), str):
                    snippet = content_obj["text"][:200]
                elif isinstance(content_obj, str):
                    snippet = content_obj[:200]
                self.add(
                    kind="document",
                    title=(str(meta.get("_document_title")) if meta.get("_document_title") else doc["title"]),
                    url=doc.get("url") or (str(obj.get("source_url")) if str(obj.get("source_url") or "").startswith("http") else None),
                    doc_id=doc["doc_id"],
                    source="tool",
                    verified=bool(doc.get("url")),
                    snippet=snippet,
                )
                break

        for key in ("nodeId", "node_id"):
            value = obj.get(key)
            if isinstance(value, str) and value and not value.startswith(("arn:", "<")):
                self.add(kind="concept", title=_decode_node_id(value), source="tool", verified=True)

        for key in ("edgeId", "codeId"):
            value = obj.get(key)
            if isinstance(value, str) and value and not value.startswith(("arn:", "<")):
                m = TABLE_RE.search(value)
                if m:
                    self.add(kind="table", title=f"corp_intel.{m.group(1).lower()}", source="tool")
                elif key == "codeId":
                    self.add(kind="reference", title=unquote(value).rsplit("/", 1)[-1][:120], source="tool", verified=True)

    def add_from_answer_text(self, answer: str) -> None:
        text = answer or ""
        link_spans: list[tuple[int, int]] = []
        for m in MARKDOWN_LINK_RE.finditer(text):
            label, url = m.group(1).strip(), m.group(2).strip()
            lookup = None
            try:
                lookup = _lookup_doc(self.index, url)
            except Exception:  # noqa: BLE001 - defensive for malformed URLs
                lookup = None
            doc = lookup or next((d for d in self.index["docs"].values() if d.get("url") and _norm_url(d["url"]) == _norm_url(url)), None)
            if doc:
                self.add(kind="document", title=label or doc["title"], url=doc.get("url") or url, doc_id=doc["doc_id"], source="answer", verified=True)
            else:
                self.add(kind="url", title=label or url, url=url, source="answer")
            link_spans.append((m.start(), m.end()))

        for m in URL_RE.finditer(text):
            if any(s <= m.start() and m.end() <= e for s, e in link_spans):
                continue
            url = m.group(0).rstrip(".,;:)")
            if any(url == mark.group(2).rstrip(".,;:)") for mark in MARKDOWN_LINK_RE.finditer(text)):
                continue
            doc = _lookup_doc(self.index, url)
            if doc:
                self.add(kind="document", title=doc["title"], url=doc.get("url") or url, doc_id=doc["doc_id"], source="answer", verified=True)
            else:
                self.add(kind="url", title=url, url=url, source="answer")

        for m in DOC_PATH_RE.finditer(text):
            doc = _lookup_doc(self.index, m.group(0))
            if doc:
                self.add(kind="document", title=doc["title"], url=doc.get("url"), doc_id=doc["doc_id"], source="answer", verified=True)

        for m in DOC_FILE_RE.finditer(text):
            doc = _lookup_doc(self.index, m.group(0))
            if doc:
                self.add(kind="document", title=doc["title"], url=doc.get("url"), doc_id=doc["doc_id"], source="answer", verified=True)

        for m in TABLE_RE.finditer(text):
            name = m.group(1).lower()
            self.add(kind="table", title=f"corp_intel.{name}", source="answer", verified=name in self.index["tables"])


def sanitize_answer_text(answer: str, index: dict[str, Any]) -> str:
    """Rewrite KB S3 links to official snapshot URLs and redact account IDs/ARNs."""

    def repl_url(match: re.Match[str]) -> str:
        key = unquote(match.group(1))
        doc = _lookup_doc(index, key)
        if doc and doc.get("url"):
            return doc["url"]
        return f"<kb-doc>/{key}"

    def repl_uri(match: re.Match[str]) -> str:
        key = unquote(match.group(1))
        doc = _lookup_doc(index, key)
        if doc and doc.get("url"):
            return doc["url"]
        return f"<kb-doc>/{key}"

    text = str(answer or "")
    text = S3_KB_URL_RE.sub(repl_url, text)
    text = S3_KB_URI_RE.sub(repl_uri, text)
    text = redact_aws_text(text)
    return text


def extract_answer_citations(
    answer: str,
    tool_results: list[dict[str, Any]],
    index: dict[str, Any] | None = None,
    *,
    include_tool: bool = True,
) -> list[dict[str, Any]]:
    idx = index or build_doc_index()
    collector = CitationCollector(idx)
    collector.add_from_answer_text(answer)
    if include_tool:
        collector.add_from_tool_results(tool_results)
    return collector.finalize()


def build_citations(parsed: dict[str, Any], index: dict[str, Any] | None = None) -> tuple[str, list[dict[str, Any]], bool]:
    """Return (sanitized_answer, citations, abstention_suspected)."""
    idx = index or build_doc_index()
    raw_answer = str(parsed.get("text") or "")
    answer = sanitize_answer_text(raw_answer, idx)
    answer_citations = extract_answer_citations(answer, [], idx)
    abstention = looks_like_abstention(answer, has_citations=bool(answer_citations))
    if abstention:
        # For abstentions/limitations, only cite sources the answer itself names;
        # retrieved-but-unrelated documents would be misleading.
        return answer, answer_citations, True
    citations = extract_answer_citations(answer, parsed.get("tool_results") or [], idx)
    return answer, citations, False


def _load_abstention_patterns(root: Path = PROJECT_ROOT) -> list[str]:
    path = Path(root) / "evals" / "forbidden_claim_rules.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        data = {}
    patterns = data.get("abstention_patterns") if isinstance(data, dict) else None
    return [str(p).lower() for p in patterns] if isinstance(patterns, list) else []


_ABSTENTION_PATTERNS = _load_abstention_patterns()
_STRONG_ABSTENTION_PATTERNS = {
    "not available",
    "not in the snapshot",
    "not in the corpus",
    "not included",
    "not disclosed",
    "does not disclose",
    "not accessible",
    "not part of the snapshot",
    "not in the available",
    "out of scope",
    "outside the scope",
    "no information",
    "no public information",
    "no public disclosure",
    "no stock price",
    "no closing",
    "no market price",
    "no market-price",
    "contains no",
    "do not have access",
    "don't have access",
}


def looks_like_abstention(answer: str, *, has_citations: bool | None = None) -> bool:
    low = (answer or "").lower()
    low = low.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    matched = [p for p in _ABSTENTION_PATTERNS if p in low]
    if not matched:
        return False
    if any(p in _STRONG_ABSTENTION_PATTERNS for p in matched):
        return True
    # Weak phrases ("can't", "does not provide") only signal abstention when the
    # answer cites nothing; a sourced answer may mention a limitation in passing.
    return not bool(has_citations)


# ---------------------------------------------------------------------------
# Streaming parse and harness invocation
# ---------------------------------------------------------------------------
def _tool_result_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if "text" in item and isinstance(item["text"], str):
                    parts.append(item["text"])
                elif "json" in item:
                    parts.append(json.dumps(item["json"], ensure_ascii=False))
                elif "content" in item:
                    parts.append(_tool_result_text(item["content"]))
        return "".join(parts)
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        if "content" in content:
            return _tool_result_text(content["content"])
        return json.dumps(content, ensure_ascii=False)
    return str(content)


def parse_stream_full(stream, started: float, *, max_tool_result_chars: int = DEFAULT_MAX_TOOL_RESULT_CHARS) -> dict[str, Any]:
    """Parse a harness InvokeHarness stream, preserving full tool-result content.

    The output has the same fields as scripts/run_eval._parse_stream plus full
    ``content`` on each tool result (bounded by max_tool_result_chars) so
    citations can be extracted.
    """
    event_counts: dict[str, int] = {}
    text_parts: list[str] = []
    stop_reasons: list[str] = []
    metadata_events: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    tool_results: list[dict[str, Any]] = []
    results_by_index: dict[int, dict[str, Any]] = {}
    runtime_errors: list[dict[str, Any]] = []
    by_block: dict[int, dict[str, Any]] = {}
    reasoning_chars = 0

    def ensure_result(idx: int | None, tool_use_id: str | None = None) -> dict[str, Any]:
        key = idx if isinstance(idx, int) else -1
        entry = results_by_index.get(key)
        if entry is None:
            entry = {
                "toolUseId": tool_use_id,
                "contentBlockIndex": idx,
                "status": None,
                "content_parts": [],
                "tool_name": None,
            }
            results_by_index[key] = entry
            tool_results.append(entry)
        elif tool_use_id and not entry.get("toolUseId"):
            entry["toolUseId"] = tool_use_id
        return entry

    for event in stream:
        if not isinstance(event, dict):
            continue
        for key, value in event.items():
            event_counts[key] = event_counts.get(key, 0) + 1
            if key == "contentBlockStart":
                block = value or {}
                idx = block.get("contentBlockIndex")
                start = block.get("start") or {}
                if isinstance(start, dict) and "toolUse" in start:
                    tu = start.get("toolUse") or {}
                    call = {
                        "name": tu.get("name"),
                        "toolUseId": tu.get("toolUseId"),
                        "serverName": tu.get("serverName"),
                        "contentBlockIndex": idx,
                        "input_parts": [],
                    }
                    tool_calls.append(call)
                    if isinstance(idx, int):
                        by_block[idx] = call
                elif isinstance(start, dict) and "toolResult" in start:
                    tr = start.get("toolResult") or {}
                    entry = ensure_result(idx if isinstance(idx, int) else None, tr.get("toolUseId"))
                    entry["status"] = tr.get("status")
                    text = _tool_result_text(tr.get("content"))
                    if text:
                        entry["content_parts"].append(text)
            elif key == "contentBlockDelta":
                block = value or {}
                idx = block.get("contentBlockIndex")
                delta = block.get("delta") or {}
                if isinstance(delta, dict):
                    if delta.get("text"):
                        text_parts.append(str(delta["text"]))
                    if "toolUse" in delta and isinstance(idx, int) and idx in by_block:
                        tu_delta = delta.get("toolUse") or {}
                        by_block[idx]["input_parts"].append(str(tu_delta.get("input") or ""))
                    if "toolResult" in delta:
                        entry = ensure_result(idx if isinstance(idx, int) else None)
                        text = _tool_result_text(delta.get("toolResult"))
                        if text:
                            entry["content_parts"].append(text)
                    if delta.get("reasoningContent"):
                        rc = delta["reasoningContent"]
                        if isinstance(rc, dict):
                            reasoning_chars += len(str(rc.get("text") or rc.get("redactedContent") or ""))
                        else:
                            reasoning_chars += len(str(rc))
            elif key == "messageStop":
                stop_reasons.append((value or {}).get("stopReason"))
            elif key == "metadata":
                metadata_events.append(value or {})
            elif key in ("runtimeClientError", "internalServerException", "validationException"):
                runtime_errors.append({"kind": key, "detail": redact_aws_text(str(value))[:800]})
            elif key == "hookEvent":
                continue

    for call in tool_calls:
        raw_input = "".join(call.pop("input_parts", []))
        try:
            call["input"] = json.loads(raw_input) if raw_input.strip() else {}
            call["input_parse_error"] = None
        except (ValueError, TypeError):
            call["input"] = None
            call["input_raw"] = raw_input[:20000]
            call["input_parse_error"] = "invalid JSON"
        call["input_chars"] = len(raw_input)

    calls_by_id = {c.get("toolUseId"): c for c in tool_calls if c.get("toolUseId")}
    finalized_results: list[dict[str, Any]] = []
    for entry in tool_results:
        content = "".join(entry.pop("content_parts", []))
        call = calls_by_id.get(entry.get("toolUseId"))
        entry["tool_name"] = call.get("name") if call else None
        entry["content"] = content[:max_tool_result_chars]
        entry["content_chars"] = len(content)
        entry["content_preview"] = redact_aws_text(content)[:2000]
        finalized_results.append(entry)

    usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_write_input_tokens": 0,
    }
    harness_latency_ms = 0
    for event in metadata_events:
        u = (event or {}).get("usage") or {}
        usage["input_tokens"] += int(u.get("inputTokens") or 0)
        usage["output_tokens"] += int(u.get("outputTokens") or 0)
        usage["total_tokens"] += int(u.get("totalTokens") or 0)
        usage["cache_read_input_tokens"] += int(u.get("cacheReadInputTokens") or 0)
        usage["cache_write_input_tokens"] += int(u.get("cacheWriteInputTokens") or 0)
        metrics = (event or {}).get("metrics") or {}
        harness_latency_ms += int(metrics.get("latencyMs") or 0)

    final_text = "".join(text_parts)
    fatal_stop = any(s in ("timeout_exceeded", "max_iterations_exceeded") for s in stop_reasons)
    completed = bool(final_text.strip()) and not runtime_errors and not fatal_stop
    return {
        "text": final_text,
        "stop_reasons": stop_reasons,
        "event_counts": event_counts,
        "tool_calls": tool_calls,
        "tool_results": finalized_results,
        "metadata_events": metadata_events,
        "usage": usage,
        "harness_latency_ms": harness_latency_ms,
        "reasoning_chars": reasoning_chars,
        "runtime_errors": runtime_errors,
        "completed": completed,
        "timed_out": fatal_stop,
    }


def invoke_harness_once(
    *,
    session,
    harness_arn: str,
    question: str,
    model_override: str | None,
    max_attempts: int = MAX_TOOL_EXECUTIONS_DEFAULT,
    backoff_seconds: float = 2.0,
) -> dict[str, Any]:
    client = session.client(
        "bedrock-agentcore",
        config=Config(read_timeout=420, connect_timeout=10, retries={"max_attempts": 1}),
    )
    attempts: list[dict[str, Any]] = []
    session_id = str(uuid.uuid4())
    last_error: BaseException | None = None
    for attempt in range(1, max(1, int(max_attempts)) + 1):
        attempt_started = utc_now()
        t0 = time.time()
        kwargs: dict[str, Any] = {
            "harnessArn": harness_arn,
            "runtimeSessionId": session_id,
            "messages": [{"role": "user", "content": [{"text": question}]}],
        }
        if model_override:
            kwargs["model"] = {"bedrockModelConfig": {"modelId": model_override}}
        try:
            resp = client.invoke_harness(**kwargs)
            parsed = parse_stream_full(resp["stream"], t0)
            latency_ms = int((time.time() - t0) * 1000)
            if _stream_error_retryable(parsed) and attempt < max_attempts:
                attempts.append(
                    {
                        "attempt": attempt,
                        "started_at": attempt_started,
                        "latency_ms": latency_ms,
                        "ok": False,
                        "error": {"type": "RuntimeStreamError", "message": str((parsed.get("runtime_errors") or [{}])[0])[:500]},
                        "retryable": True,
                    }
                )
                time.sleep(backoff_seconds * (2 ** (attempt - 1)))
                continue
            attempts.append(
                {
                    "attempt": attempt,
                    "started_at": attempt_started,
                    "latency_ms": latency_ms,
                    "ok": parsed["completed"],
                    "error": None,
                }
            )
            parsed.update(
                {
                    "latency_ms": latency_ms,
                    "attempts": attempts,
                    "ok": parsed["completed"],
                    "error": None if parsed["completed"] else _stop_error(parsed),
                }
            )
            return parsed
        except Exception as exc:  # noqa: BLE001 - record each attempt explicitly
            last_error = exc
            latency_ms = int((time.time() - t0) * 1000)
            err = _error_record(exc)
            retryable = _is_retryable(exc)
            attempts.append(
                {
                    "attempt": attempt,
                    "started_at": attempt_started,
                    "latency_ms": latency_ms,
                    "ok": False,
                    "error": err,
                    "retryable": retryable,
                }
            )
            if not retryable or attempt >= max_attempts:
                break
            time.sleep(backoff_seconds * (2 ** (attempt - 1)))
    return {
        "text": "",
        "stop_reasons": [],
        "event_counts": {},
        "tool_calls": [],
        "tool_results": [],
        "metadata_events": [],
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_write_input_tokens": 0,
        },
        "harness_latency_ms": 0,
        "reasoning_chars": 0,
        "runtime_errors": [],
        "completed": False,
        "timed_out": False,
        "latency_ms": sum(a.get("latency_ms", 0) for a in attempts),
        "attempts": attempts,
        "ok": False,
        "error": _error_record(last_error) if last_error else "unknown error",
    }


def _resolve_harness(root: Path, arm_key: str, arms_cfg: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    arms = arms_cfg.get("arms") or {}
    arm_cfg = arms.get(arm_key)
    if not arm_cfg:
        raise ValueError(f"unknown arm '{arm_key}'")
    state = load_deployment_state(root)
    if not is_deployed(state):
        raise HarnessUnavailable(
            "AgentCore harnesses are not deployed according to local artifacts "
            "(run `make up` with explicit approval, or `make agentcore-deploy`)."
        )
    harnesses = (state["agentcore_state"] or {}).get("harnesses") or {}
    harness = harnesses.get(str(arm_cfg.get("harness")))
    if not harness or not harness.get("arn"):
        raise HarnessUnavailable(
            f"harness for arm '{arm_key}' ({arm_cfg.get('harness')}) is missing from artifacts/agentcore-state.json; "
            "run `make agentcore-refresh` (read-only) after deploy."
        )
    return arm_cfg, harness, state


def _public_result(
    *,
    question: str,
    arm_key: str,
    arm_cfg: dict[str, Any],
    harness: dict[str, Any],
    model_override: str | None,
    default_model: str,
    parsed: dict[str, Any],
    index: dict[str, Any],
) -> dict[str, Any]:
    answer, citations, abstention = build_citations(parsed, index)
    usage = parsed.get("usage") or {}
    calls = parsed.get("tool_calls") or []
    tool_names: list[str] = []
    for call in calls:
        name = call.get("name")
        if name and name not in tool_names:
            tool_names.append(str(name))
    error = parsed.get("error")
    if isinstance(error, dict):
        error = {
            "type": error.get("type"),
            "code": error.get("code"),
            "message": redact_aws_text(str(error.get("message") or ""))[:600],
        }
    return {
        "arm": arm_key,
        "arm_label": arm_cfg.get("label") or arm_key,
        "harness": arm_cfg.get("harness"),
        "harness_version": harness.get("version"),
        "model_id": model_override or default_model,
        "model_override": bool(model_override),
        "question": question,
        "answer": answer,
        "citations": citations,
        "latency_ms": parsed.get("latency_ms", 0),
        "harness_latency_ms": parsed.get("harness_latency_ms", 0),
        "tokens": {
            "input": int(usage.get("input_tokens") or 0),
            "output": int(usage.get("output_tokens") or 0),
            "total": int(usage.get("total_tokens") or 0),
            "cache_read": int(usage.get("cache_read_input_tokens") or 0),
            "cache_write": int(usage.get("cache_write_input_tokens") or 0),
        },
        "tool_calls": tool_names,
        "tool_call_count": len(calls),
        "stop_reasons": parsed.get("stop_reasons") or [],
        "completed": bool(parsed.get("completed")),
        "ok": bool(parsed.get("ok")),
        "timed_out": bool(parsed.get("timed_out")),
        "abstention_suspected": bool(abstention),
        "error": error,
        "attempt_count": len(parsed.get("attempts") or []),
    }


def ask_harness(
    question: str,
    *,
    arm: str | None = None,
    model: str | None = None,
    region: str | None = None,
    profile: str | None = None,
    max_attempts: int = MAX_TOOL_EXECUTIONS_DEFAULT,
    backoff_seconds: float = 2.0,
    root: Path = PROJECT_ROOT,
) -> dict[str, Any]:
    """Invoke one harness arm for a question. This is a paid AWS call."""
    arms_cfg = load_config("arms")
    arm_key = normalize_arm(arm, arms_cfg)
    clean_question = validate_question(question)
    clean_model = validate_model_override(model)
    models = model_options()
    default_model = models["default"]
    override = clean_model if clean_model and clean_model != default_model else None

    arm_cfg, harness, state = _resolve_harness(Path(root), arm_key, arms_cfg)
    eff_region = str(region or state["agentcore_state"].get("region") or "us-east-1")
    session = make_boto3_session(eff_region, profile)
    parsed = invoke_harness_once(
        session=session,
        harness_arn=str(harness["arn"]),
        question=clean_question,
        model_override=override,
        max_attempts=max_attempts,
        backoff_seconds=backoff_seconds,
    )
    index = build_doc_index(root)
    return _public_result(
        question=clean_question,
        arm_key=arm_key,
        arm_cfg=arm_cfg,
        harness=harness,
        model_override=override,
        default_model=default_model,
        parsed=parsed,
        index=index,
    )


def compare_arms(
    question: str,
    *,
    arms: Any = None,
    model: str | None = None,
    region: str | None = None,
    profile: str | None = None,
    max_attempts: int = MAX_TOOL_EXECUTIONS_DEFAULT,
    backoff_seconds: float = 2.0,
    root: Path = PROJECT_ROOT,
    progress: Any = None,
) -> dict[str, Any]:
    """Run selected arms sequentially for one question (paid AWS calls)."""
    arms_cfg = load_config("arms")
    clean_question = validate_question(question)
    clean_model = validate_model_override(model)
    arm_keys = normalize_arms(arms if arms is not None else "all", arms_cfg)
    models = model_options()
    results: list[dict[str, Any]] = []
    for key in arm_keys:
        if callable(progress):
            progress(key)
        try:
            results.append(
                ask_harness(
                    clean_question,
                    arm=key,
                    model=clean_model,
                    region=region,
                    profile=profile,
                    max_attempts=max_attempts,
                    backoff_seconds=backoff_seconds,
                    root=root,
                )
            )
        except HarnessUnavailable:
            raise
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001 - keep a per-arm error in comparison results
            arm_cfg = (arms_cfg.get("arms") or {}).get(key) or {}
            results.append(
                {
                    "arm": key,
                    "arm_label": arm_cfg.get("label") or key,
                    "harness": arm_cfg.get("harness"),
                    "harness_version": None,
                    "model_id": clean_model or models["default"],
                    "model_override": bool(clean_model and clean_model != models["default"]),
                    "question": clean_question,
                    "answer": "",
                    "citations": [],
                    "latency_ms": 0,
                    "harness_latency_ms": 0,
                    "tokens": {"input": 0, "output": 0, "total": 0, "cache_read": 0, "cache_write": 0},
                    "tool_calls": [],
                    "tool_call_count": 0,
                    "stop_reasons": [],
                    "completed": False,
                    "ok": False,
                    "timed_out": False,
                    "abstention_suspected": False,
                    "error": {"type": type(exc).__name__, "code": None, "message": redact_aws_text(str(exc))[:600]},
                    "attempt_count": 0,
                }
            )
    meta = _snapshot_meta(root)
    return {
        "question": clean_question,
        "arms": arm_keys,
        "snapshot_id": meta["snapshot_id"],
        "as_of_date": meta["as_of_date"],
        "default_model": models["default"],
        "results": results,
        "generated_at": utc_now(),
    }


def ask_response(
    question: str,
    *,
    arm: str | None = None,
    model: str | None = None,
    region: str | None = None,
    profile: str | None = None,
    max_attempts: int = MAX_TOOL_EXECUTIONS_DEFAULT,
    root: Path = PROJECT_ROOT,
) -> dict[str, Any]:
    result = ask_harness(
        question,
        arm=arm,
        model=model,
        region=region,
        profile=profile,
        max_attempts=max_attempts,
        root=root,
    )
    meta = _snapshot_meta(root)
    return {
        "question": result["question"],
        "snapshot_id": meta["snapshot_id"],
        "as_of_date": meta["as_of_date"],
        "result": result,
        "generated_at": utc_now(),
    }
