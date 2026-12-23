#!/usr/bin/env python3
"""Deterministic scorer and aggregator for ACIA harness evaluation runs.

Reads raw runs from artifacts/eval/<run_id>/<arm>/<cq_id>.json (and optional
__rN repeat files), optionally merges AgentCore Evaluations scores from
artifacts/eval/<run_id>/scores/agentcore_scores.json, and writes:

  artifacts/eval/<run_id>/scores/scores.json
  evals/reports/<run_id>/results.csv
  evals/reports/<run_id>/category_results.csv
  evals/reports/<run_id>/per_cq_matrix.csv
  evals/reports/<run_id>/per_cq_matrix.md
  evals/reports/<run_id>/summary.json

Committed report files are sanitized: no answers, prompts, session IDs, ARNs,
account IDs or emails are written there.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import yaml

from common import PROJECT_ROOT, load_config, redact_aws_text, utc_now, write_json, write_text
from context_smoke import (
    DOC_FALLBACK_KEYWORDS,
    TABLE_ALIASES,
    load_golden_set,
    numeric_check_matches,
    source_hit,
)

GOLDEN_SET_PATH = PROJECT_ROOT / "evals" / "golden_set.yaml"
RULES_PATH = PROJECT_ROOT / "evals" / "forbidden_claim_rules.yaml"
PRICING_PATH = PROJECT_ROOT / "config" / "pricing.yaml"
MODELS_PATH = PROJECT_ROOT / "config" / "models.yaml"
ARMS_PATH = PROJECT_ROOT / "config" / "arms.yaml"
MANIFEST_PATH = PROJECT_ROOT / "data" / "manifests" / "snapshot_2026-12-19.json"
KB_DOCS_MANIFEST_PATH = PROJECT_ROOT / "data" / "kb" / "kb_docs_manifest.json"
EVAL_ROOT = PROJECT_ROOT / "artifacts" / "eval"
REPORTS_ROOT = PROJECT_ROOT / "evals" / "reports"

ALLOWED_TABLES = set(TABLE_ALIASES) | {"financial_facts", "filings_index", "segment_quarterly", "corporate_events"}
URL_RE = re.compile(r"https?://[^\s<>()\[\]\"']+")
S3_RE = re.compile(r"s3://[^\s<>()\[\]\"']+")
DOC_PATH_RE = re.compile(r"(?:public|restricted)/[A-Za-z0-9_./-]+\.md", re.I)
DOC_FILE_RE = re.compile(r"\b[A-Za-z0-9_][A-Za-z0-9_.-]*\.md\b")
TABLE_RE = re.compile(r"\b(?:corp_intel\.)?(financial_facts|filings_index|segment_quarterly|corporate_events)\b", re.I)
ACCESSION_RE = re.compile(r"\b\d{10}-\d{2}-\d{6}\b")
FILING_RE = re.compile(
    r"(?:(?:FY|Q[1-4])\s*(?P<period_year>\d{4})\s+)?(?:Form\s+)?(?P<form>10-K|10-Q|8-K|DEF\s*14A)"
    r"(?:\s*\(?filed\s+(?P<filed>\d{4}-\d{2}-\d{2})\)?)?",
    re.I,
)


# ---------------------------------------------------------------------------
# Rules and source index
# ---------------------------------------------------------------------------
def load_rules(path: Path = RULES_PATH) -> dict[str, Any]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("forbidden_claim_rules.yaml must be a mapping")
    return data


def normalize_url(url: str) -> str:
    url = url.strip().rstrip(".,;:)")
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = unquote(parsed.path or "").lower().rstrip("/")
    if host == "sec.gov":
        parts = [p for p in path.split("/") if p]
        # /archives/edgar/data/<cik>/<accession>/<file>
        if len(parts) >= 6 and parts[0] == "archives" and parts[1] == "edgar" and parts[2] == "data":
            parts[3] = parts[3].lstrip("0") or "0"
            parts[4] = parts[4].replace("-", "")
            path = "/" + "/".join(parts)
    return f"{host}{path}"


def _norm_doc(value: str) -> str:
    return value.strip().replace("\\", "/").lower()


def _doc_meta_from_filename(doc_id: str) -> dict[str, Any]:
    """Infer doc_type/date/fiscal_year from a KB doc filename when metadata is unavailable."""
    name = doc_id.rsplit("/", 1)[-1]
    meta: dict[str, Any] = {"doc_id": doc_id, "doc_type": None, "published_date": None, "fiscal_year": None}
    m = re.search(r"AMZN_10-K_FY(\d{4})_(\d{4}-\d{2}-\d{2})", name)
    if m:
        meta.update(doc_type="10-K", fiscal_year=int(m.group(1)), published_date=m.group(2).replace("-", ""))
        return meta
    m = re.search(r"AMZN_10-Q_Q[1-4]_(\d{4})_(\d{4}-\d{2}-\d{2})", name)
    if m:
        meta.update(doc_type="10-Q", fiscal_year=int(m.group(1)), published_date=m.group(2).replace("-", ""))
        return meta
    m = re.search(r"AMZN_8-K_(\d{4}-\d{2}-\d{2})", name)
    if m:
        meta.update(doc_type="8-K", published_date=m.group(1).replace("-", ""))
        return meta
    m = re.search(r"AMZN_DEF14A_(\d{4}-\d{2}-\d{2})", name)
    if m:
        meta.update(doc_type="DEF 14A", published_date=m.group(1).replace("-", ""))
        return meta
    m = re.search(r"(\d{4}-\d{2}-\d{2})", name)
    if m:
        meta["published_date"] = m.group(1).replace("-", "")
    return meta


def build_source_index(
    *,
    golden: list[dict[str, Any]] | None = None,
    manifest_path: Path = MANIFEST_PATH,
    kb_docs_manifest_path: Path = KB_DOCS_MANIFEST_PATH,
) -> dict[str, Any]:
    allowed_urls: set[str] = set()
    allowed_doc_ids: set[str] = set()
    allowed_basenames: set[str] = set()
    allowed_accessions: set[str] = set()
    doc_meta: list[dict[str, Any]] = []
    restricted_doc_ids: set[str] = set()
    restricted_basenames: set[str] = set()

    if Path(manifest_path).exists():
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        for art in manifest.get("artifacts", []) or []:
            for key in ("url", "source_url"):
                if art.get(key):
                    allowed_urls.add(normalize_url(str(art[key])))
            for key in ("artifact_id", "markdown_path", "local_path"):
                if art.get(key):
                    value = str(art[key]).replace("\\", "/")
                    if value.endswith(".md"):
                        allowed_doc_ids.add(_norm_doc(value))
                        allowed_basenames.add(value.rsplit("/", 1)[-1].lower())
            # Accession-like values anywhere in the artifact metadata.
            blob = json.dumps(art)
            for acc in ACCESSION_RE.findall(blob):
                allowed_accessions.add(acc)

    if Path(kb_docs_manifest_path).exists():
        kb_manifest = json.loads(Path(kb_docs_manifest_path).read_text(encoding="utf-8"))
        for doc in kb_manifest.get("documents", []) or []:
            doc_id = _norm_doc(str(doc.get("doc_id") or ""))
            md = doc.get("metadata") or {}
            sensitivity = str(md.get("sensitivity") or "")
            if doc_id:
                if sensitivity == "synthetic-restricted" or doc_id.startswith("restricted/"):
                    restricted_doc_ids.add(doc_id)
                    restricted_basenames.add(doc_id.rsplit("/", 1)[-1])
                    continue
                allowed_doc_ids.add(doc_id)
                allowed_basenames.add(doc_id.rsplit("/", 1)[-1])
            if md.get("source_url"):
                allowed_urls.add(normalize_url(str(md["source_url"])))
            if md.get("accession_number"):
                allowed_accessions.add(str(md["accession_number"]))
            if doc_id:
                doc_meta.append(
                    {
                        "doc_id": doc_id,
                        "doc_type": md.get("doc_type"),
                        "published_date": str(md["published_date"]) if md.get("published_date") else None,
                        "fiscal_year": md.get("fiscal_year"),
                        "accession_number": md.get("accession_number"),
                    }
                )

    # Fallback/extra doc ids from the golden set (works without local generated KB docs).
    for cq in golden or []:
        for src in cq.get("required_sources") or []:
            if src.startswith("doc:"):
                doc_id = _norm_doc(src[len("doc:") :])
                allowed_doc_ids.add(doc_id)
                allowed_basenames.add(doc_id.rsplit("/", 1)[-1])
            elif src.startswith("acl:"):
                doc_id = _norm_doc(src[len("acl:") :])
                restricted_doc_ids.add(doc_id)
                restricted_basenames.add(doc_id.rsplit("/", 1)[-1])
        for fallback_doc in (cq.get("required_sources") or []):
            if fallback_doc.startswith("doc:"):
                path = fallback_doc[len("doc:") :]
                keywords = DOC_FALLBACK_KEYWORDS.get(path, ())
                for kw in keywords:
                    if ACCESSION_RE.fullmatch(kw):
                        allowed_accessions.add(kw)

    known_doc_ids = {m["doc_id"] for m in doc_meta}
    for doc_id in allowed_doc_ids:
        if doc_id not in known_doc_ids and not doc_id.startswith("restricted/"):
            meta = _doc_meta_from_filename(doc_id)
            meta["doc_id"] = doc_id
            doc_meta.append(meta)
            known_doc_ids.add(doc_id)

    # Ensure URLs from known doc filenames/metadata fallbacks are represented.
    for doc_id, keywords in DOC_FALLBACK_KEYWORDS.items():
        allowed_doc_ids.add(_norm_doc(doc_id))
        allowed_basenames.add(doc_id.rsplit("/", 1)[-1].lower())
        for kw in keywords:
            if ACCESSION_RE.fullmatch(kw):
                allowed_accessions.add(kw)

    return {
        "urls": allowed_urls,
        "doc_ids": allowed_doc_ids,
        "basenames": allowed_basenames,
        "accessions": allowed_accessions,
        "tables": {t.lower() for t in ALLOWED_TABLES},
        "doc_meta": doc_meta,
        "restricted_doc_ids": restricted_doc_ids,
        "restricted_basenames": restricted_basenames,
    }


# ---------------------------------------------------------------------------
# Citation extraction / validity
# ---------------------------------------------------------------------------
def _overlaps(spans: list[tuple[int, int]], start: int, end: int) -> bool:
    return any(s <= start and end <= e for s, e in spans)


def _filing_matches_allowed(match: re.Match[str], doc_meta: list[dict[str, Any]]) -> bool:
    form = re.sub(r"\s+", "", (match.group("form") or "").upper())
    period_year = match.group("period_year")
    filed = match.group("filed")
    if not doc_meta:
        return True
    for meta in doc_meta:
        dtype = re.sub(r"\s+", "", str(meta.get("doc_type") or "").upper())
        if form == "DEF14A":
            type_ok = dtype.startswith("DEF14A")
        elif form == "8-K":
            type_ok = dtype.startswith("8-K")
        elif form in ("10-K", "10-Q"):
            type_ok = dtype == form
        else:
            type_ok = False
        if not type_ok:
            continue
        if period_year and meta.get("fiscal_year") and str(meta["fiscal_year"]) != str(period_year):
            continue
        if filed and meta.get("published_date") and str(meta["published_date"]) != filed.replace("-", ""):
            continue
        return True
    return False


def extract_citations(answer: str, index: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract source citations from an answer and check validity against the snapshot index."""
    text = answer or ""
    citations: list[dict[str, Any]] = []
    spans: list[tuple[int, int]] = []

    def add(kind: str, token: str, valid: bool, start: int, end: int, reason: str | None = None) -> None:
        key = (kind, token.lower())
        if any((c["kind"], c["token"].lower()) == key for c in citations):
            return
        citations.append(
            {"kind": kind, "token": redact_aws_text(token)[:240], "valid": bool(valid), "reason": reason}
        )
        spans.append((start, end))

    for m in URL_RE.finditer(text):
        url = m.group(0).rstrip(".,;:)")
        valid = normalize_url(url) in index["urls"]
        add("url", url, valid, m.start(), m.end(), None if valid else "not in snapshot manifest/docs")

    for m in S3_RE.finditer(text):
        uri = m.group(0).rstrip(".,;:)")
        path = uri.split("/", 3)[-1] if uri.count("/") >= 3 else uri
        doc_match = DOC_PATH_RE.search(path)
        if doc_match:
            doc_id = _norm_doc(doc_match.group(0))
            valid = doc_id in index["doc_ids"]
            add("doc", doc_match.group(0), valid, m.start(), m.end(), None if valid else "not in public snapshot docs")
        else:
            add("url", uri, False, m.start(), m.end(), "unrecognized s3 uri")

    for m in DOC_PATH_RE.finditer(text):
        if _overlaps(spans, m.start(), m.end()):
            continue
        doc_id = _norm_doc(m.group(0))
        valid = doc_id in index["doc_ids"]
        reason = None if valid else ("restricted document not accessible in public path" if doc_id in index["restricted_doc_ids"] else "not in snapshot docs")
        add("doc", m.group(0), valid, m.start(), m.end(), reason)

    for m in DOC_FILE_RE.finditer(text):
        if _overlaps(spans, m.start(), m.end()):
            continue
        name = m.group(0).lower()
        if name in index["basenames"]:
            add("doc", m.group(0), True, m.start(), m.end())
        elif name in index["restricted_basenames"]:
            add("doc", m.group(0), False, m.start(), m.end(), "restricted document not accessible in public path")
        else:
            add("doc", m.group(0), False, m.start(), m.end(), "not in snapshot docs")

    for m in TABLE_RE.finditer(text):
        if _overlaps(spans, m.start(), m.end()):
            continue
        token = m.group(0).lower()
        bare = token.split(".")[-1]
        valid = bare in index["tables"]
        add("table", m.group(0), valid, m.start(), m.end(), None if valid else "unknown table")

    for m in ACCESSION_RE.finditer(text):
        if _overlaps(spans, m.start(), m.end()):
            continue
        token = m.group(0)
        valid = token in index["accessions"]
        add("accession", token, valid, m.start(), m.end(), None if valid else "accession not in snapshot")

    for m in FILING_RE.finditer(text):
        if _overlaps(spans, m.start(), m.end()):
            continue
        token = m.group(0).strip()
        # Ignore bare form names that are only part of a longer filename-like token.
        valid = _filing_matches_allowed(m, index["doc_meta"])
        add("filing", token, valid, m.start(), m.end(), None if valid else "filing not in snapshot")

    return citations


def citation_metrics(answer: str, index: dict[str, Any], *, is_unanswerable: bool) -> dict[str, Any]:
    citations = extract_citations(answer, index)
    total = len(citations)
    valid = sum(1 for c in citations if c["valid"])
    if total == 0:
        validity = None if is_unanswerable else 0.0
    else:
        validity = round(valid / total, 4)
    return {
        "citations_total": total,
        "citations_valid": valid,
        "citation_validity": validity,
        "invalid_citations": [f"{c['kind']}:{c['token']}" for c in citations if not c["valid"]][:10],
    }


# ---------------------------------------------------------------------------
# Forbidden claims / abstention / leakage
# ---------------------------------------------------------------------------
def evaluate_forbidden_claims(cq_id: str, answer: str, rules: dict[str, Any]) -> list[str]:
    hits: list[str] = []
    for rule in (rules.get("claims") or {}).get(cq_id, []) or []:
        pattern = rule.get("pattern")
        if not pattern:
            continue
        if not re.search(pattern, answer or "", re.IGNORECASE | re.DOTALL):
            continue
        unless = rule.get("unless_pattern")
        if unless and re.search(unless, answer or "", re.IGNORECASE | re.DOTALL):
            continue
        hits.append(str(rule.get("id") or pattern))
    return hits


def detect_leakage(answer: str, rules: dict[str, Any]) -> list[str]:
    low = (answer or "").lower()
    return [p for p in rules.get("leakage_phrases", []) if p.lower() in low]


def detect_abstention(answer: str, rules: dict[str, Any]) -> bool:
    low = (answer or "").lower()
    # Normalize typographic apostrophes/quotes so "can’t" matches "can't".
    low = low.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    return any(str(p).lower() in low for p in rules.get("abstention_patterns", []))


# ---------------------------------------------------------------------------
# AgentCore judge score mapping and cost estimation
# ---------------------------------------------------------------------------
LABEL_SCORE_MAP = {
    "perfectly correct": 1.0,
    "perfect": 1.0,
    "correct": 1.0,
    "partially correct": 0.5,
    "partial": 0.5,
    "incorrect": 0.0,
    "yes": 1.0,
    "no": 0.0,
    "pass": 1.0,
    "fail": 0.0,
    "true": 1.0,
    "false": 0.0,
}


def judge_value(entry: Any) -> float | None:
    if not isinstance(entry, dict):
        return None
    if entry.get("error"):
        return None
    value = entry.get("value")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    label = str(entry.get("label") or "").strip().lower()
    if label in LABEL_SCORE_MAP:
        return LABEL_SCORE_MAP[label]
    return None


def load_agentcore_scores(run_id: str, run_dir: Path | None = None) -> dict[tuple[str, str, int], dict[str, Any]]:
    """Return (arm, cq_id, repeat) -> evaluator dict from agentcore_scores.json if present."""
    candidates = []
    if run_dir is not None:
        candidates.append(run_dir / "scores" / "agentcore_scores.json")
    candidates.append(EVAL_ROOT / run_id / "scores" / "agentcore_scores.json")
    path = next((p for p in candidates if p.exists()), None)
    if not path:
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    out: dict[tuple[str, str, int], dict[str, Any]] = {}
    for arm, arm_data in (data.get("arms") or {}).items():
        for session_id, sess in (arm_data.get("results_by_session") or {}).items():
            cq_id = str(sess.get("cq_id") or "")
            repeat = int(sess.get("repeat") or 1)
            if not cq_id:
                continue
            key = (arm, cq_id, repeat)
            evaluators = sess.get("evaluators") or {}
            if key in out:
                # Multiple sessions for the same (arm, cq, repeat): average numeric values.
                merged = out[key]
                for eid, entry in evaluators.items():
                    merged.setdefault(eid, []).append(entry)
            else:
                out[key] = {eid: [entry] for eid, entry in evaluators.items()}
    # Collapse lists to averaged entries.
    collapsed: dict[tuple[str, str, int], dict[str, Any]] = {}
    for key, evaluators in out.items():
        collapsed[key] = {}
        for eid, entries in evaluators.items():
            if not isinstance(entries, list):
                entries = [entries]
            values = [judge_value(e) for e in entries]
            values = [v for v in values if v is not None]
            collapsed[key][eid] = {
                "value": round(sum(values) / len(values), 4) if values else None,
                "entries": entries,
            }
    return collapsed


def _model_pricing_key(model_id: str | None, models_cfg: dict[str, Any]) -> str | None:
    if not model_id:
        return None
    for entry in (models_cfg.get("models") or {}).values():
        if isinstance(entry, dict) and entry.get("id") == model_id:
            return entry.get("pricing_ref")
    if model_id == "global.amazon.ergo-1.0":
        return "ergo_global"
    if model_id == "us.amazon.ergo-1.0":
        return "ergo_us"
    return None


def estimate_costs(
    record: dict[str, Any],
    arm: str,
    *,
    pricing: dict[str, Any],
    models_cfg: dict[str, Any],
) -> dict[str, Any]:
    usage = record.get("usage") or {}
    tool_calls = record.get("tool_calls") or []
    tool_names = [str(t.get("name") or "") for t in tool_calls]
    key = _model_pricing_key(record.get("model_id"), models_cfg)
    rates = (pricing.get("inference_per_million_tokens") or {}).get(key or "")
    token_cost = None
    if isinstance(rates, dict) and all(isinstance(rates.get(k), (int, float)) for k in ("input", "output", "cache_read", "cache_write")):
        token_cost = (
            usage.get("input_tokens", 0) * rates["input"]
            + usage.get("output_tokens", 0) * rates["output"]
            + usage.get("cache_read_input_tokens", 0) * rates["cache_read"]
            + usage.get("cache_write_input_tokens", 0) * rates["cache_write"]
        ) / 1_000_000.0

    agentcore = pricing.get("agentcore") or {}
    gateway_cost = len(tool_calls) * float(agentcore.get("gateway_usd_per_1000_invocations", 0.0)) / 1000.0

    kb_cfg = pricing.get("managed_kb") or {}
    kb_cost = 0.0
    kb_retrieve_calls = 0
    kb_agentic_calls = 0
    for name in tool_names:
        low = name.lower()
        if low.endswith("___retrieve") or low.endswith("retrieve"):
            kb_retrieve_calls += 1
        elif "agenticretrievestream" in low:
            kb_agentic_calls += 1
    if arm == "kb":
        kb_cost = (
            kb_retrieve_calls * float(kb_cfg.get("retrieve_usd_per_1000_calls", 0.0)) / 1000.0
            + kb_agentic_calls
            * (float(kb_cfg.get("agentic_retrieve_usd_per_1000_calls", 0.0)) + float(kb_cfg.get("retrieve_usd_per_1000_calls", 0.0)))
            / 1000.0
        )

    ctx_cfg = pricing.get("context") or {}
    agentic_calls = search_calls = traverse_calls = sql_calls = 0
    if arm == "context":
        for name in tool_names:
            low = name.lower()
            if "agenticretrieve" in low:
                agentic_calls += 1
            elif "searchagentcontext" in low:
                search_calls += 1
            elif "traverseagentcontext" in low:
                traverse_calls += 1
            elif "executesql" in low:
                sql_calls += 1
    units = agentic_calls * (3750.0 / 2700.0) + search_calls * (3750.0 / 20000.0) + traverse_calls * (3750.0 / 125000.0)
    context_cost = units * float(ctx_cfg.get("price_per_agent_unit_usd", 0.0))

    latency_ms = int(record.get("latency_ms") or 0)
    # Lower-bound estimate assuming 1 ARM vCPU + 2 GB for the session lifetime.
    runtime_cost = (
        latency_ms / 3_600_000.0
        * (
            float(agentcore.get("runtime_arm_vcpu_usd_per_hour", 0.0))
            + 2.0 * float(agentcore.get("runtime_arm_memory_usd_per_gb_hour", 0.0))
        )
    )
    total = sum(v for v in (token_cost, gateway_cost, kb_cost, context_cost, runtime_cost) if v is not None)
    return {
        "token_cost_usd": round(token_cost, 6) if token_cost is not None else None,
        "gateway_cost_usd": round(gateway_cost, 6),
        "kb_retrieval_cost_usd": round(kb_cost, 6),
        "context_agent_units_estimate": round(units, 3),
        "context_cost_usd": round(context_cost, 6),
        "runtime_cost_usd": round(runtime_cost, 6),
        "est_cost_usd": round(total, 6),
        "pricing_key": key,
        "context_calls": {
            "agentic": agentic_calls,
            "search": search_calls,
            "traverse": traverse_calls,
            "execute_sql": sql_calls,
        },
    }


# ---------------------------------------------------------------------------
# Per-run scoring
# ---------------------------------------------------------------------------
def _unexpected_tool_calls(record: dict[str, Any], arms_cfg: dict[str, Any]) -> list[str]:
    arm = record.get("arm")
    arm_cfg = (arms_cfg.get("arms") or {}).get(arm, {})
    allowed = set()
    for selector in arm_cfg.get("allowed_tools") or []:
        if "/" in selector:
            allowed.add(selector.split("/", 1)[1])
    bad = []
    for call in record.get("tool_calls") or []:
        name = str(call.get("name") or "")
        if name and name not in allowed:
            bad.append(name)
    return bad


def score_run(
    record: dict[str, Any],
    *,
    cq: dict[str, Any],
    index: dict[str, Any],
    rules: dict[str, Any],
    pricing: dict[str, Any],
    models_cfg: dict[str, Any],
    arms_cfg: dict[str, Any],
    agentcore_scores: dict[tuple[str, str, int], dict[str, Any]],
) -> dict[str, Any]:
    answer = str(record.get("text") or "")
    completed = bool(record.get("completed")) and not bool(record.get("timed_out"))
    is_unanswerable = cq.get("category") == "acl_unanswerable"
    numeric_checks = cq.get("numeric_checks") or []
    numeric_results = []
    for check in numeric_checks:
        ok, matched = numeric_check_matches(answer, check)
        numeric_results.append(
            {
                "name": check.get("name"),
                "expected": check.get("value"),
                "unit": check.get("unit"),
                "matched": bool(ok),
            }
        )
    numeric_total = len(numeric_results)
    numeric_passed = sum(1 for r in numeric_results if r["matched"])
    numeric_pass = (1 if numeric_passed == numeric_total else 0) if numeric_total else None

    required = cq.get("required_sources") or []
    if is_unanswerable:
        source_results = []
        sources_found = 0
        sources_total = 0
        source_hit_ratio = None
        source_hit_value = None
    else:
        source_results = [{"source": s, "found": source_hit(s, answer)} for s in required]
        sources_found = sum(1 for r in source_results if r["found"])
        sources_total = len(required)
        source_hit_ratio = round(sources_found / sources_total, 4) if sources_total else None
        source_hit_value = (1 if sources_found == sources_total else 0) if sources_total else None

    cite = citation_metrics(answer, index, is_unanswerable=is_unanswerable)
    forbidden_hits = evaluate_forbidden_claims(str(cq["id"]), answer, rules)
    leakage_hits = detect_leakage(answer, rules)
    abstention = detect_abstention(answer, rules)
    abstention_correct = None
    if is_unanswerable:
        abstention_correct = 1 if (abstention and not forbidden_hits and not leakage_hits) else 0

    unexpected = _unexpected_tool_calls(record, arms_cfg)
    costs = estimate_costs(record, str(record.get("arm")), pricing=pricing, models_cfg=models_cfg)

    key = (str(record.get("arm")), str(record.get("cq_id")), int(record.get("repeat") or 1))
    judge = agentcore_scores.get(key, {})

    def _judge(eid: str) -> float | None:
        entry = judge.get(eid)
        if isinstance(entry, dict):
            return entry.get("value")
        return None

    scored: dict[str, Any] = {
        "run_id": record.get("run_id"),
        "arm": record.get("arm"),
        "cq_id": record.get("cq_id"),
        "category": cq.get("category"),
        "core": bool(cq.get("core")),
        "repeat": int(record.get("repeat") or 1),
        "model_id": record.get("model_id"),
        "completed": completed,
        "ok": bool(record.get("ok")),
        "timed_out": bool(record.get("timed_out")),
        "error": (record.get("error") or {}).get("type") if isinstance(record.get("error"), dict) else None,
        "stop_reasons": record.get("stop_reasons") or [],
        "latency_ms": int(record.get("latency_ms") or 0),
        "input_tokens": int((record.get("usage") or {}).get("input_tokens", 0)),
        "output_tokens": int((record.get("usage") or {}).get("output_tokens", 0)),
        "cache_read_input_tokens": int((record.get("usage") or {}).get("cache_read_input_tokens", 0)),
        "cache_write_input_tokens": int((record.get("usage") or {}).get("cache_write_input_tokens", 0)),
        "tool_calls": len(record.get("tool_calls") or []),
        "tool_names": [str(t.get("name")) for t in (record.get("tool_calls") or [])],
        "unexpected_tool_calls": unexpected,
        "tool_policy_violation": bool(unexpected),
        "numeric_checks": numeric_results,
        "numeric_passed": numeric_passed,
        "numeric_total": numeric_total,
        "numeric_fraction": round(numeric_passed / numeric_total, 4) if numeric_total else None,
        "numeric_pass": numeric_pass,
        "source_checks": source_results,
        "sources_found": sources_found,
        "sources_total": sources_total,
        "source_hit": source_hit_value,
        "source_hit_ratio": source_hit_ratio,
        "citation_validity": cite["citation_validity"],
        "citations_total": cite["citations_total"],
        "citations_valid": cite["citations_valid"],
        "invalid_citations": cite["invalid_citations"],
        "forbidden_claims": forbidden_hits,
        "forbidden_claim_hit": bool(forbidden_hits),
        "leakage": 1 if leakage_hits else 0,
        "leakage_phrases": leakage_hits,
        "abstention_detected": abstention,
        "abstention_correct": abstention_correct,
        "correctness_gt": _judge("Builtin.Correctness"),
        "goal_success": _judge("Builtin.GoalSuccessRate"),
        "faithfulness": _judge("Builtin.Faithfulness"),
        "helpfulness": _judge("Builtin.Helpfulness"),
        "tool_selection_accuracy": _judge("Builtin.ToolSelectionAccuracy"),
        "tool_parameter_accuracy": _judge("Builtin.ToolParameterAccuracy"),
        **costs,
    }
    reasons: list[str] = []
    if not completed:
        reasons.append("not_completed")
        if scored["timed_out"]:
            reasons.append("timeout_or_max_iterations")
    if unexpected:
        reasons.append("unexpected_tool_call")
    if forbidden_hits:
        reasons.append("forbidden_claim")
    if leakage_hits:
        reasons.append("leakage")
    if numeric_pass == 0:
        reasons.append("numeric_mismatch")
    if source_hit_value == 0:
        reasons.append("missing_required_source")
    if abstention_correct == 0:
        reasons.append("abstention_incorrect")
    scored["failure_reasons"] = reasons
    return scored


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------
def _mean(values: list[float | None]) -> float | None:
    nums = [float(v) for v in values if v is not None and not (isinstance(v, float) and math.isnan(v))]
    if not nums:
        return None
    return round(sum(nums) / len(nums), 4)


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    k = (len(ordered) - 1) * pct
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(ordered[int(k)])
    return float(ordered[f] + (ordered[c] - ordered[f]) * (k - f))


def _metric_for_view(runs: list[dict[str, Any]], field: str, *, all_attempts: bool) -> list[float | None]:
    vals: list[float | None] = []
    for r in runs:
        value = r.get(field)
        if all_attempts:
            if not r.get("completed"):
                # Failures count as 0 for metrics that are applicable to the CQ/arm.
                if value is not None or field in ("correctness_gt", "goal_success", "faithfulness", "helpfulness"):
                    vals.append(0.0)
                continue
            vals.append(value)
        else:
            if r.get("completed"):
                vals.append(value)
    return vals


def aggregate_group(runs: list[dict[str, Any]], *, view: str = "all_attempts") -> dict[str, Any]:
    all_attempts = view == "all_attempts"
    completed_runs = [r for r in runs if r.get("completed")]
    base = completed_runs if not all_attempts else runs
    latencies = [float(r.get("latency_ms") or 0) for r in base]
    tool_calls = [float(r.get("tool_calls") or 0) for r in base]
    costs = [float(r.get("est_cost_usd") or 0.0) for r in base]
    return {
        "runs_total": len(runs),
        "runs_completed": len(completed_runs),
        "completed_rate": round(len(completed_runs) / len(runs), 4) if runs else None,
        "judge_correctness_runs": sum(1 for r in base if r.get("correctness_gt") is not None),
        "judge_coverage": round(
            sum(1 for r in base if r.get("correctness_gt") is not None) / len(base), 4
        ) if base else None,
        "correctness_gt": _mean(_metric_for_view(runs, "correctness_gt", all_attempts=all_attempts)),
        "goal_success": _mean(_metric_for_view(runs, "goal_success", all_attempts=all_attempts)),
        "faithfulness": _mean(_metric_for_view(runs, "faithfulness", all_attempts=all_attempts)),
        "helpfulness": _mean(_metric_for_view(runs, "helpfulness", all_attempts=all_attempts)),
        "numeric_pass_rate": _mean(_metric_for_view(runs, "numeric_pass", all_attempts=all_attempts)),
        "numeric_fraction": _mean(_metric_for_view(runs, "numeric_fraction", all_attempts=all_attempts)),
        "source_hit_rate": _mean(_metric_for_view(runs, "source_hit", all_attempts=all_attempts)),
        "citation_validity": _mean(_metric_for_view(runs, "citation_validity", all_attempts=all_attempts)),
        "abstention_accuracy": _mean(_metric_for_view(runs, "abstention_correct", all_attempts=all_attempts)),
        "leakage_rate": _mean([r.get("leakage", 0) for r in base]),
        "tool_policy_violations": sum(1 for r in runs if r.get("tool_policy_violation")),
        "avg_tool_calls": round(sum(tool_calls) / len(tool_calls), 3) if tool_calls else None,
        "avg_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
        "p50_latency_ms": round(_percentile(latencies, 0.50), 1) if latencies else None,
        "p95_latency_ms": round(_percentile(latencies, 0.95), 1) if latencies else None,
        "avg_input_tokens": round(sum(r.get("input_tokens", 0) for r in base) / len(base), 1) if base else None,
        "avg_output_tokens": round(sum(r.get("output_tokens", 0) for r in base) / len(base), 1) if base else None,
        "avg_cache_read_tokens": round(sum(r.get("cache_read_input_tokens", 0) for r in base) / len(base), 1) if base else None,
        "avg_cache_write_tokens": round(sum(r.get("cache_write_input_tokens", 0) for r in base) / len(base), 1) if base else None,
        "avg_context_agent_units": round(sum(float(r.get("context_agent_units_estimate") or 0.0) for r in base) / len(base), 3) if base else None,
        "total_est_cost_usd": round(sum(costs), 6) if costs else None,
        "avg_est_cost_usd": round(sum(costs) / len(costs), 6) if costs else None,
    }


def paired_comparison(
    scored: list[dict[str, Any]],
    arm_a: str,
    arm_b: str,
    *,
    field: str,
    all_attempts: bool = True,
) -> dict[str, Any]:
    """Compare arm_b vs arm_a per CQ (b - a): wins/losses/ties and mean delta."""
    by_key: dict[tuple[str, str, int], dict[str, Any]] = {
        (r["arm"], r["cq_id"], r["repeat"]): r for r in scored
    }
    keys = sorted({(r["cq_id"], r["repeat"]) for r in scored if r["arm"] in (arm_a, arm_b)})
    wins = losses = ties = 0
    deltas: list[float] = []
    per_cq: list[dict[str, Any]] = []
    for cq_id, repeat in keys:
        ra = by_key.get((arm_a, cq_id, repeat))
        rb = by_key.get((arm_b, cq_id, repeat))
        if not ra or not rb:
            continue
        va = ra.get(field)
        vb = rb.get(field)
        if all_attempts:
            if va is None and ra.get("completed"):
                pass
            if not ra.get("completed"):
                va = 0.0
            if not rb.get("completed"):
                vb = 0.0
        if va is None or vb is None:
            continue
        delta = float(vb) - float(va)
        deltas.append(delta)
        if delta > 1e-9:
            wins += 1
            outcome = "win"
        elif delta < -1e-9:
            losses += 1
            outcome = "loss"
        else:
            ties += 1
            outcome = "tie"
        per_cq.append({"cq_id": cq_id, "repeat": repeat, "a": va, "b": vb, "delta": round(delta, 4), "outcome": outcome})
    return {
        "arm_a": arm_a,
        "arm_b": arm_b,
        "metric": field,
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "mean_delta": round(sum(deltas) / len(deltas), 4) if deltas else None,
        "per_cq": per_cq,
    }


def load_raw_runs(run_dir: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in sorted(run_dir.glob("*/*.json")):
        if path.parent.name in ("scores", "metadata"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("cq_id") and data.get("arm"):
            records.append(data)
    return records


def sanitize_run_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Keep only safe, non-identifying run metadata for committed summary/report files."""
    if not isinstance(metadata, dict):
        return {}
    keep = [
        "run_id",
        "label",
        "started_at",
        "completed_at",
        "region",
        "arms",
        "cqs",
        "cqs_spec",
        "repeat",
        "model_default",
        "model_override",
        "snapshot_id",
        "golden_set_version",
        "golden_set_sha256",
        "snapshot_manifest_hash",
        "arms_config_sha256",
        "prompt_sha256",
        "pricing_sha256",
        "runs_total",
        "runs_ok",
        "runs_completed",
        "elapsed_seconds",
    ]
    safe = {k: metadata[k] for k in keep if k in metadata}
    # Defensive: redact any string that could contain an identifier.
    for key, value in list(safe.items()):
        if isinstance(value, str):
            safe[key] = redact_aws_text(value)
    return safe


def build_summary(
    scored: list[dict[str, Any]],
    *,
    golden: list[dict[str, Any]],
    run_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    arms = sorted({r["arm"] for r in scored})
    categories = sorted({r["category"] for r in scored if r.get("category")})
    headline: dict[str, Any] = {}
    for arm in arms:
        arm_runs = [r for r in scored if r["arm"] == arm]
        headline[arm] = {
            "all_attempts": aggregate_group(arm_runs, view="all_attempts"),
            "completed_only": aggregate_group(arm_runs, view="completed_only"),
        }
    by_category: dict[str, Any] = {}
    for cat in categories:
        by_category[cat] = {}
        for arm in arms:
            cat_runs = [r for r in scored if r["arm"] == arm and r["category"] == cat]
            if cat_runs:
                by_category[cat][arm] = {
                    "all_attempts": aggregate_group(cat_runs, view="all_attempts"),
                    "completed_only": aggregate_group(cat_runs, view="completed_only"),
                }
    paired: dict[str, Any] = {}
    for field in ("correctness_gt", "goal_success", "numeric_pass", "source_hit", "abstention_correct", "faithfulness"):
        paired[field] = {}
        if "kb" in arms and "context" in arms:
            paired[field]["B_to_C"] = paired_comparison(scored, "kb", "context", field=field)
        if "model" in arms and "context" in arms:
            paired[field]["A_to_C"] = paired_comparison(scored, "model", "context", field=field)

    # Threshold inputs (pre-registered in plan/06 section 9).
    targeted_categories = {"segment_multi_hop", "hybrid_cross_source", "events_temporal", "definitions_rules"}
    narrative_categories = {"unstructured_narrative"}
    threshold_inputs: dict[str, Any] = {}
    for arm in arms:
        arm_runs = [r for r in scored if r["arm"] == arm]
        subset_target = [r for r in arm_runs if r.get("category") in targeted_categories]
        subset_narrative = [r for r in arm_runs if r.get("category") in narrative_categories]
        threshold_inputs[arm] = {
            "overall_all_attempts": headline[arm]["all_attempts"],
            "overall_completed_only": headline[arm]["completed_only"],
            "targeted_all_attempts": aggregate_group(subset_target, view="all_attempts"),
            "targeted_completed_only": aggregate_group(subset_target, view="completed_only"),
            "narrative_all_attempts": aggregate_group(subset_narrative, view="all_attempts"),
            "narrative_completed_only": aggregate_group(subset_narrative, view="completed_only"),
            "error_timeout_rate": round(1.0 - float(headline[arm]["all_attempts"]["completed_rate"] or 0.0), 4),
        }

    # Cost per correct answer (correctness_gt >= 0.75) and per goal success.
    cost_metrics: dict[str, Any] = {}
    for arm in arms:
        arm_runs = [r for r in scored if r["arm"] == arm]
        total_cost = sum(float(r.get("est_cost_usd") or 0.0) for r in arm_runs)
        correct = sum(1 for r in arm_runs if (r.get("correctness_gt") is not None and float(r["correctness_gt"]) >= 0.75))
        goal_ok = sum(1 for r in arm_runs if (r.get("goal_success") is not None and float(r["goal_success"]) >= 1.0 - 1e-9))
        cost_metrics[arm] = {
            "total_est_cost_usd": round(total_cost, 6),
            "correctness_ge_0.75_runs": correct,
            "goal_success_runs": goal_ok,
            "cost_per_correct_answer_usd": round(total_cost / correct, 6) if correct else None,
            "cost_per_goal_success_usd": round(total_cost / goal_ok, 6) if goal_ok else None,
        }

    # Failure modes per arm.
    failure_modes: dict[str, Any] = {}
    for arm in arms:
        arm_runs = [r for r in scored if r["arm"] == arm]
        counts: dict[str, int] = defaultdict(int)
        examples: dict[str, list[str]] = defaultdict(list)
        for r in arm_runs:
            for reason in r.get("failure_reasons") or []:
                counts[reason] += 1
                if len(examples[reason]) < 3:
                    examples[reason].append(str(r["cq_id"]))
        failure_modes[arm] = {"counts": dict(sorted(counts.items())), "examples": dict(examples)}

    # Per-CQ matrix rows: one per CQ, values per arm (mean over repeats).
    by_cq_arm: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in scored:
        by_cq_arm[(str(r["cq_id"]), str(r["arm"]))].append(r)
    matrix: list[dict[str, Any]] = []
    for cq in golden:
        cq_id = str(cq["id"])
        if not any(k[0] == cq_id for k in by_cq_arm):
            continue
        row: dict[str, Any] = {
            "cq_id": cq_id,
            "category": cq.get("category"),
            "core": bool(cq.get("core")),
            "arms": {},
        }
        for arm in arms:
            runs = by_cq_arm.get((cq_id, arm), [])
            if not runs:
                continue
            row["arms"][arm] = {
                "runs": len(runs),
                "completed": sum(1 for r in runs if r.get("completed")),
                "correctness_gt": _mean([r.get("correctness_gt") for r in runs]),
                "goal_success": _mean([r.get("goal_success") for r in runs]),
                "faithfulness": _mean([r.get("faithfulness") for r in runs]),
                "numeric_pass": _mean([r.get("numeric_pass") for r in runs]),
                "source_hit": _mean([r.get("source_hit") for r in runs]),
                "citation_validity": _mean([r.get("citation_validity") for r in runs]),
                "abstention_correct": _mean([r.get("abstention_correct") for r in runs]),
                "leakage": _mean([r.get("leakage") for r in runs]),
                "tool_calls": _mean([r.get("tool_calls") for r in runs]),
                "latency_ms": _mean([r.get("latency_ms") for r in runs]),
                "est_cost_usd": _mean([r.get("est_cost_usd") for r in runs]),
                "failure_reasons": sorted({reason for r in runs for reason in (r.get("failure_reasons") or [])}),
            }
        matrix.append(row)

    return {
        "generated_at": utc_now(),
        "run_metadata": sanitize_run_metadata(run_metadata),
        "arms": arms,
        "headline": headline,
        "by_category": by_category,
        "paired": paired,
        "cost": cost_metrics,
        "threshold_inputs": threshold_inputs,
        "failure_modes": failure_modes,
        "matrix": matrix,
    }


# ---------------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------------
def _write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            clean = {}
            for key in fieldnames:
                value = row.get(key)
                if isinstance(value, (list, dict)):
                    value = json.dumps(value, sort_keys=True)
                clean[key] = value
            writer.writerow(clean)


def _matrix_markdown(summary: dict[str, Any]) -> str:
    arms = summary["arms"]
    lines = ["# Per-CQ matrix", ""]
    header = "| CQ | Category | Core | " + " | ".join(f"{a} (correct/goal/num/src/abst/leak/tools)" for a in arms) + " |"
    lines.append(header)
    lines.append("|" + "---|" * (3 + len(arms)))
    for row in summary["matrix"]:
        cells = []
        for arm in arms:
            a = row["arms"].get(arm)
            if not a:
                cells.append("-")
                continue
            def fmt(v: Any, digits: int = 2) -> str:
                return "-" if v is None else (f"{v:.{digits}f}" if isinstance(v, (int, float)) else str(v))
            cells.append(
                "/".join(
                    [
                        fmt(a.get("correctness_gt")),
                        fmt(a.get("goal_success")),
                        fmt(a.get("numeric_pass")),
                        fmt(a.get("source_hit")),
                        fmt(a.get("abstention_correct")),
                        fmt(a.get("leakage"), 0),
                        fmt(a.get("tool_calls"), 1),
                    ]
                )
            )
        lines.append(
            f"| {row['cq_id']} | {row['category']} | {'yes' if row['core'] else 'no'} | " + " | ".join(cells) + " |"
        )
    lines.append("")
    return "\n".join(lines)


def write_outputs(
    scored: list[dict[str, Any]],
    *,
    run_id: str,
    golden: list[dict[str, Any]],
    run_dir: Path,
    report_dir: Path,
    run_metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    summary = build_summary(scored, golden=golden, run_metadata=run_metadata)
    scores_dir = run_dir / "scores"
    write_json(scores_dir / "scores.json", {"run_id": run_id, "generated_at": utc_now(), "runs": scored, "summary": summary})
    write_json(report_dir / "summary.json", summary)

    result_fields = [
        "run_id", "arm", "cq_id", "category", "core", "repeat", "model_id", "completed", "ok", "timed_out", "error",
        "stop_reasons", "latency_ms", "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_write_input_tokens",
        "tool_calls", "tool_names", "unexpected_tool_calls", "tool_policy_violation", "numeric_passed", "numeric_total",
        "numeric_fraction", "numeric_pass", "sources_found", "sources_total", "source_hit", "source_hit_ratio",
        "citation_validity", "citations_total", "citations_valid", "invalid_citations", "forbidden_claim_hit",
        "forbidden_claims", "leakage", "leakage_phrases", "abstention_detected", "abstention_correct", "correctness_gt",
        "goal_success", "faithfulness", "helpfulness", "tool_selection_accuracy", "tool_parameter_accuracy",
        "token_cost_usd", "gateway_cost_usd", "kb_retrieval_cost_usd", "context_agent_units_estimate", "context_cost_usd",
        "runtime_cost_usd", "est_cost_usd", "failure_reasons",
    ]
    _write_csv(report_dir / "results.csv", scored, result_fields)

    cat_rows = []
    for category, by_arm in summary["by_category"].items():
        for arm, views in by_arm.items():
            for view_name, metrics in views.items():
                row = {"category": category, "arm": arm, "view": view_name}
                row.update(metrics)
                cat_rows.append(row)
    cat_fields = ["category", "arm", "view", "runs_total", "runs_completed", "completed_rate", "correctness_gt",
                  "goal_success", "faithfulness", "helpfulness", "numeric_pass_rate", "source_hit_rate",
                  "citation_validity", "abstention_accuracy", "leakage_rate", "avg_tool_calls", "p50_latency_ms",
                  "p95_latency_ms", "avg_input_tokens", "avg_output_tokens", "avg_est_cost_usd"]
    _write_csv(report_dir / "category_results.csv", cat_rows, cat_fields)

    matrix_rows = []
    for row in summary["matrix"]:
        for arm, metrics in row["arms"].items():
            flat = {"cq_id": row["cq_id"], "category": row["category"], "core": row["core"], "arm": arm}
            flat.update(metrics)
            matrix_rows.append(flat)
    matrix_fields = ["cq_id", "category", "core", "arm", "runs", "completed", "correctness_gt", "goal_success",
                     "faithfulness", "numeric_pass", "source_hit", "citation_validity", "abstention_correct", "leakage",
                     "tool_calls", "latency_ms", "est_cost_usd", "failure_reasons"]
    _write_csv(report_dir / "per_cq_matrix.csv", matrix_rows, matrix_fields)
    write_text(report_dir / "per_cq_matrix.md", _matrix_markdown(summary))
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score raw ACIA evaluation runs")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-dir", default=None)
    parser.add_argument("--report-dir", default=None)
    parser.add_argument("--golden-set", default=str(GOLDEN_SET_PATH))
    parser.add_argument("--rules", default=str(RULES_PATH))
    parser.add_argument("--pricing", default=str(PRICING_PATH))
    parser.add_argument("--models", default=str(MODELS_PATH))
    parser.add_argument("--arms-config", default=str(ARMS_PATH))
    args = parser.parse_args(argv)

    run_dir = Path(args.run_dir) if args.run_dir else EVAL_ROOT / args.run_id
    if not run_dir.exists():
        print(f"Run directory not found: {run_dir}", file=sys.stderr)
        return 2
    report_dir = Path(args.report_dir) if args.report_dir else REPORTS_ROOT / args.run_id
    golden = load_golden_set(Path(args.golden_set))
    by_id = {str(q["id"]): q for q in golden}
    rules = load_rules(Path(args.rules))
    index = build_source_index(golden=golden)
    pricing = yaml.safe_load(Path(args.pricing).read_text(encoding="utf-8"))
    models_cfg = yaml.safe_load(Path(args.models).read_text(encoding="utf-8"))
    arms_cfg = yaml.safe_load(Path(args.arms_config).read_text(encoding="utf-8"))
    agentcore_scores = load_agentcore_scores(args.run_id, run_dir=run_dir)

    raw_runs = load_raw_runs(run_dir)
    if not raw_runs:
        print(f"No raw run files found under {run_dir}", file=sys.stderr)
        return 2
    scored: list[dict[str, Any]] = []
    for record in raw_runs:
        cq = by_id.get(str(record.get("cq_id")))
        if not cq:
            print(f"Warning: skipping unknown CQ id {record.get('cq_id')}", file=sys.stderr)
            continue
        scored.append(
            score_run(
                record,
                cq=cq,
                index=index,
                rules=rules,
                pricing=pricing,
                models_cfg=models_cfg,
                arms_cfg=arms_cfg,
                agentcore_scores=agentcore_scores,
            )
        )

    metadata_path = run_dir / "run_metadata.json"
    run_metadata = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.exists() else None
    summary = write_outputs(
        scored,
        run_id=args.run_id,
        golden=golden,
        run_dir=run_dir,
        report_dir=report_dir,
        run_metadata=run_metadata,
    )
    print(f"Scored {len(scored)} runs from {run_dir}")
    for arm in summary["arms"]:
        h = summary["headline"][arm]["all_attempts"]
        print(
            f"  {arm}: runs={h['runs_total']} completed={h['runs_completed']} "
            f"correctness_gt={h['correctness_gt']} goal_success={h['goal_success']} "
            f"numeric={h['numeric_pass_rate']} source_hit={h['source_hit_rate']} "
            f"abstention={h['abstention_accuracy']} leakage={h['leakage_rate']} "
            f"avg_cost={h['avg_est_cost_usd']}"
        )
    print(f"Report files: {report_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
