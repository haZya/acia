#!/usr/bin/env python3
"""Build normalized structured data from the frozen raw snapshot + curated seeds.

Outputs under data/curated/:
  financial_facts.parquet
  filings_index.parquet
  segment_quarterly.parquet
  corporate_events.json
  segment_reconciliation.json
  concept_discovery_report.json / .md

No AWS calls. Deterministic from raw inputs.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from common import PROJECT_ROOT, canonical_json, load_config, write_json, write_text
from manifest import load_manifest

RAW_SEC = PROJECT_ROOT / "data" / "raw" / "sec"
SEED_DIR = PROJECT_ROOT / "data" / "seed"
CURATED_DIR = PROJECT_ROOT / "data" / "curated"

FINANCIAL_SCHEMA = pa.schema(
    [
        ("fact_key", pa.string()),
        ("cik", pa.string()),
        ("taxonomy", pa.string()),
        ("concept", pa.string()),
        ("concept_label", pa.string()),
        ("unit", pa.string()),
        ("value", pa.decimal128(38, 2)),
        ("start_date", pa.date32()),
        ("end_date", pa.date32()),
        ("fiscal_year", pa.int32()),
        ("fiscal_period", pa.string()),
        ("form", pa.string()),
        ("filed_date", pa.date32()),
        ("accession_number", pa.string()),
        ("frame", pa.string()),
        ("duration_days", pa.int32()),
        ("is_instant", pa.bool_()),
        ("is_annual_duration", pa.bool_()),
        ("is_latest_for_period", pa.bool_()),
        ("is_core_concept", pa.bool_()),
    ]
)
FILINGS_SCHEMA = pa.schema(
    [
        ("accession_number", pa.string()),
        ("form", pa.string()),
        ("filing_date", pa.date32()),
        ("report_date", pa.date32()),
        ("primary_document", pa.string()),
        ("primary_doc_url", pa.string()),
        ("items", pa.string()),
        ("is_xbrl", pa.bool_()),
        ("is_inline_xbrl", pa.bool_()),
        ("snapshot_id", pa.string()),
    ]
)
SEGMENT_SCHEMA = pa.schema(
    [
        ("fiscal_year", pa.int32()),
        ("fiscal_period", pa.string()),
        ("period_end_date", pa.date32()),
        ("segment", pa.string()),
        ("revenue_usd", pa.int64()),
        ("operating_income_usd", pa.int64()),
        ("operating_margin_pct", pa.decimal128(6, 2)),
        ("source_accession", pa.string()),
        ("source_url", pa.string()),
        ("source_kind", pa.string()),
        ("verified_by", pa.string()),
        ("notes", pa.string()),
    ]
)

EXPECTED_SEGMENTS = ("North America", "International", "AWS")
ALLOWED_EVENT_STATUSES = ("ANNOUNCED", "CLOSED", "TERMINATED", "COMPLETED", "ONGOING")
ALLOWED_EVENT_CATEGORIES = (
    "ACQUISITION", "INVESTMENT", "PARTNERSHIP", "INFRASTRUCTURE", "LEADERSHIP",
    "CAPITAL_RETURN", "WORKFORCE", "REGULATORY", "FINANCING", "OTHER",
)
ALLOWED_SOURCE_TYPES = ("PRESS_RELEASE", "SEC_FILING", "EARNINGS_RELEASE")


# ---------------------------------------------------------------------------
# financial_facts
# ---------------------------------------------------------------------------
def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    return date.fromisoformat(value)


def _fact_key(cik: str, taxonomy: str, concept: str, unit: str, start: str | None, end: str, accession: str, value: Decimal) -> str:
    payload = canonical_json(
        {
            "cik": cik,
            "taxonomy": taxonomy,
            "concept": concept,
            "unit": unit,
            "start": start or "",
            "end": end,
            "accession": accession,
            "value": format(value, "f"),
        }
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def build_financial_facts(
    companyfacts: dict[str, Any],
    concepts_cfg: dict[str, Any],
    cik: str,
    *,
    allowed_forms: tuple[str, ...] = ("10-K", "10-Q", "8-K"),
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    gaap = companyfacts["facts"]["us-gaap"]
    allowed_units = list(concepts_cfg.get("allowed_units", ["USD", "USD/shares", "shares"]))
    annual_min = int(concepts_cfg.get("annual_duration_min_days", 300))
    roles = concepts_cfg["roles"]

    selected_tags: dict[str, str] = {}  # tag -> first role
    role_reports: list[dict[str, Any]] = []
    missing_candidates: list[dict[str, str]] = []
    for role, spec in roles.items():
        found: list[str] = []
        missing: list[str] = []
        for tag in spec.get("candidates", []):
            if tag in gaap and any(u in allowed_units for u in gaap[tag].get("units", {})):
                found.append(tag)
                selected_tags.setdefault(tag, role)
            else:
                missing.append(tag)
                missing_candidates.append({"role": role, "tag": tag})
        role_reports.append(
            {
                "role": role,
                "description": spec.get("description", ""),
                "candidates": list(spec.get("candidates", [])),
                "found_tags": found,
                "missing_tags": missing,
                "legacy_tags": list(spec.get("legacy_tags", [])),
                "resolved": bool(found),
            }
        )
    unresolved = [r["role"] for r in role_reports if not r["resolved"]]
    if unresolved:
        raise ValueError(f"concept roles with no matching tag in snapshot: {unresolved}")

    rows: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    skipped_forms: Counter[str] = Counter()
    skipped_units: Counter[str] = Counter()
    tag_stats: dict[str, dict[str, Any]] = {}

    for tag, role in selected_tags.items():
        concept_facts = gaap[tag]
        label = concept_facts.get("label") or tag
        stats = {"role": role, "label": label, "units": {}, "row_count": 0}
        for unit, facts in concept_facts.get("units", {}).items():
            if unit not in allowed_units:
                skipped_units[f"{tag}:{unit}"] += len(facts)
                continue
            kept = 0
            for f in facts:
                form = f.get("form") or ""
                if form not in allowed_forms:
                    skipped_forms[form or "<missing>"] += 1
                    continue
                end = f.get("end")
                if not end or f.get("val") is None:
                    continue
                start = f.get("start")
                value = Decimal(str(f["val"])).quantize(Decimal("0.01"))
                accn = f.get("accn") or ""
                key = _fact_key(cik, "us-gaap", tag, unit, start, end, accn, value)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                start_d = _parse_date(start)
                end_d = _parse_date(end)
                duration = (end_d - start_d).days + 1 if start_d and end_d else None
                rows.append(
                    {
                        "fact_key": key,
                        "cik": cik,
                        "taxonomy": "us-gaap",
                        "concept": tag,
                        "concept_label": label,
                        "unit": unit,
                        "value": value,
                        "start_date": start_d,
                        "end_date": end_d,
                        "fiscal_year": int(f["fy"]) if f.get("fy") is not None else None,
                        "fiscal_period": f.get("fp"),
                        "form": form,
                        "filed_date": _parse_date(f.get("filed")),
                        "accession_number": accn,
                        "frame": f.get("frame"),
                        "duration_days": duration,
                        "is_instant": start_d is None,
                        "is_annual_duration": bool(duration is not None and duration >= annual_min),
                        "is_latest_for_period": False,
                        "is_core_concept": True,
                    }
                )
                kept += 1
            if kept:
                stats["units"][unit] = {
                    "count": kept,
                    "min_end": min(f["end"] for f in facts if f.get("end") and f.get("form") in allowed_forms),
                    "max_end": max(f["end"] for f in facts if f.get("end") and f.get("form") in allowed_forms),
                }
            stats["row_count"] += kept
        tag_stats[tag] = stats

    # Mark latest-filed fact per (concept, unit, start_date, end_date)
    groups: dict[tuple[str, str, date | None, date], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        groups[(r["concept"], r["unit"], r["start_date"], r["end_date"])].append(r)
    for group in groups.values():
        latest = max(group, key=lambda r: (r["filed_date"] or date.min, r["accession_number"], r["value"]))
        latest["is_latest_for_period"] = True

    # Legacy/current overlap for roles with legacy tags
    overlap: dict[str, list[int]] = {}
    overlap_all: dict[str, list[int]] = {}
    for role, spec in roles.items():
        legacy = list(spec.get("legacy_tags", []))
        current = [t for t in spec.get("candidates", []) if t not in legacy]
        if not legacy or not current:
            continue
        years_by_tag: dict[str, set[int]] = defaultdict(set)
        all_years_by_tag: dict[str, set[int]] = defaultdict(set)
        for r in rows:
            if r["concept"] in legacy + current:
                all_years_by_tag[r["concept"]].add(r["end_date"].year)
            if r["concept"] in legacy + current and r["is_annual_duration"] and r["unit"] == "USD":
                years_by_tag[r["concept"]].add(r["end_date"].year)
        legacy_years = set().union(*(years_by_tag[t] for t in legacy if t in years_by_tag)) if any(t in years_by_tag for t in legacy) else set()
        current_years = set().union(*(years_by_tag[t] for t in current if t in years_by_tag)) if any(t in years_by_tag for t in current) else set()
        overlap[role] = sorted(legacy_years & current_years)
        legacy_all = set().union(*(all_years_by_tag[t] for t in legacy if t in all_years_by_tag)) if any(t in all_years_by_tag for t in legacy) else set()
        current_all = set().union(*(all_years_by_tag[t] for t in current if t in all_years_by_tag)) if any(t in all_years_by_tag for t in current) else set()
        overlap_all[role] = sorted(legacy_all & current_all)

    report = {
        "taxonomy": "us-gaap",
        "cik": cik,
        "allowed_forms": list(allowed_forms),
        "allowed_units": allowed_units,
        "role_count": len(roles),
        "unique_concepts_selected": len(selected_tags),
        "row_count": len(rows),
        "form_counts": dict(sorted(Counter(r["form"] for r in rows).items())),
        "unit_counts": dict(sorted(Counter(r["unit"] for r in rows).items())),
        "concept_counts": dict(sorted(Counter(r["concept"] for r in rows).items())),
        "roles": role_reports,
        "missing_candidates": missing_candidates,
        "tag_stats": tag_stats,
        "legacy_current_overlap_years": overlap,
        "legacy_current_overlap_years_all_facts": overlap_all,
        "skipped_forms": dict(skipped_forms),
        "skipped_units": dict(skipped_units),
        "notes": [
            "All periods present in companyfacts for selected concepts are kept (10-K/10-Q/8-K forms only; DEF 14A facts excluded to keep financial-statement provenance).",
            "Restatements are kept; is_latest_for_period marks the latest filed fact per (concept, unit, start_date, end_date).",
            "fact_key is a SHA-1 over (cik, taxonomy, concept, unit, start, end, accession, value).",
        ],
    }
    return rows, report


def financial_facts_table(rows: list[dict[str, Any]]) -> pa.Table:
    cols = {name: [r.get(name) for r in rows] for name in FINANCIAL_SCHEMA.names}
    return pa.Table.from_pydict(cols, schema=FINANCIAL_SCHEMA)


# ---------------------------------------------------------------------------
# filings_index
# ---------------------------------------------------------------------------
def build_filings_index(submissions: dict[str, Any], sources_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    sec_cfg = sources_cfg["sec"]
    forms = set(sec_cfg.get("filings_index_forms", []))
    since = str(sec_cfg.get("filings_index_since", "2023-01-01"))
    as_of = str(sources_cfg["as_of_date"])
    snapshot_id = str(sources_cfg["snapshot_id"])
    archive_base = sec_cfg["archives_base"].rstrip("/")
    recent = submissions["filings"]["recent"]
    cols = list(recent.keys())
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for values in zip(*recent.values()):
        r = dict(zip(cols, values))
        if r["form"] not in forms:
            continue
        if not r.get("filingDate") or r["filingDate"] < since or r["filingDate"] > as_of:
            continue
        acc = r["accessionNumber"]
        if acc in seen:
            continue
        seen.add(acc)
        doc = r.get("primaryDocument") or ""
        rows.append(
            {
                "accession_number": acc,
                "form": r["form"],
                "filing_date": _parse_date(r["filingDate"]),
                "report_date": _parse_date(r.get("reportDate")),
                "primary_document": doc,
                "primary_doc_url": f"{archive_base}/{acc.replace('-', '')}/{doc}",
                "items": r.get("items") or None,
                "is_xbrl": bool(r.get("isXBRL")),
                "is_inline_xbrl": bool(r.get("isInlineXBRL")),
                "snapshot_id": snapshot_id,
            }
        )
    rows.sort(key=lambda x: (x["filing_date"], x["accession_number"]), reverse=True)
    return rows


def filings_table(rows: list[dict[str, Any]]) -> pa.Table:
    cols = {name: [r.get(name) for r in rows] for name in FILINGS_SCHEMA.names}
    return pa.Table.from_pydict(cols, schema=FILINGS_SCHEMA)


# ---------------------------------------------------------------------------
# segment_quarterly
# ---------------------------------------------------------------------------
def _round_margin(revenue: int, operating_income: int) -> Decimal:
    return (Decimal(operating_income) * Decimal(100) / Decimal(revenue)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def load_segment_seed(path: Path | None = None) -> list[dict[str, Any]]:
    p = Path(path) if path else SEED_DIR / "segment_quarterly.csv"
    with p.open("r", encoding="utf-8", newline="") as fh:
        raw = list(csv.DictReader(fh))
    rows: list[dict[str, Any]] = []
    for r in raw:
        rows.append(
            {
                "fiscal_year": int(r["fiscal_year"]),
                "fiscal_period": r["fiscal_period"],
                "period_end_date": date.fromisoformat(r["period_end_date"]),
                "segment": r["segment"],
                "revenue_usd": int(str(r["revenue_usd"]).replace(",", "")),
                "operating_income_usd": int(str(r["operating_income_usd"]).replace(",", "")),
                "operating_margin_pct": Decimal(r["operating_margin_pct"]).quantize(Decimal("0.01")),
                "source_accession": r["source_accession"],
                "source_url": r["source_url"],
                "source_kind": r["source_kind"],
                "verified_by": r["verified_by"],
                "notes": r["notes"],
            }
        )
    return rows


def _find_consolidated(financial_rows: list[dict[str, Any]], concept: str, period_end: date, fiscal_period: str) -> tuple[int | None, str]:
    """Return (consolidated value, method) for a segment period from XBRL facts."""
    latest = [
        r
        for r in financial_rows
        if r["concept"] == concept
        and r["unit"] == "USD"
        and r["end_date"] == period_end
        and r["is_latest_for_period"]
        and r["form"] in ("10-K", "10-Q")
    ]
    if fiscal_period == "FY":
        annual = [r for r in latest if r["duration_days"] and r["duration_days"] >= 300]
        if annual:
            return int(annual[0]["value"]), "annual_fact"
        return None, "missing_annual_fact"
    if fiscal_period in ("Q1", "Q2", "Q3"):
        quarter = [r for r in latest if r["duration_days"] and 80 <= r["duration_days"] <= 100]
        if quarter:
            return int(quarter[0]["value"]), "quarter_fact"
        return None, "missing_quarter_fact"
    if fiscal_period == "Q4":
        annual = [r for r in latest if r["duration_days"] and r["duration_days"] >= 300]
        if not annual:
            return None, "missing_annual_fact_for_q4"
        fy_row = annual[0]
        fy_start = fy_row["start_date"]
        # Locate 9-month year-to-date fact ending at the same fiscal year's Sep 30.
        ytd = [
            r
            for r in financial_rows
            if r["concept"] == concept
            and r["unit"] == "USD"
            and r["is_latest_for_period"]
            and r["form"] in ("10-K", "10-Q")
            and r["start_date"] == fy_start
            and r["duration_days"] is not None
            and 260 <= r["duration_days"] <= 290
            and r["end_date"] < period_end
        ]
        if not ytd:
            return None, "missing_9m_ytd_fact_for_q4"
        ytd_row = max(ytd, key=lambda r: r["end_date"])
        return int(fy_row["value"]) - int(ytd_row["value"]), "fy_minus_9m_ytd"
    return None, "unsupported_period"


def reconcile_segments(
    segment_rows: list[dict[str, Any]],
    financial_rows: list[dict[str, Any]],
    filings_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    accession_set = {f["accession_number"] for f in filings_rows}
    by_period: dict[tuple[int, str, date], list[dict[str, Any]]] = defaultdict(list)
    for r in segment_rows:
        by_period[(r["fiscal_year"], r["fiscal_period"], r["period_end_date"])].append(r)

    period_checks: list[dict[str, Any]] = []
    errors: list[str] = []
    for (fy, fp, period_end), rows in sorted(by_period.items()):
        segments = sorted(r["segment"] for r in rows)
        if segments != sorted(EXPECTED_SEGMENTS):
            errors.append(f"{fy}-{fp}: expected segments {EXPECTED_SEGMENTS}, found {segments}")
        for r in rows:
            if r["revenue_usd"] <= 0:
                errors.append(f"{fy}-{fp} {r['segment']}: revenue_usd must be positive")
            expected_margin = _round_margin(r["revenue_usd"], r["operating_income_usd"])
            if abs(expected_margin - r["operating_margin_pct"]) > Decimal("0.01"):
                errors.append(
                    f"{fy}-{fp} {r['segment']}: margin {r['operating_margin_pct']} != recomputed {expected_margin}"
                )
            if r["source_accession"] not in accession_set:
                errors.append(f"{fy}-{fp} {r['segment']}: source_accession {r['source_accession']} not in filings_index")
            if not r["verified_by"]:
                errors.append(f"{fy}-{fp} {r['segment']}: missing verified_by")

        rev_sum = sum(r["revenue_usd"] for r in rows)
        oi_sum = sum(r["operating_income_usd"] for r in rows)
        cons_rev, rev_method = _find_consolidated(financial_rows, "RevenueFromContractWithCustomerExcludingAssessedTax", period_end, fp)
        cons_oi, oi_method = _find_consolidated(financial_rows, "OperatingIncomeLoss", period_end, fp)
        rev_delta = rev_sum - cons_rev if cons_rev is not None else None
        oi_delta = oi_sum - cons_oi if cons_oi is not None else None
        tol_rev = max(50_000_000, int(0.005 * cons_rev)) if cons_rev is not None else None
        rev_ok = rev_delta is not None and abs(rev_delta) <= tol_rev
        oi_ok = oi_delta is not None and abs(oi_delta) <= (max(50_000_000, int(0.005 * abs(cons_oi))) if cons_oi is not None else 0)
        if cons_rev is None:
            errors.append(f"{fy}-{fp}: could not reconcile segment revenue to consolidated net sales ({rev_method})")
        elif not rev_ok:
            errors.append(f"{fy}-{fp}: segment revenue sum {rev_sum} differs from consolidated {cons_rev} by {rev_delta}")
        period_checks.append(
            {
                "fiscal_year": fy,
                "fiscal_period": fp,
                "period_end_date": period_end.isoformat(),
                "segment_revenue_sum_usd": rev_sum,
                "consolidated_net_sales_usd": cons_rev,
                "revenue_delta_usd": rev_delta,
                "revenue_tolerance_usd": tol_rev,
                "revenue_within_tolerance": rev_ok,
                "revenue_reconciliation_method": rev_method,
                "segment_operating_income_sum_usd": oi_sum,
                "consolidated_operating_income_usd": cons_oi,
                "operating_income_delta_usd": oi_delta,
                "operating_income_within_tolerance": oi_ok,
                "operating_income_reconciliation_method": oi_method,
            }
        )
    return {
        "period_count": len(period_checks),
        "segment_row_count": len(segment_rows),
        "quarter_count": sum(1 for p in period_checks if p["fiscal_period"] != "FY"),
        "annual_period_count": sum(1 for p in period_checks if p["fiscal_period"] == "FY"),
        "tolerance_rule": "fail if |segment sum - consolidated| > max($50M, 0.5% of consolidated)",
        "all_revenue_checks_passed": all(p["revenue_within_tolerance"] for p in period_checks),
        "all_operating_income_checks_passed": all(p["operating_income_within_tolerance"] for p in period_checks),
        "periods": period_checks,
        "errors": errors,
    }


def segment_table(rows: list[dict[str, Any]]) -> pa.Table:
    cols = {name: [r.get(name) for r in rows] for name in SEGMENT_SCHEMA.names}
    return pa.Table.from_pydict(cols, schema=SEGMENT_SCHEMA)


# ---------------------------------------------------------------------------
# corporate_events
# ---------------------------------------------------------------------------
def build_corporate_events(
    seed_events: list[dict[str, Any]],
    manifest_urls: set[str],
    *,
    snapshot_id: str,
    as_of_date: str,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    errors: list[str] = []
    seen_ids: set[str] = set()
    for e in seed_events:
        eid = e.get("event_id") or ""
        if not eid or eid in seen_ids:
            errors.append(f"duplicate or missing event_id: {eid!r}")
        seen_ids.add(eid)
        event_date = e.get("event_date")
        try:
            date.fromisoformat(event_date)
        except Exception:
            errors.append(f"{eid}: invalid event_date {event_date!r}")
        if e.get("event_sk") != f"{event_date}#{eid}":
            errors.append(f"{eid}: event_sk must be '<event_date>#<event_id>'")
        if e.get("event_category") not in ALLOWED_EVENT_CATEGORIES:
            errors.append(f"{eid}: invalid event_category {e.get('event_category')!r}")
        if e.get("status") not in ALLOWED_EVENT_STATUSES:
            errors.append(f"{eid}: invalid status {e.get('status')!r}")
        if e.get("source_type") not in ALLOWED_SOURCE_TYPES:
            errors.append(f"{eid}: invalid source_type {e.get('source_type')!r}")
        if e.get("confidence") != "VERIFIED":
            errors.append(f"{eid}: confidence must be VERIFIED")
        if e.get("source_url") not in manifest_urls:
            errors.append(f"{eid}: source_url not present in manifest: {e.get('source_url')}")
        amt = e.get("amount_usd")
        if amt is not None and (not isinstance(amt, (int, float)) or amt <= 0):
            errors.append(f"{eid}: amount_usd must be null or positive")
        if not e.get("summary"):
            errors.append(f"{eid}: summary is required")
        out.append(
            {
                "event_id": eid,
                "event_category": e["event_category"],
                "event_sk": f"{event_date}#{eid}",
                "title": e["title"],
                "event_date": event_date,
                "status": e["status"],
                "status_as_of": e.get("status_as_of") or as_of_date,
                "counterparty": e.get("counterparty"),
                "amount_usd": amt,
                "amount_as_stated": e.get("amount_as_stated"),
                "business_segment": e.get("business_segment") or "n/a",
                "summary": e["summary"],
                "source_type": e["source_type"],
                "source_url": e["source_url"],
                "source_doc_id": e.get("source_doc_id"),
                "related_categories": e.get("related_categories") or None,
                "confidence": "VERIFIED",
                "notes": e.get("notes") or "",
                "snapshot_id": snapshot_id,
            }
        )
    # partition size check
    parts = Counter(e["event_category"] for e in out)
    for cat, count in parts.items():
        if count > 50:
            errors.append(f"partition {cat} has {count} items (>50 DynamoDB query cap)")
    if errors:
        raise ValueError("corporate_events validation failed: " + "; ".join(errors[:10]))
    out.sort(key=lambda x: (x["event_date"], x["event_id"]))
    return out


# ---------------------------------------------------------------------------
# Reporting + main
# ---------------------------------------------------------------------------
def discovery_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# XBRL concept discovery report",
        "",
        f"- Taxonomy: `{report['taxonomy']}`; CIK: `{report['cik']}`",
        f"- Allowed forms: {', '.join(report['allowed_forms'])}; allowed units: {', '.join(report['allowed_units'])}",
        f"- Roles configured: {report['role_count']}; unique concepts selected: {report['unique_concepts_selected']}",
        f"- Rows written: {report['row_count']:,}",
        f"- Skipped forms: {report['skipped_forms']}",
        "",
        "| Role | Found tags | Missing candidates | Rows |",
        "|---|---|---|---|",
    ]
    for r in report["roles"]:
        lines.append(
            f"| `{r['role']}` | {', '.join(f'`{t}`' for t in r['found_tags']) or '-'} | "
            f"{', '.join(f'`{t}`' for t in r['missing_tags']) or '-'} | {sum(report['tag_stats'].get(t, {}).get('row_count', 0) for t in r['found_tags'])} |"
        )
    lines += ["", "## Legacy/current overlap years", ""]
    for role, years in report["legacy_current_overlap_years"].items():
        lines.append(f"- `{role}`: {years if years else 'none'}")
    lines += ["", "## Tag coverage", "", "| Tag | Role | Rows | Units / coverage |", "|---|---|---|---|"]
    for tag, stats in sorted(report["tag_stats"].items()):
        units = "; ".join(
            f"{u}: {info['count']} facts {info['min_end']}..{info['max_end']}" for u, info in stats["units"].items()
        )
        lines.append(f"| `{tag}` | `{stats['role']}` | {stats['row_count']} | {units} |")
    return "\n".join(lines) + "\n"


def write_parquet(table: pa.Table, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    pq.write_table(table, tmp)
    tmp.replace(path)
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build normalized structured data from frozen raw snapshot + seeds")
    parser.add_argument("--raw-sec", default=str(RAW_SEC))
    parser.add_argument("--seed-dir", default=str(SEED_DIR))
    parser.add_argument("--out-dir", default=str(CURATED_DIR))
    args = parser.parse_args(argv)

    sources_cfg = load_config("sources")
    concepts_cfg = load_config("concepts")
    snapshot_id = str(sources_cfg["snapshot_id"])
    raw_sec = Path(args.raw_sec)
    seed_dir = Path(args.seed_dir)
    out_dir = Path(args.out_dir)

    companyfacts = json.loads((raw_sec / "companyfacts.json").read_text(encoding="utf-8"))
    submissions = json.loads((raw_sec / "submissions.json").read_text(encoding="utf-8"))

    cik = str(sources_cfg["company"]["cik"]).zfill(10)
    financial_rows, report = build_financial_facts(companyfacts, concepts_cfg, cik)
    filings_rows = build_filings_index(submissions, sources_cfg)

    segment_rows = load_segment_seed(seed_dir / "segment_quarterly.csv")
    reconciliation = reconcile_segments(segment_rows, financial_rows, filings_rows)
    if reconciliation["errors"]:
        raise SystemExit("segment reconciliation errors:\n  " + "\n  ".join(reconciliation["errors"]))

    manifest = load_manifest(snapshot_id)
    if not manifest:
        raise SystemExit(f"missing snapshot manifest for {snapshot_id}; run fetch_sec.py and fetch_press.py first")
    manifest_urls = {a["url"] for a in manifest.get("artifacts", []) if a.get("url")}
    seed_events = json.loads((seed_dir / "corporate_events.json").read_text(encoding="utf-8"))
    events = build_corporate_events(
        seed_events, manifest_urls, snapshot_id=snapshot_id, as_of_date=str(sources_cfg["as_of_date"])
    )

    write_parquet(financial_facts_table(financial_rows), out_dir / "financial_facts.parquet")
    write_parquet(filings_table(filings_rows), out_dir / "filings_index.parquet")
    write_parquet(segment_table(segment_rows), out_dir / "segment_quarterly.parquet")
    write_json(out_dir / "corporate_events.json", events)
    write_json(out_dir / "segment_reconciliation.json", reconciliation)
    write_json(out_dir / "concept_discovery_report.json", report)
    write_text(out_dir / "concept_discovery_report.md", discovery_markdown(report))

    print(f"financial_facts: {len(financial_rows):,} rows ({report['unique_concepts_selected']} concepts)")
    print(f"filings_index:   {len(filings_rows):,} rows")
    print(f"segment_quarterly: {len(segment_rows):,} rows; reconciliation periods: {reconciliation['period_count']} "
          f"(revenue checks passed={reconciliation['all_revenue_checks_passed']}, OI checks passed={reconciliation['all_operating_income_checks_passed']})")
    print(f"corporate_events: {len(events):,} rows; categories={dict(sorted(Counter(e['event_category'] for e in events).items()))}")
    print(f"Wrote curated outputs to {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
