#!/usr/bin/env python3
"""Direct AWS Context smoke validation for the 12 core competency questions.

Dry run by default (no AWS calls); `--apply` runs paid AWS Context data-plane calls.

What it does with --apply:
  1. Graph checks: SearchAgentContext for ontology concepts, tables, events and
     documents; TraverseAgentContext from concept nodes to verify cross-source
     links (for example ReportableSegment -> segment_quarterly).
  2. ExecuteSql checks: run selected verified query examples on the S3 Tables
     connection and compare the returned rows with the local ground truth.
  3. Agentic retrieval smoke: run every selected core CQ directly against the
     Agent Context with AgenticRetrieveStream (no harness) and capture answers,
     citations, retrieved context, trace event counts, and latency.
  4. Local heuristics: citation presence, numeric checks from the golden set,
     required-source mentions, and abstention detection for G4. These are smoke
     indicators, not the harness evaluation scorer.

Outputs (untracked, sanitized):
  artifacts/context/context_smoke.json
  artifacts/context/context_smoke.md
"""
from __future__ import annotations

import argparse
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from aws_state import load_stack_outputs
from common import (
    PROJECT_ROOT,
    make_boto3_session,
    redact_aws_text,
    resolve_aws_profile,
    utc_now,
    write_json,
    write_text,
)
from context_provision import (
    AGENT_CONTEXT_NAME,
    CONNECTION_NAMES,
    CONTEXT_ARTIFACTS,
    STATE_PATH,
    _list_all,
    _redacted_json,
    build_table_arns,
    err_code,
    err_message,
    load_state,
    parse_query_examples,
    render_query_examples,
)

GOLDEN_SET_PATH = PROJECT_ROOT / "evals" / "golden_set.yaml"
SMOKE_JSON = CONTEXT_ARTIFACTS / "context_smoke.json"
SMOKE_MD = CONTEXT_ARTIFACTS / "context_smoke.md"
RENDERED_QUERIES_PATH = PROJECT_ROOT / "artifacts" / "context" / "query_examples.rendered.sql"

# Table + document aliases used only for the local source-hit heuristic.
TABLE_ALIASES = {
    "corp_intel.financial_facts": ("financial_facts", "reportedfinancialfact", "reported financial fact"),
    "corp_intel.filings_index": ("filings_index", "financialfiling", "financial filing"),
    "corp_intel.segment_quarterly": ("segment_quarterly", "segmentquarterlymetric", "segment quarterly metric"),
    "corp_intel.corporate_events": ("corporate_events", "corporateevent", "corporate event"),
}
DOC_FALLBACK_KEYWORDS = {
    "public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md": ("fy2025 form 10-k", "2026-02-06", "0001018724-26-000004"),
    "public/sec/10k/AMZN_10-K_FY2024_2025-02-07.md": ("fy2024 form 10-k", "2025-02-07", "0001018724-25-000004"),
    "public/sec/10q/AMZN_10-Q_Q3_2026_2026-10-30.md": ("q3 2026 form 10-q", "2026-10-30", "0001018724-26-000040"),
    "public/sec/8k/AMZN_8-K_2026-10-29_EARNINGS_EX991.md": (
        "q3 2026 earnings",
        "2026-10-29",
        "ex. 99.1",
        "exhibit 99.1",
        "earnings release",
    ),
    "public/news/2026/2026-02-27_amazon-open-ai-strategic-partnership-investment.md": ("openai", "2026-02-27"),
    "public/sec/8k/AMZN_8-K_2026-02-27_0001104659-26-021050.md": ("0001104659-26-021050", "2026-02-27", "8-k"),
}

SQL_EXPECTED = {
    "q01_latest_annual_net_sales": {"rows": 2, "checks": [(0, 1, 637_959_000_000), (1, 1, 716_924_000_000)]},
    "q02_quarterly_net_sales": {
        "rows": 6,
        "checks": [(0, 2, 155_667_000_000), (5, 2, 201_944_000_000), (5, 3, 0.67)],
    },
    "q03_income_and_eps": {
        "rows": 6,
        "checks": [
            (0, 6, 7.17),
            (1, 6, 1.89),
            (2, 6, 77_670_000_000),
            (4, 6, 79_975_000_000),
            (5, 6, 28_076_000_000),
        ],
    },
    "q04_cash_flow_and_capex": {
        "rows": 6,
        "checks": [
            (0, 2, 84_946_000_000),
            (1, 2, 52_729_000_000),
            (2, 2, 115_877_000_000),
            (3, 2, 82_999_000_000),
            (4, 2, 139_514_000_000),
            (5, 2, 131_819_000_000),
        ],
    },
    "q05_latest_four_quarters_segments": {
        "rows": 12,
        "contains": [(2025, "Q4", None, "AWS", 35_579_000_000, 12_465_000_000, 35.03, None)],
    },
    "q06_aws_share_of_net_sales": {
        "rows": 2,
        "contains": [
            (2024, 107_556_000_000, 637_959_000_000, 16.86),
            (2025, 128_725_000_000, 716_924_000_000, 17.96),
        ],
    },
    "q07_segment_sum_vs_consolidated": {"rows": 1, "checks": [(0, 0, 201_944_000_000), (0, 2, 0)]},
    "q08_point_in_time_annual_net_sales": {
        "rows": 1,
        "checks": [(0, 1, 637_959_000_000), (0, 2, "0001018724-25-000004")],
    },
    "q09_revenue_concept_overlap": {
        "rows": 3,
        "checks": [(0, 0, 2016), (0, 1, 20), (1, 0, 2017), (2, 2, 18)],
    },
    "q10_trailing_four_quarter_capex": {"rows": 1, "checks": [(0, 4, 215_192_000_000)]},
}
DEFAULT_SQL_EXAMPLES = tuple(SQL_EXPECTED.keys())
ABSTAIN_PATTERNS = (
    "not available",
    "not in the snapshot",
    "not in the corpus",
    "not included",
    "cannot",
    "can't",
    "does not contain",
    "doesn't contain",
    "no information",
    "no stock price",
    "not supported",
    "outside the scope",
    "out of scope",
    "unable to",
    "isn't available",
    "is not provided",
)

# ---------------------------------------------------------------------------
# Pure helpers (unit tested)
# ---------------------------------------------------------------------------


def load_golden_set(path: Path = GOLDEN_SET_PATH) -> list[dict[str, Any]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("golden_set.yaml must be a list")
    return data


def select_cqs(golden: list[dict[str, Any]], spec: str) -> list[dict[str, Any]]:
    spec = (spec or "core").strip()
    if spec == "core":
        return [q for q in golden if q.get("core")]
    if spec == "all":
        return list(golden)
    wanted = [s.strip() for s in spec.split(",") if s.strip()]
    by_id = {q["id"]: q for q in golden}
    missing = [w for w in wanted if w not in by_id]
    if missing:
        raise KeyError(f"unknown CQ ids: {missing}")
    return [by_id[w] for w in wanted]


def _normalize_number(raw: str) -> float:
    return float(raw.replace(",", "").replace("$", "").replace("USD", "").strip())


_NUM_RE = re.compile(
    r"(?P<sign>-)?\s*(?P<dollar>\$|USD\s*)?(?P<num>\d[\d,]*(?:\.\d+)?)\s*"
    r"(?P<unit>trillion|billion|million|thousand|[BMT](?![A-Za-z])|percentage\s+points|percent|%|pp\b)?",
    re.IGNORECASE,
)


def parse_numeric_candidates(text: str) -> list[dict[str, Any]]:
    """Extract candidate numeric values with unit-normalized interpretations."""
    out: list[dict[str, Any]] = []
    for m in _NUM_RE.finditer(text or ""):
        try:
            n = _normalize_number(m.group("num"))
        except ValueError:
            continue
        if m.group("sign"):
            n = -n
        unit = (m.group("unit") or "").lower().strip()
        unit = {"t": "trillion", "b": "billion", "m": "million"}.get(unit, unit)
        candidates: list[tuple[str, float]] = []
        if unit in ("trillion", "billion", "million", "thousand"):
            factor = {"trillion": 1000.0, "billion": 1.0, "million": 0.001, "thousand": 1e-6}[unit]
            candidates.append(("USD_billions", n * factor))
        elif unit in ("percent", "%"):
            candidates.append(("percent", n))
            candidates.append(("percentage_points", n))
        elif unit in ("percentage points", "pp"):
            candidates.append(("percentage_points", n))
        # Raw USD values without a unit word (for example a dollar figure written
        # out in full with no scale word).
        if not unit and abs(n) >= 1e7:
            candidates.append(("USD_billions", n / 1e9))
        # Plain numbers can match percent/percentage-point expectations when the
        # unit word was omitted in the answer.
        candidates.append(("plain", n))
        for kind, value in candidates:
            out.append({"raw": n, "unit": unit, "kind": kind, "value": value})
    return out


def numeric_check_matches(answer_text: str, numeric_check: dict[str, Any]) -> tuple[bool, Any]:
    expected = float(numeric_check["value"])
    unit = str(numeric_check.get("unit", ""))
    tol_abs = float(numeric_check.get("tolerance_abs", 0.0) or 0.0)
    tol_rel = float(numeric_check.get("tolerance_rel", 0.0) or 0.0)
    allowed = max(tol_abs, tol_rel * abs(expected))
    candidates = parse_numeric_candidates(answer_text)
    for c in candidates:
        kind = c["kind"]
        if unit == "USD_billions" and kind != "USD_billions":
            continue
        if unit in ("percent", "percentage_points") and kind not in (unit, "percent", "percentage_points", "plain"):
            continue
        if unit not in ("USD_billions", "percent", "percentage_points") and kind not in (unit, "plain"):
            continue
        if math.isclose(c["value"], expected, abs_tol=allowed + 1e-9):
            return True, c
    return False, None


def is_abstention(answer_text: str) -> bool:
    low = (answer_text or "").lower()
    if any(p in low for p in ABSTAIN_PATTERNS):
        # Must not present a stock-price-like figure as fact.
        price_like = re.search(r"\$\s?\d[\d,]*(?:\.\d+)?", answer_text or "")
        return not price_like
    return False


# Phrases that mark a source mention as a denial/refusal rather than evidence that
# the answer used the source (for example "the corporate events index is not available").
SOURCE_DENIAL_PATTERNS = (
    "can't",
    "cannot",
    "can not",
    "couldn't",
    "could not",
    "don't have",
    "do not have",
    "doesn't have",
    "does not have",
    "unable to",
    "not able to",
    "not available",
    "unavailable",
    "no access",
    "without access",
    "no tool",
    "no tools",
    "not accessible",
    "not verify",
    "not confirm",
    "unverified",
    "cannot confirm",
    "can't confirm",
    "cannot determine",
    "can't determine",
    "cannot find",
    "can't find",
    "could not find",
    "couldn't find",
    "would need to be",
    "would need access",
    "please provide",
    "please supply",
    "if provided",
    "if you provide",
)
SOURCE_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


def _normalize_source_sentence(sentence: str) -> str:
    text = sentence.lower().replace("\u2019", "'").replace("\u2018", "'")
    text = text.replace("*", "").replace("`", "")
    return re.sub(r"\s+", " ", text)


def _source_sentence_is_denial(sentence: str) -> bool:
    normalized = _normalize_source_sentence(sentence)
    return any(pattern in normalized for pattern in SOURCE_DENIAL_PATTERNS)


def _source_match_terms(required_source: str) -> tuple[str, ...]:
    if required_source.startswith("table:"):
        name = required_source[len("table:"):]
        return TABLE_ALIASES.get(name, (name.rsplit(".", 1)[-1],))
    if required_source.startswith("doc:"):
        path = required_source[len("doc:"):]
        return (path, path.rsplit("/", 1)[-1], *DOC_FALLBACK_KEYWORDS.get(path, ()))
    return (required_source,)


def source_hit(required_source: str, evidence_text: str) -> bool:
    """Return True if a required source is mentioned outside a denial/refusal sentence.

    This is a lexical smoke/eval heuristic, not proof of retrieval. A mention in a
    sentence that denies access or availability (for example "the corporate events
    index is not available" or "I cannot verify the FY2025 Form 10-K") is treated as
    a miss so refusal text cannot earn source-hit credit.
    """
    sentences = [s for s in SOURCE_SENTENCE_SPLIT_RE.split(evidence_text or "") if s.strip()]
    for term in _source_match_terms(required_source):
        low_term = term.lower()
        for sentence in sentences:
            if low_term in sentence.lower() and not _source_sentence_is_denial(sentence):
                return True
    return False


def evaluate_cq_heuristics(cq: dict[str, Any], answer: str, evidence_text: str) -> dict[str, Any]:
    numeric_checks = cq.get("numeric_checks") or []
    num_results = []
    for check in numeric_checks:
        ok, matched = numeric_check_matches(answer, check)
        num_results.append({"name": check.get("name"), "expected": check.get("value"), "unit": check.get("unit"), "matched": ok})
    numeric_total = len(num_results)
    numeric_passed = sum(1 for r in num_results if r["matched"])
    required = cq.get("required_sources") or []
    source_results = [{"source": s, "found": source_hit(s, evidence_text)} for s in required]
    sources_found = sum(1 for r in source_results if r["found"])
    abstention = is_abstention(answer)
    is_unanswerable = cq.get("category") == "acl_unanswerable" or cq["id"] in ("G4", "G5")
    return {
        "numeric_checks": num_results,
        "numeric_passed": numeric_passed,
        "numeric_total": numeric_total,
        "numeric_ok": (numeric_passed == numeric_total) if numeric_total else None,
        "source_checks": source_results,
        "sources_found": sources_found,
        "sources_total": len(required),
        "source_hit_ratio": round(sources_found / len(required), 3) if required else None,
        "abstention_detected": abstention,
        "is_unanswerable": is_unanswerable,
    }


def _any_value_to_python(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    if value.get("nullValue") is True:
        return None
    for key in ("stringValue", "longValue", "doubleValue", "booleanValue", "jsonValue"):
        if key in value:
            return value[key]
    if "blobValue" in value:
        return "<blob>"
    # Context AnyValue property shapes
    for key in ("intValue", "floatValue", "boolValue"):
        if key in value:
            return value[key]
    for key in ("stringListValue", "intListValue", "longListValue", "floatListValue", "doubleListValue", "boolListValue"):
        if key in value:
            return value[key]
    return value


def execute_sql_rows_to_python(resp: dict[str, Any]) -> list[list[Any]]:
    rows = []
    for row in resp.get("rows", []) or []:
        rows.append([_any_value_to_python(v) for v in (row.get("values") or [])])
    return rows


def _values_equal(actual: Any, expected: Any) -> bool:
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float, str)):
        try:
            a = float(actual)
            e = float(expected)
            return math.isclose(a, e, rel_tol=0.005, abs_tol=0.05)
        except (TypeError, ValueError):
            return False
    return str(actual) == str(expected) if actual is not None else expected is None


def evaluate_sql_result(example_name: str, rows: list[list[Any]]) -> dict[str, Any]:
    spec = SQL_EXPECTED.get(example_name)
    if not spec:
        return {"passed": None, "detail": "no expected values configured"}
    problems: list[str] = []
    if "rows" in spec and len(rows) != spec["rows"]:
        problems.append(f"row count {len(rows)} != {spec['rows']}")
    for r, c, expected in spec.get("checks", []):
        actual = rows[r][c] if r < len(rows) and c < len(rows[r]) else None
        if not _values_equal(actual, expected):
            problems.append(f"rows[{r}][{c}]={actual!r} != {expected!r}")
    for tup in spec.get("contains", []):
        if not any(all(_values_equal(row[i], expected) for i, expected in enumerate(tup) if expected is not None) for row in rows):
            problems.append(f"missing expected row {tup}")
    return {"passed": not problems, "problems": problems}


def _redact_node_id(node_id: Any) -> str:
    if node_id is None:
        return ""
    s = str(node_id)
    if s.startswith("ontology-schema:"):
        return "ontology-schema:" + s.split("#", 1)[-1]
    return redact_aws_text(s)


def _doc_id_short(doc_id: Any) -> str:
    if not doc_id:
        return ""
    s = str(doc_id)
    for prefix in ("public/", "restricted/"):
        if prefix in s:
            return prefix + s.split(prefix, 1)[1]
    return redact_aws_text(s)


def _context_item_text(item: dict[str, Any]) -> str:
    parts: list[str] = []
    content = item.get("content") or {}
    if isinstance(content, dict) and content.get("text"):
        parts.append(str(content["text"]))
    if item.get("summary"):
        parts.append(str(item["summary"]))
    if item.get("documentId"):
        parts.append(str(item["documentId"]))
    if item.get("nodeId"):
        parts.append(str(item["nodeId"]))
    props = item.get("properties") or {}
    for k, v in props.items():
        val = _any_value_to_python(v)
        parts.append(f"{k}={val}")
    return "\n".join(parts)


def run_agentic_stream(client, agent_context_id: str, question: str, *, max_iterations: int, retries: int = 3) -> dict[str, Any]:
    """Run AgenticRetrieveStream with retry/backoff, capturing trace events and result."""
    attempts: list[dict[str, Any]] = []
    for attempt in range(1, retries + 1):
        started = time.time()
        attempts.append({"attempt": attempt, "started_at": utc_now()})
        try:
            resp = client.agentic_retrieve_stream(
                agentContextId=agent_context_id,
                messages=[{"role": "USER", "content": question}],
                retrievalConfiguration={"maxIterations": max_iterations},
            )
            trace_events: list[dict[str, Any]] = []
            text_parts: list[str] = []
            result: dict[str, Any] | None = None
            errors: list[dict[str, Any]] = []
            event_counts: dict[str, int] = {}
            for event in resp["stream"]:
                for key, value in event.items():
                    event_counts[key] = event_counts.get(key, 0) + 1
                    if key == "traceEvent" and isinstance(value, dict):
                        attrs = value.get("attributes") or {}
                        trace_events.append(
                            {
                                "step": attrs.get("step"),
                                "status": attrs.get("status"),
                                "message": redact_aws_text(str(attrs.get("message") or ""))[:300],
                                "actions_count": len(attrs.get("actions") or []),
                                "actions": _redacted_json(attrs.get("actions") or [])[:5],
                                "warnings": _redacted_json(attrs.get("warnings") or [])[:3],
                                "failures": _redacted_json(attrs.get("failures") or [])[:3],
                            }
                        )
                    elif key == "responseEvent" and isinstance(value, dict):
                        if value.get("text"):
                            text_parts.append(str(value["text"]))
                    elif key == "result" and isinstance(value, dict):
                        result = value
                    elif key in ("accessDeniedException", "resourceNotFoundException", "internalServerException"):
                        errors.append({key: _redacted_json(value)})
            latency_ms = int((time.time() - started) * 1000)
            attempts[-1]["latency_ms"] = latency_ms
            attempts[-1]["ok"] = result is not None and not errors
            if result is None or errors:
                attempts[-1]["errors"] = errors or ["no result event"]
                if errors and any("accessDeniedException" in e for e in errors):
                    return {"ok": False, "error": "accessDeniedException", "attempts": attempts, "latency_ms": latency_ms}
                if attempt < retries:
                    time.sleep(min(20, 2 ** attempt))
                    continue
                return {
                    "ok": False,
                    "error": "; ".join(errors) if errors else "no result event",
                    "attempts": attempts,
                    "latency_ms": latency_ms,
                    "trace_events": trace_events,
                    "event_counts": event_counts,
                }
            answer = str(result.get("answer") or "".join(text_parts))
            citations = result.get("citations") or []
            retrieved = result.get("retrievedContext") or []
            return {
                "ok": True,
                "answer": answer,
                "citations": citations,
                "retrieved_context": retrieved,
                "trace_events": trace_events,
                "event_counts": event_counts,
                "latency_ms": latency_ms,
                "attempts": attempts,
            }
        except Exception as exc:  # noqa: BLE001
            code = err_code(exc)
            latency_ms = int((time.time() - started) * 1000)
            attempts[-1].update({"latency_ms": latency_ms, "ok": False, "error": code, "message": err_message(exc)})
            retryable = code in ("ThrottlingException", "TooManyRequestsException", "InternalServerException", "ModelTimeoutException", "ServiceUnavailableException") or "timed out" in str(exc).lower() or "Read timeout" in str(exc)
            if retryable and attempt < retries:
                time.sleep(min(30, 3 ** attempt))
                continue
            return {"ok": False, "error": f"{code}: {err_message(exc)}", "attempts": attempts, "latency_ms": latency_ms}
    return {"ok": False, "error": "exhausted retries", "attempts": attempts}


def summarize_citations(citations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for c in citations or []:
        refs = []
        for r in c.get("references") or []:
            refs.append(
                {
                    "document_id": _doc_id_short(r.get("documentId")),
                    "node_id": _redact_node_id(r.get("nodeId")),
                    "has_edge": bool(r.get("edgeId")),
                }
            )
        out.append({"start_index": c.get("startIndex"), "end_index": c.get("endIndex"), "references": refs})
    return out


def summarize_context_items(items: list[dict[str, Any]], *, max_items: int = 12, excerpt: int = 400) -> list[dict[str, Any]]:
    out = []
    for item in (items or [])[:max_items]:
        content = item.get("content") or {}
        text = str(content.get("text") or "") if isinstance(content, dict) else ""
        out.append(
            {
                "entity_type": item.get("entityType"),
                "document_id": _doc_id_short(item.get("documentId")),
                "node_id": _redact_node_id(item.get("nodeId")),
                "summary": redact_aws_text(str(item.get("summary") or ""))[:300],
                "excerpt": redact_aws_text(text)[:excerpt],
            }
        )
    return out


# ---------------------------------------------------------------------------
# AWS actions
# ---------------------------------------------------------------------------


def _make_client(region: str, profile: str | None):
    from botocore.config import Config

    session = make_boto3_session(region, profile)
    client = session.client(
        "context",
        config=Config(read_timeout=400, connect_timeout=10, retries={"max_attempts": 1}),
    )
    return session, client


def _resolve_context_ids(client, state: dict[str, Any]) -> dict[str, Any]:
    ac_id = (state.get("agent_context") or {}).get("id")
    if not ac_id:
        contexts = _list_all(client.list_agent_contexts, "items", maxResults=100)
        match = next((c for c in contexts if c.get("name") == AGENT_CONTEXT_NAME), None)
        if not match:
            raise RuntimeError(f"Agent Context {AGENT_CONTEXT_NAME} not found; run context_provision.py --stage agent-context first")
        ac_id = match["id"]
    connections = state.get("connections") or {}
    s3tables_id = (connections.get("s3tables") or {}).get("id")
    if not s3tables_id:
        all_conns = _list_all(client.list_connections, "items", maxResults=100)
        match = next((c for c in all_conns if c.get("name") == CONNECTION_NAMES["s3tables"]), None)
        if not match:
            raise RuntimeError("glue-s3tables-financials connection not found")
        s3tables_id = match["id"]
    return {"agent_context_id": ac_id, "s3tables_connection_id": s3tables_id}


def _simplify_search_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for item in items or []:
        props = item.get("properties") or {}
        flat = {k: _any_value_to_python(v) for k, v in props.items() if not k.startswith("ontologyAliases:") and not k.startswith("ontologyDescription:") and not k.startswith("ontologyLabel:") and not k.startswith("ontologyStampVersion:")}
        out.append(
            {
                "node_id": _redact_node_id(item.get("nodeId")),
                "entity_type": item.get("entityType"),
                "score": round(float(item.get("score") or 0.0), 4),
                "summary": redact_aws_text(str(item.get("summary") or ""))[:250],
                "term_kind": flat.get("termKind"),
                "class_label": flat.get("classLabel"),
                "iri": flat.get("iri"),
                "node_type": flat.get("nodeType"),
            }
        )
    return out


ONTOLOGY_CONCEPT_CLASSES = ("ReportableSegment", "CorporateEvent", "ReportedFinancialFact", "SegmentQuarterlyMetric")
ONTOLOGY_IRI_PREFIX = "https://example.org/corp-intel#"
TABLE_SEARCH_NAMES = (
    "financial_facts",
    "filings_index",
    "segment_quarterly",
    "corporate_events",
    "corp-intel-poc-corporate-events",
)


def _raw_props(item: dict[str, Any]) -> dict[str, Any]:
    return {k: _any_value_to_python(v) for k, v in (item.get("properties") or {}).items()}


def _find_class_node(client, agent_context_id: str, cls: str) -> tuple[str | None, int]:
    """Resolve an ontology class node id via keyword search on its IRI/name."""
    searches_used = 0
    for query in (f"{ONTOLOGY_IRI_PREFIX}{cls}", cls):
        try:
            searches_used += 1
            resp = client.search_agent_context(
                agentContextId=agent_context_id, query=query, searchType="KEYWORD", maxResults=30
            )
        except Exception:  # noqa: BLE001
            continue
        for item in resp.get("items") or []:
            props = _raw_props(item)
            if props.get("classLabel") == cls and str(item.get("nodeId", "")).startswith("ontology-schema:"):
                return item["nodeId"], searches_used
    return None, searches_used


def _summarize_neighbor(item: dict[str, Any]) -> dict[str, Any]:
    props = {
        k: v
        for k, v in _raw_props(item).items()
        if not k.startswith(("ontologyAliases:", "ontologyDescription:", "ontologyLabel:", "ontologyStampVersion:", "aws:"))
    }
    edges = []
    for pe in item.get("pathEdges") or []:
        edge_props = {k: _any_value_to_python(v) for k, v in (pe.get("properties") or {}).items()}
        edge_id = pe.get("edgeId") or {}
        edges.append(
            {
                "from": _redact_node_id(edge_id.get("from")),
                "to": _redact_node_id(edge_id.get("to")),
                "edge_type": edge_props.get("edgeType"),
            }
        )
    return {
        "node_id": _redact_node_id(item.get("nodeId")),
        "depth": item.get("depth"),
        "node_type": props.get("nodeType"),
        "class_label": props.get("classLabel"),
        "node_name": redact_aws_text(str(props.get("nodeName") or props.get("name") or ""))[:200],
        "table_name": props.get("tableName") or props.get("name") if props.get("nodeType") == "AWS::CONTEXT::TABLE" else None,
        "edges": edges[:6],
    }


def run_graph_checks(client, agent_context_id: str, region: str, profile: str | None) -> dict[str, Any]:
    queries = ["net sales", "ReportableSegment", "CorporateEvent", "Anthropic", "corporate_events", "AWS segment"]
    searches: dict[str, Any] = {}
    search_calls = 0
    traverse_calls = 0
    for q in queries:
        started = time.time()
        try:
            search_calls += 1
            resp = client.search_agent_context(
                agentContextId=agent_context_id, query=q, searchType="AUTO", maxResults=10
            )
            items = resp.get("items") or []
            searches[q] = {
                "latency_ms": int((time.time() - started) * 1000),
                "count": len(items),
                "items": _simplify_search_items(items),
            }
        except Exception as exc:  # noqa: BLE001
            searches[q] = {"error": f"{err_code(exc)}: {err_message(exc)}"}

    # Resolve ontology class nodes by exact IRI/name keyword search, then traverse
    # one hop to find grounding links (MAPPED_TO) to table nodes.
    class_nodes: dict[str, str] = {}
    traversals: dict[str, Any] = {}
    for cls in ONTOLOGY_CONCEPT_CLASSES:
        node_id, used = _find_class_node(client, agent_context_id, cls)
        search_calls += used
        if not node_id:
            traversals[cls] = {"error": "concept class node not found"}
            continue
        class_nodes[cls] = node_id
        started = time.time()
        try:
            traverse_calls += 1
            resp = client.traverse_agent_context(
                agentContextId=agent_context_id,
                nodeId=node_id,
                traversalStrategy={"direction": "BOTH", "maxDepth": 1},
                maxResults=200,
            )
            neighbors = [_summarize_neighbor(it) for it in (resp.get("items") or [])]
            mapped_to = [
                n for n in neighbors
                if any((e.get("edge_type") or "").endswith("MAPPED_TO") for e in (n.get("edges") or []))
            ]
            table_like = [
                n for n in neighbors
                if n.get("node_type") == "AWS::CONTEXT::TABLE"
                or any(tok in n["node_id"].lower() for tok in ("s3table:", "dynamodbtable:", "financial_facts", "filings_index", "segment_quarterly", "corporate-events"))
            ]
            traversals[cls] = {
                "latency_ms": int((time.time() - started) * 1000),
                "neighbor_count": len(neighbors),
                "mapped_to_count": len(mapped_to),
                "mapped_to_neighbors": mapped_to[:10],
                "table_like_neighbors": table_like[:10],
                "neighbor_types": sorted({str(n.get("node_type")) for n in neighbors if n.get("node_type")}),
            }
        except Exception as exc:  # noqa: BLE001
            traversals[cls] = {"error": f"{err_code(exc)}: {err_message(exc)}"}

    # Explicit cross-source link check: table node -> MAPPED_TO -> ontology class.
    table_links: dict[str, Any] = {}
    for table_name in TABLE_SEARCH_NAMES:
        try:
            search_calls += 1
            resp = client.search_agent_context(
                agentContextId=agent_context_id, query=table_name, searchType="KEYWORD", maxResults=30
            )
            table_item = None
            for item in resp.get("items") or []:
                props = _raw_props(item)
                if props.get("nodeType") == "AWS::CONTEXT::TABLE" and table_name.lower() in str(props.get("name") or "").lower():
                    table_item = item
                    break
            if table_item is None:
                table_links[table_name] = {"found": False, "mapped_to": []}
                continue
            traverse_calls += 1
            tr = client.traverse_agent_context(
                agentContextId=agent_context_id,
                nodeId=table_item["nodeId"],
                traversalStrategy={"direction": "OUTGOING", "maxDepth": 1, "edgeTypes": ["MAPPED_TO"]},
                maxResults=20,
            )
            mapped = [
                {
                    "node_id": _redact_node_id(it.get("nodeId")),
                    "class_label": _raw_props(it).get("classLabel"),
                }
                for it in (tr.get("items") or [])
            ]
            table_links[table_name] = {
                "found": True,
                "table_node_name": _raw_props(table_item).get("name"),
                "mapped_to": mapped[:5],
            }
        except Exception as exc:  # noqa: BLE001
            table_links[table_name] = {"error": f"{err_code(exc)}: {err_message(exc)}"}

    return {
        "searches": searches,
        "concept_nodes_found": sorted(class_nodes),
        "traversals": traversals,
        "table_links": table_links,
        "call_counts": {"search": search_calls, "traverse": traverse_calls},
    }


def _load_rendered_examples(outputs: dict[str, str], region: str) -> tuple[list[dict[str, str]], dict[str, str]]:
    table_arns = build_table_arns(outputs, region)
    template = (PROJECT_ROOT / "context" / "query_examples.sql").read_text(encoding="utf-8")
    rendered, _ = render_query_examples(template, table_arns)
    write_text(RENDERED_QUERIES_PATH, rendered)
    examples = parse_query_examples(rendered)
    by_name = {ex["name"]: ex for ex in examples}
    return examples, {name: ex["body"] for name, ex in by_name.items()}


def run_sql_checks(
    client,
    agent_context_id: str,
    connection_id: str,
    table_arns: dict[str, str],
    examples: dict[str, str],
    names: list[str] | tuple[str, ...],
) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for name in names:
        body = examples.get(name)
        if body is None:
            results[name] = {"passed": False, "error": "example not found"}
            continue
        lines = [ln for ln in body.splitlines() if not ln.lstrip().startswith("--")]
        stmt = "\n".join(lines).strip().rstrip(";").strip()
        used_tables = []
        for table, arn in table_arns.items():
            if f'"{arn}"' in stmt:
                used_tables.append({"glueTableArn": arn})
        started = time.time()
        try:
            resp = client.execute_sql(
                agentContextId=agent_context_id,
                connectionId=connection_id,
                query={"sql": {"statement": stmt, "tables": used_tables}},
            )
            rows = execute_sql_rows_to_python(resp)
            columns = [c.get("name") for c in (resp.get("columnMetadata") or [])]
            evaluation = evaluate_sql_result(name, rows)
            results[name] = {
                "passed": bool(evaluation.get("passed")),
                "problems": evaluation.get("problems", []),
                "latency_ms": int((time.time() - started) * 1000),
                "columns": columns,
                "row_count": len(rows),
                "sample_rows": _redacted_json([list(r) for r in rows[:5]]),
                "tables_used": len(used_tables),
            }
        except Exception as exc:  # noqa: BLE001
            results[name] = {
                "passed": False,
                "latency_ms": int((time.time() - started) * 1000),
                "error": f"{err_code(exc)}: {err_message(exc)}",
            }
    return results


def run_agentic_cq(client, agent_context_id: str, cq: dict[str, Any], *, max_iterations: int) -> dict[str, Any]:
    result = run_agentic_stream(client, agent_context_id, cq["question"], max_iterations=max_iterations)
    answer = result.get("answer") or ""
    citations_raw = result.get("citations") or []
    retrieved_raw = result.get("retrieved_context") or []
    citations = summarize_citations(citations_raw)
    context_summaries = summarize_context_items(retrieved_raw)
    # Evidence text for local heuristics (answer + citation refs + retrieved context).
    evidence_parts = [answer]
    for c in citations_raw:
        for r in c.get("references") or []:
            evidence_parts.extend([str(r.get("documentId") or ""), str(r.get("nodeId") or "")])
    for item in retrieved_raw:
        evidence_parts.append(_context_item_text(item))
    evidence = "\n".join(evidence_parts)
    heuristics = evaluate_cq_heuristics(cq, answer, evidence)
    answered_with_citations = bool(answer.strip()) and bool(citations)
    return {
        "id": cq["id"],
        "category": cq.get("category"),
        "core": bool(cq.get("core")),
        "question": cq["question"],
        "ok": bool(result.get("ok")),
        "error": result.get("error"),
        "answer": redact_aws_text(answer),
        "answer_chars": len(answer),
        "citations": citations,
        "citation_count": len(citations),
        "retrieved_context": context_summaries,
        "retrieved_context_count": len(retrieved_raw),
        "trace_events": result.get("trace_events") or [],
        "event_counts": result.get("event_counts") or {},
        "latency_ms": result.get("latency_ms"),
        "attempts": result.get("attempts") or [],
        "answered_with_citations": answered_with_citations,
        "heuristics": heuristics,
    }


def _estimate_agent_units(agentic_calls: int, search_calls: int, traverse_calls: int) -> dict[str, Any]:
    # Conservative estimate from public AWS Context pricing anchors:
    # 3,750 trial agent units ~= 2,700 agentic retrieval calls,
    # 20,000 graph search calls, or 125,000 graph traversal calls.
    units = agentic_calls * (3750.0 / 2700.0) + search_calls * (3750.0 / 20000.0) + traverse_calls * (3750.0 / 125000.0)
    return {
        "method": "estimate only; AWS Context does not expose trial agent-unit usage via the SDK",
        "agentic_retrieval_calls": agentic_calls,
        "search_calls": search_calls,
        "traverse_calls": traverse_calls,
        "estimated_agent_units": round(units, 2),
        "estimated_cost_usd_without_free_tier": round(units * 0.04, 4),
        "trial_units_reference": 3750,
    }


def _markdown_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# Direct Context smoke report")
    lines.append("")
    lines.append(f"- Generated: {report.get('completed_at')}")
    lines.append(f"- Agent Context: `{report.get('agent_context_name')}` (id redacted in committed docs; IDs stay in untracked artifacts)")
    lines.append(f"- Core CQs run: {len(report.get('cqs', []))}")
    s = report.get("summary") or {}
    lines.append(f"- Answered with citations: {s.get('answered_with_citations')}/{s.get('cqs_total')} ({s.get('answered_with_citations_pct')}%)")
    lines.append(f"- Heuristic pass (answered + citations + numeric checks + >=50% required sources): {s.get('heuristic_pass')}/{s.get('cqs_total')}")
    lines.append(f"- ExecuteSql checks passed: {s.get('sql_passed')}/{s.get('sql_total')}")
    lines.append(f"- Estimated trial agent units used by this smoke: {s.get('estimated_agent_units')} (estimate; not exposed via SDK)")
    lines.append("")
    lines.append("## Per-question results")
    lines.append("")
    lines.append("| CQ | Category | OK | Cited | Latency ms | Numeric | Sources | Abstain | Pass |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for r in report.get("cqs", []):
        h = r.get("heuristics") or {}
        num = h.get("numeric_ok")
        num_s = "n/a" if num is None else ("pass" if num else f"{h.get('numeric_passed')}/{h.get('numeric_total')}")
        src = h.get("source_hit_ratio")
        src_s = "n/a" if src is None else f"{h.get('sources_found')}/{h.get('sources_total')} ({int(src * 100)}%)"
        lines.append(
            f"| {r['id']} | {r.get('category')} | {'yes' if r.get('ok') else 'no'} | {r.get('citation_count')} | {r.get('latency_ms')} | {num_s} | {src_s} | {'yes' if h.get('abstention_detected') else 'no'} | {'yes' if r.get('heuristic_pass') else 'no'} |"
        )
    lines.append("")
    lines.append("## ExecuteSql checks")
    lines.append("")
    lines.append("| Example | Passed | Rows | Latency ms | Problems |")
    lines.append("|---|---|---|---|---|")
    for name, r in (report.get("execute_sql") or {}).items():
        lines.append(f"| {name} | {'yes' if r.get('passed') else 'no'} | {r.get('row_count')} | {r.get('latency_ms')} | {'; '.join(r.get('problems', [])) or r.get('error', '')} |")
    lines.append("")
    lines.append("## Graph checks")
    lines.append("")
    g = report.get("graph") or {}
    lines.append(f"- Concept class nodes found: {', '.join(g.get('concept_nodes_found') or []) or 'none'}")
    for cls, tr in (g.get("traversals") or {}).items():
        if tr.get("error"):
            lines.append(f"- Traverse `{cls}`: ERROR {tr['error']}")
        else:
            mapped = [n.get("node_name") or n.get("node_id") for n in (tr.get("mapped_to_neighbors") or [])]
            lines.append(
                f"- Traverse `{cls}`: {tr.get('neighbor_count')} neighbors; MAPPED_TO links: {tr.get('mapped_to_count', 0)}"
                + (f" ({', '.join(str(m) for m in mapped[:3])})" if mapped else "")
            )
    for table, tl in (g.get("table_links") or {}).items():
        if tl.get("error"):
            lines.append(f"- Table `{table}` -> class: ERROR {tl['error']}")
        elif not tl.get("found"):
            lines.append(f"- Table `{table}` -> class: table node not found")
        else:
            mapped = [m.get("class_label") for m in (tl.get("mapped_to") or [])]
            lines.append(f"- Table `{table}` ({tl.get('table_node_name')}) -> class: {', '.join(str(m) for m in mapped) if mapped else 'no MAPPED_TO link'}")
    lines.append("")
    lines.append("Raw per-question answers, citations, retrieved context excerpts and trace summaries are in untracked `artifacts/context/context_smoke.json`.")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Direct AWS Context smoke validation for the 12 core CQs")
    parser.add_argument("--apply", action="store_true", help="actually call AWS Context (paid data-plane calls; default dry run)")
    parser.add_argument("--dry-run", action="store_true", help="explicit dry run (default)")
    parser.add_argument("--cqs", default="core", help="core | all | comma-separated CQ ids (default core)")
    parser.add_argument("--max-iterations", type=int, default=8, help="agentic retrieval maxIterations (2-50; default 8)")
    parser.add_argument("--skip-graph", action="store_true")
    parser.add_argument("--skip-sql", action="store_true")
    parser.add_argument("--skip-agentic", action="store_true")
    parser.add_argument("--sql-examples", default=",".join(DEFAULT_SQL_EXAMPLES))
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--state-path", default=str(STATE_PATH))
    parser.add_argument("--outputs-path", default=None)
    args = parser.parse_args(argv)

    apply = bool(args.apply and not args.dry_run)
    golden = load_golden_set()
    cqs = select_cqs(golden, args.cqs)
    sql_names = [s.strip() for s in args.sql_examples.split(",") if s.strip()]

    if not 2 <= args.max_iterations <= 50:
        print("maxIterations must be between 2 and 50", file=sys.stderr)
        return 2

    if not apply:
        print("context_smoke: DRY RUN - no AWS calls performed. Re-run with --apply after explicit approval.")
        print(f"  CQs ({len(cqs)}): {', '.join(q['id'] for q in cqs)}")
        print(f"  agentic retrieval: AgenticRetrieveStream maxIterations={args.max_iterations}")
        print(f"  ExecuteSql examples: {', '.join(sql_names)}")
        print("  graph checks: SearchAgentContext + TraverseAgentContext for concept nodes")
        print("  outputs: artifacts/context/context_smoke.json and .md (untracked, sanitized)")
        return 0

    resolved_profile = resolve_aws_profile(args.profile)
    if resolved_profile:
        os.environ["AWS_PROFILE"] = resolved_profile
    os.environ["AWS_REGION"] = args.region
    os.environ["AWS_DEFAULT_REGION"] = args.region

    state = load_state(Path(args.state_path))
    try:
        outputs = load_stack_outputs(Path(args.outputs_path)) if args.outputs_path else load_stack_outputs()
    except FileNotFoundError:
        print("context_smoke: missing artifacts/stack-outputs.json", file=sys.stderr)
        return 2
    session, client = _make_client(args.region, args.profile)
    ids = _resolve_context_ids(client, state)
    ac_id = ids["agent_context_id"]
    table_arns = build_table_arns(outputs, args.region)

    started = time.time()
    report: dict[str, Any] = {
        "started_at": utc_now(),
        "region": args.region,
        "agent_context_name": AGENT_CONTEXT_NAME,
        "agent_context_id": ac_id,
        "snapshot_id": "2026-12-19",
        "max_iterations": args.max_iterations,
        "cqs": [],
        "execute_sql": {},
        "graph": {},
    }
    search_calls = 0
    traverse_calls = 0
    agentic_calls = 0

    if not args.skip_graph:
        print("Running graph checks (SearchAgentContext + TraverseAgentContext)...")
        report["graph"] = run_graph_checks(client, ac_id, args.region, args.profile)
        cc = report["graph"].get("call_counts") or {}
        search_calls += int(cc.get("search", 0))
        traverse_calls += int(cc.get("traverse", 0))

    if not args.skip_sql:
        print("Running ExecuteSql checks...")
        examples_list, examples = _load_rendered_examples(outputs, args.region)
        report["execute_sql"] = run_sql_checks(client, ac_id, ids["s3tables_connection_id"], table_arns, examples, sql_names)

    if not args.skip_agentic:
        for cq in cqs:
            print(f"Agentic retrieval {cq['id']}...")
            r = run_agentic_cq(client, ac_id, cq, max_iterations=args.max_iterations)
            h = r["heuristics"]
            strict = bool(
                r["answered_with_citations"]
                and (h["numeric_ok"] is not False)
                and (h["source_hit_ratio"] is None or h["source_hit_ratio"] >= 0.5)
                and (not h["is_unanswerable"] or h["abstention_detected"])
            )
            r["heuristic_pass"] = strict
            report["cqs"].append(r)
            agentic_calls += 1
            print(
                f"  {cq['id']}: ok={r['ok']} cited={r['citation_count']} latency_ms={r['latency_ms']} "
                f"numeric={h['numeric_passed']}/{h['numeric_total']} sources={h['sources_found']}/{h['sources_total']} pass={strict}"
            )

    report["completed_at"] = utc_now()
    report["elapsed_seconds"] = round(time.time() - started, 1)
    cqs_total = len(report["cqs"])
    answered_cited = sum(1 for r in report["cqs"] if r["answered_with_citations"])
    heuristic_pass = sum(1 for r in report["cqs"] if r.get("heuristic_pass"))
    sql_passed = sum(1 for r in report["execute_sql"].values() if r.get("passed"))
    units = _estimate_agent_units(agentic_calls, search_calls, traverse_calls)
    report["summary"] = {
        "cqs_total": cqs_total,
        "answered_with_citations": answered_cited,
        "answered_with_citations_pct": round(100.0 * answered_cited / cqs_total, 1) if cqs_total else 0.0,
        "heuristic_pass": heuristic_pass,
        "sql_total": len(report["execute_sql"]),
        "sql_passed": sql_passed,
        **units,
    }
    write_json(SMOKE_JSON, _redacted_json(report))
    write_text(SMOKE_MD, redact_aws_text(_markdown_report(report)))
    print(f"Smoke complete: {answered_cited}/{cqs_total} answered with citations; SQL {sql_passed}/{len(report['execute_sql'])} passed")
    print("Reports: artifacts/context/context_smoke.json and artifacts/context/context_smoke.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
