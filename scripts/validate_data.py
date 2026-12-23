#!/usr/bin/env python3
"""Validate the frozen snapshot, curated tables and KB documents.

Runs snapshot validation invariants and writes:
  artifacts/phase1/data_quality_report.md
  artifacts/phase1/data_quality_report.json
  artifacts/phase1/manifest_hash.txt
  data/qa/data_quality_report.md / .json (gitignored copy)

Exits non-zero on any failed invariant. No AWS calls.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from common import (
    PROJECT_ROOT,
    is_example_email,
    load_acl_roles,
    load_config,
    sha256_file,
    utc_now,
    write_json,
    write_text,
)
from manifest import load_manifest
from plan_snapshot import PLAN_PATH

ARTIFACTS_DIR = PROJECT_ROOT / "artifacts" / "phase1"
QA_DIR = PROJECT_ROOT / "data" / "qa"
CURATED_DIR = PROJECT_ROOT / "data" / "curated"
KB_DIR = PROJECT_ROOT / "data" / "kb"

ALLOWED_STATUSES = {"ANNOUNCED", "CLOSED", "TERMINATED", "COMPLETED", "ONGOING"}
ALLOWED_CATEGORIES = {
    "ACQUISITION", "INVESTMENT", "PARTNERSHIP", "INFRASTRUCTURE", "LEADERSHIP",
    "CAPITAL_RETURN", "WORKFORCE", "REGULATORY", "FINANCING", "OTHER",
}
ALLOWED_SOURCE_TYPES = {"PRESS_RELEASE", "SEC_FILING", "EARNINGS_RELEASE"}
EXPECTED_SEGMENTS = {"North America", "International", "AWS"}
REQUIRED_META = ("doc_type", "company", "published_date", "source_url", "sensitivity")


class Checks:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, check_id: str, description: str, passed: bool, details: str = "") -> bool:
        self.items.append({"id": check_id, "description": description, "passed": bool(passed), "details": details})
        return bool(passed)

    @property
    def failed(self) -> list[dict[str, Any]]:
        return [c for c in self.items if not c["passed"]]

    @property
    def ok(self) -> bool:
        return not self.failed


def _load_table(path: Path) -> list[dict[str, Any]]:
    return pq.read_table(path).to_pylist()


def _parse_date(value: Any) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _to_float(v: Any) -> float | None:
    if v is None:
        return None
    return float(v)


def validate_all(
    *,
    cfg: dict[str, Any],
    manifest: dict[str, Any],
    plan: dict[str, Any],
    curated_dir: Path,
    kb_dir: Path,
    roles: dict[str, str],
    require_real_acl_bucket: bool = False,
) -> dict[str, Any]:
    checks = Checks()
    warnings: list[str] = []
    snapshot_id = str(cfg["snapshot_id"])
    as_of = str(cfg["as_of_date"])
    manifest_hash = manifest.get("manifest_hash")

    # ------------------------------------------------------------------
    # Manifest / snapshot
    # ------------------------------------------------------------------
    artifacts = manifest.get("artifacts", [])
    artifact_by_id = {a.get("artifact_id"): a for a in artifacts}
    manifest_urls = {a.get("url") for a in artifacts if a.get("url")}
    checks.add("snapshot.manifest_identity", "Manifest snapshot_id/as_of_date match config",
               manifest.get("snapshot_id") == snapshot_id and manifest.get("as_of_date") == as_of,
               f"snapshot_id={manifest.get('snapshot_id')}, as_of={manifest.get('as_of_date')}")
    checks.add("snapshot.manifest_hash_present", "Manifest hash recorded", bool(manifest_hash), str(manifest_hash or ""))
    required_fields = ("artifact_id", "source_system", "retrieved_at", "sha256", "bytes", "local_path", "scope_tags")
    missing_fields = [a.get("artifact_id") for a in artifacts if any(k not in a or a.get(k) in (None, "") for k in required_fields if k not in ("url",))]
    checks.add("snapshot.manifest_required_fields", "Every manifest artifact has required provenance fields", not missing_fields,
               f"missing={missing_fields[:5]}")
    hash_mismatches = []
    for a in artifacts:
        p = PROJECT_ROOT / a.get("local_path", "")
        if not p.exists():
            hash_mismatches.append(f"{a.get('artifact_id')}: missing file")
            continue
        if sha256_file(p) != a.get("sha256"):
            hash_mismatches.append(f"{a.get('artifact_id')}: sha256 mismatch")
    checks.add("snapshot.raw_files_hash_match", "All manifest raw files exist and match SHA-256", not hash_mismatches,
               f"checked={len(artifacts)}; mismatches={hash_mismatches[:5]}")
    sec_planned = {d["artifact_id"] for d in plan.get("sec_documents", [])}
    sec_in_manifest = {a["artifact_id"] for a in artifacts if a.get("source_system") == "SEC" and not a.get("artifact_id", "").startswith(("sec:metadata:", "sec:filing-index:"))}
    checks.add("snapshot.sec_plan_complete", "All planned SEC documents are in the manifest", sec_planned == sec_in_manifest,
               f"planned={len(sec_planned)}, manifest={len(sec_in_manifest)}")
    press_planned = {d["artifact_id"] for d in plan.get("press_documents", [])}
    press_manifest = {a["artifact_id"] for a in artifacts if a.get("source_system") == "PRESS"}
    checks.add("snapshot.press_plan_complete", "All curated Press Center items fetched", press_planned == press_manifest,
               f"planned={len(press_planned)}, fetched={len(press_manifest)}")
    news_planned = {d["artifact_id"] for d in plan.get("news_documents", [])}
    news_manifest = {a["artifact_id"] for a in artifacts if a.get("source_system") == "NEWS"}
    checks.add("snapshot.news_plan_complete", "All allowlisted About Amazon News posts fetched", news_planned == news_manifest,
               f"planned={len(news_planned)}, fetched={len(news_manifest)}")
    failures_path = PROJECT_ROOT / "artifacts" / "phase1" / "press_fetch_failures.json"
    press_failures = []
    if failures_path.exists():
        press_failures = json.loads(failures_path.read_text(encoding="utf-8")).get("failures", [])
    checks.add("snapshot.press_no_failures", "No silent press/news fetch failures", not press_failures, f"failures={len(press_failures)}")
    checks.add("snapshot.no_real_emails_in_manifest", "Manifest contains no real email addresses",
               all(is_example_email(m) for m in __import__("re").findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", json.dumps(manifest))),
               "emails checked (examples allowed only)")

    # ------------------------------------------------------------------
    # financial_facts
    # ------------------------------------------------------------------
    ff_path = curated_dir / "financial_facts.parquet"
    ff = _load_table(ff_path) if ff_path.exists() else []
    report = json.loads((curated_dir / "concept_discovery_report.json").read_text(encoding="utf-8")) if (curated_dir / "concept_discovery_report.json").exists() else {}
    checks.add("financial_facts.present", "financial_facts.parquet exists and is non-empty", bool(ff), f"rows={len(ff)}")
    keys = [r["fact_key"] for r in ff]
    checks.add("financial_facts.fact_key_unique", "fact_key is unique", len(keys) == len(set(keys)),
               f"rows={len(keys)}, unique={len(set(keys))}")
    allowed_units = set(cfg.get("concepts", {}).get("allowed_units", [])) if isinstance(cfg.get("concepts"), dict) else set()
    checks.add("financial_facts.units_allowed", "All units are allowed (USD, USD/shares, shares)",
               {r["unit"] for r in ff} <= {"USD", "USD/shares", "shares"},
               f"units={dict(Counter(r['unit'] for r in ff))}")
    null_values = [r["fact_key"] for r in ff if r["value"] is None]
    checks.add("financial_facts.values_not_null", "No null values", not null_values, f"nulls={len(null_values)}")
    bad_dates = [r["fact_key"] for r in ff if r["start_date"] is not None and r["end_date"] is not None and _parse_date(r["end_date"]) < _parse_date(r["start_date"])]
    checks.add("financial_facts.date_order", "end_date >= start_date when both exist", not bad_dates, f"violations={len(bad_dates)}")
    groups: dict[tuple, int] = defaultdict(int)
    for r in ff:
        groups[(r["concept"], r["unit"], r["start_date"], r["end_date"])] += int(bool(r["is_latest_for_period"]))
    bad_latest = [k for k, n in groups.items() if n != 1]
    checks.add("financial_facts.latest_flag_exactly_one", "is_latest_for_period is true exactly once per period group",
               not bad_latest, f"groups={len(groups)}, bad={len(bad_latest)}")
    unresolved_roles = [r["role"] for r in report.get("roles", []) if not r.get("resolved")]
    checks.add("financial_facts.concept_roles_resolved", "Every configured concept role resolves to >=1 tag in snapshot",
               bool(report.get("roles")) and not unresolved_roles, f"roles={len(report.get('roles', []))}, unresolved={unresolved_roles}")
    checks.add("financial_facts.core_flag_all_true", "All included concepts are in the curated concepts.yaml list",
               all(bool(r["is_core_concept"]) for r in ff), f"rows={len(ff)}")
    forms = Counter(r["form"] for r in ff)
    checks.add("financial_facts.forms_financial_only", "Only 10-K/10-Q/8-K forms included (DEF 14A excluded)", set(forms) <= {"10-K", "10-Q", "8-K"}, f"forms={dict(forms)}")
    checks.add("financial_facts.row_count_band", "Row count is in the planned 5k-20k band", 5000 <= len(ff) <= 20000, f"rows={len(ff)}")
    overlap = report.get("legacy_current_overlap_years", {})
    checks.add("financial_facts.legacy_overlap_recorded", "Legacy/current tag overlap years recorded (net_sales and capex)",
               "net_sales" in overlap and "capex" in overlap, f"overlap={overlap}")

    # ------------------------------------------------------------------
    # filings_index
    # ------------------------------------------------------------------
    fi_path = curated_dir / "filings_index.parquet"
    fi = _load_table(fi_path) if fi_path.exists() else []
    fi_accs = [r["accession_number"] for r in fi]
    checks.add("filings_index.unique_accession", "filings_index accession_number is unique", len(fi_accs) == len(set(fi_accs)),
               f"rows={len(fi)}")
    bad_fi_dates = []
    for r in fi:
        try:
            fd = _parse_date(r["filing_date"])
            if r["report_date"] is not None:
                rd = _parse_date(r["report_date"])
                # DEF 14A reportDate is the annual-meeting date, which is after the filing date.
                if r["form"] != "DEF 14A" and rd > fd:
                    bad_fi_dates.append(r["accession_number"])
        except Exception:
            bad_fi_dates.append(r["accession_number"])
    checks.add("filings_index.valid_dates", "Filing dates valid; report_date <= filing_date for 10-K/10-Q/8-K (DEF 14A report_date is meeting date)",
               not bad_fi_dates, f"violations={len(bad_fi_dates)}")
    fi_acc_set = set(fi_accs)
    kb_sec_manifest = json.loads((kb_dir / "kb_docs_manifest.json").read_text(encoding="utf-8")) if (kb_dir / "kb_docs_manifest.json").exists() else {}
    sec_docs_kb = [d for d in kb_sec_manifest.get("documents", []) if d.get("source_system") == "SEC"]
    sec_missing_index = [d["accession_number"] for d in sec_docs_kb if d["accession_number"] not in fi_acc_set]
    checks.add("filings_index.curated_forms_present", "Every SEC KB document accession exists in filings_index",
               not sec_missing_index, f"checked={len(sec_docs_kb)}, missing={sec_missing_index[:5]}")
    raw_missing = []
    for d in sec_docs_kb:
        art = artifact_by_id.get(d.get("artifact_id"))
        if not art or not (PROJECT_ROOT / art["local_path"]).exists():
            raw_missing.append(d["doc_id"])
    checks.add("filings_index.primary_docs_in_raw_snapshot", "Primary docs/exhibits for curated SEC forms exist in raw snapshot",
               not raw_missing, f"missing={raw_missing[:5]}")

    # ------------------------------------------------------------------
    # segment_quarterly
    # ------------------------------------------------------------------
    sq_path = curated_dir / "segment_quarterly.parquet"
    sq = _load_table(sq_path) if sq_path.exists() else []
    recon = json.loads((curated_dir / "segment_reconciliation.json").read_text(encoding="utf-8")) if (curated_dir / "segment_reconciliation.json").exists() else {}
    checks.add("segment_quarterly.present", "segment_quarterly.parquet exists", bool(sq), f"rows={len(sq)}")
    by_period: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    for r in sq:
        by_period[(int(r["fiscal_year"]), r["fiscal_period"])].append(r)
    bad_segments = [f"{y}-{p}" for (y, p), rows in by_period.items() if {r["segment"] for r in rows} != EXPECTED_SEGMENTS or len(rows) != 3]
    checks.add("segment_quarterly.three_segments", "Exactly three expected segments per fiscal period", not bad_segments,
               f"periods={len(by_period)}, bad={bad_segments}")
    dup_segments = len(sq) - len({(int(r["fiscal_year"]), r["fiscal_period"], r["segment"]) for r in sq})
    checks.add("segment_quarterly.no_duplicate_rows", "No duplicate (fiscal_year, fiscal_period, segment)", dup_segments == 0,
               f"duplicates={dup_segments}")
    margin_errors = []
    for r in sq:
        expected = (Decimal(r["operating_income_usd"]) * Decimal(100) / Decimal(r["revenue_usd"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if abs(expected - Decimal(r["operating_margin_pct"])) > Decimal("0.01"):
            margin_errors.append(f"{r['fiscal_year']}-{r['fiscal_period']} {r['segment']}")
    checks.add("segment_quarterly.margin_arithmetic", "Operating margin recomputation matches stored value", not margin_errors,
               f"violations={margin_errors[:5]}")
    checks.add("segment_quarterly.revenue_reconciliation", "Segment revenue sum reconciles to consolidated net sales within tolerance",
               bool(recon.get("all_revenue_checks_passed")), f"periods={recon.get('period_count')}; tolerance={recon.get('tolerance_rule')}")
    checks.add("segment_quarterly.operating_income_reconciliation", "Segment operating income sum reconciles to consolidated operating income within tolerance",
               bool(recon.get("all_operating_income_checks_passed")), f"periods={recon.get('period_count')}")
    bad_src = [f"{r['fiscal_year']}-{r['fiscal_period']} {r['segment']}" for r in sq if r["source_accession"] not in fi_acc_set]
    checks.add("segment_quarterly.source_accessions_exist", "Every source_accession exists in filings_index", not bad_src, f"missing={bad_src[:5]}")
    bad_urls = [r["source_accession"] for r in sq if r["source_url"] not in manifest_urls]
    checks.add("segment_quarterly.source_urls_in_manifest", "Every segment source_url exists in manifest", not bad_urls, f"missing={len(bad_urls)}")
    unverified_seg = [r["segment"] for r in sq if not r.get("verified_by")]
    checks.add("segment_quarterly.verified_rows", "Every segment row carries verified_by sign-off", not unverified_seg,
               f"verified_by={dict(Counter(r.get('verified_by') for r in sq))}")
    quarter_count = sum(1 for (_, p) in by_period if p != "FY")
    checks.add("segment_quarterly.quarter_count", "8-12 recent quarters plus annual rows", 8 <= quarter_count <= 12,
               f"quarters={quarter_count}, annual={len(by_period) - quarter_count}")

    # ------------------------------------------------------------------
    # corporate_events
    # ------------------------------------------------------------------
    ev_path = curated_dir / "corporate_events.json"
    events = json.loads(ev_path.read_text(encoding="utf-8")) if ev_path.exists() else []
    checks.add("corporate_events.present", "corporate_events.json exists", bool(events), f"rows={len(events)}")
    ids = [e["event_id"] for e in events]
    checks.add("corporate_events.unique_event_id", "One item per event_id", len(ids) == len(set(ids)), f"rows={len(ids)}")
    sks = [e["event_sk"] for e in events]
    checks.add("corporate_events.unique_event_sk", "event_sk is unique", len(sks) == len(set(sks)), f"rows={len(sks)}")
    parts = Counter(e["event_category"] for e in events)
    checks.add("corporate_events.partition_size", "Every DynamoDB partition has <=50 items", all(v <= 50 for v in parts.values()),
               f"partitions={dict(sorted(parts.items()))}")
    bad_ev_dates = []
    for e in events:
        try:
            date.fromisoformat(e["event_date"])
            if e["event_sk"] != f"{e['event_date']}#{e['event_id']}":
                bad_ev_dates.append(e["event_id"])
        except Exception:
            bad_ev_dates.append(e["event_id"])
    checks.add("corporate_events.valid_dates_and_sk", "event_date is valid ISO and event_sk = <event_date>#<event_id>", not bad_ev_dates,
               f"violations={bad_ev_dates[:5]}")
    bad_category = [e["event_id"] for e in events if e["event_category"] not in ALLOWED_CATEGORIES]
    checks.add("corporate_events.category_enum", "event_category is in allowed enum", not bad_category, f"violations={bad_category[:5]}")
    bad_status = [e["event_id"] for e in events if e["status"] not in ALLOWED_STATUSES]
    checks.add("corporate_events.status_enum", "status is in allowed enum", not bad_status, f"violations={bad_status[:5]}")
    bad_src_type = [e["event_id"] for e in events if e["source_type"] not in ALLOWED_SOURCE_TYPES]
    checks.add("corporate_events.source_type_enum", "source_type is in allowed enum", not bad_src_type, f"violations={bad_src_type[:5]}")
    bad_ev_urls = [e["event_id"] for e in events if e["source_url"] not in manifest_urls]
    checks.add("corporate_events.source_urls_in_manifest", "Every source_url appears in manifest", not bad_ev_urls, f"missing={len(bad_ev_urls)}")
    kb_doc_ids = {d["doc_id"] for d in kb_sec_manifest.get("documents", [])}
    bad_docids = [e["event_id"] for e in events if e.get("source_doc_id") not in kb_doc_ids]
    checks.add("corporate_events.source_doc_ids_in_kb", "Every source_doc_id exists in generated KB docs", not bad_docids,
               f"missing={bad_docids[:5]}")
    bad_amounts = [e["event_id"] for e in events if e.get("amount_usd") is not None and float(e["amount_usd"]) <= 0]
    checks.add("corporate_events.amounts_positive", "amount_usd is null or positive", not bad_amounts, f"violations={bad_amounts[:5]}")
    not_verified = [e["event_id"] for e in events if e.get("confidence") != "VERIFIED"]
    checks.add("corporate_events.all_verified", "Every row is VERIFIED", not not_verified, f"violations={len(not_verified)}")
    cats_ge3 = [c for c, n in parts.items() if n >= 3]
    checks.add("corporate_events.category_breadth", "At least 4 categories with >=3 rows", len(cats_ge3) >= 4,
               f"categories>=3: {sorted(cats_ge3)}")
    checks.add("corporate_events.row_count_band", "30-60 curated events", 30 <= len(events) <= 60, f"rows={len(events)}")
    if parts.get("ACQUISITION", 0) < 8:
        warnings.append(
            f"ACQUISITION has {parts.get('ACQUISITION', 0)} rows vs plan target 8-12: the frozen snapshot documents only four named acquisitions/terminations (MGM, One Medical, iRobot, Globalstar). No events were fabricated."
        )

    # ------------------------------------------------------------------
    # KB documents, metadata sidecars, ACL
    # ------------------------------------------------------------------
    kb_manifest = kb_sec_manifest
    kb_docs = kb_manifest.get("documents", [])
    planned_total = len(plan.get("sec_documents", [])) + len(plan.get("press_documents", [])) + len(plan.get("news_documents", [])) + len(plan.get("synthetic_documents", []))
    checks.add("kb.doc_count_matches_plan", "KB document count matches snapshot plan", len(kb_docs) == planned_total,
               f"planned={planned_total}, generated={len(kb_docs)}")
    missing_docs, missing_sidecars, hash_bad, short_docs = [], [], [], []
    for d in kb_docs:
        p = Path(d["local_path"])
        sp = Path(d["sidecar_path"])
        if not p.exists():
            missing_docs.append(d["doc_id"])
            continue
        if not sp.exists():
            missing_sidecars.append(d["doc_id"])
            continue
        if sha256_file(p) != d["sha256"] or sha256_file(sp) != d["sidecar_sha256"]:
            hash_bad.append(d["doc_id"])
        if p.stat().st_size < 300:
            short_docs.append(d["doc_id"])
    checks.add("kb.files_and_sidecars_exist", "Every KB doc and sidecar exists on disk", not missing_docs and not missing_sidecars,
               f"missing_docs={len(missing_docs)}, missing_sidecars={len(missing_sidecars)}")
    checks.add("kb.doc_hashes_match", "KB doc and sidecar SHA-256 match manifest", not hash_bad, f"mismatches={len(hash_bad)}")
    checks.add("kb.min_length", "Every KB doc is >=300 chars", not short_docs, f"short={short_docs[:5]}")

    meta_errors: list[str] = []
    sidecar_acl_docs: list[str] = []
    for d in kb_docs:
        sp = Path(d["sidecar_path"])
        if not sp.exists():
            continue
        sidecar = json.loads(sp.read_text(encoding="utf-8"))
        attrs = sidecar.get("metadataAttributes", {})
        for key in REQUIRED_META:
            if key not in attrs or not attrs[key].get("value"):
                meta_errors.append(f"{d['doc_id']}: missing metadata {key}")
        if d["doc_type"] in ("10-K", "10-Q", "8-K-earnings"):
            for key in ("fiscal_year", "fiscal_period"):
                if key not in attrs:
                    meta_errors.append(f"{d['doc_id']}: missing {key}")
        if d["source_system"] == "SEC" and "accession_number" not in attrs:
            meta_errors.append(f"{d['doc_id']}: missing accession_number")
        if "accessControlList" in sidecar:
            sidecar_acl_docs.append(d["doc_id"])
        sens = attrs.get("sensitivity", {}).get("value", {}).get("stringValue")
        if d["sensitivity"] == "synthetic-restricted":
            if sens != "synthetic-restricted":
                meta_errors.append(f"{d['doc_id']}: restricted doc sensitivity mismatch")
            if not d["doc_id"].startswith("restricted/"):
                meta_errors.append(f"{d['doc_id']}: restricted doc outside restricted/ prefix")
        elif d["doc_id"].startswith("restricted/"):
            meta_errors.append(f"{d['doc_id']}: non-restricted doc in restricted/ prefix")
        elif sens != "public":
            meta_errors.append(f"{d['doc_id']}: public doc sensitivity mismatch")
    checks.add("kb.required_metadata", "Every KB doc has required metadata attributes", not meta_errors, f"errors={meta_errors[:5]}")
    checks.add("kb.per_doc_acl_only_on_expected_doc", "Only the configured per-document override doc has accessControlList in sidecar",
               sidecar_acl_docs == ["restricted/SYNTHETIC_board_update.md"], f"docs_with_sidecar_acl={sidecar_acl_docs}")

    restricted_docs = [d for d in kb_docs if d["sensitivity"] == "synthetic-restricted"]
    restricted_texts = {}
    for d in restricted_docs:
        p = Path(d["local_path"])
        if p.exists():
            restricted_texts[d["doc_id"]] = p.read_text(encoding="utf-8")
    label_errors = [doc_id for doc_id, text in restricted_texts.items() if "SYNTHETIC" not in text.upper() or "NOT REAL AMAZON INFORMATION" not in text.upper()]
    checks.add("kb.synthetic_restricted_labelled", "Synthetic restricted docs are clearly labelled SYNTHETIC", not label_errors and len(restricted_docs) >= 3,
               f"restricted_docs={len(restricted_docs)}, label_errors={label_errors}")

    acl_path = kb_dir / cfg["kb"].get("restricted_prefix", "restricted/") / "global-acl.json"
    acl_entries = []
    acl_errors: list[str] = []
    if not acl_path.exists():
        acl_errors.append("global-acl.json missing")
    else:
        try:
            acl_entries = json.loads(acl_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            acl_errors.append(f"global-acl.json parse error: {type(exc).__name__}")
    roster_emails = set(roles.values())
    placeholder_acl = False
    if isinstance(acl_entries, list):
        for entry in acl_entries:
            if not entry.get("keyPrefix", "").startswith("s3://"):
                acl_errors.append(f"bad keyPrefix {entry.get('keyPrefix')}")
            if "<KB_BUCKET>" in entry.get("keyPrefix", ""):
                placeholder_acl = True
                if require_real_acl_bucket:
                    acl_errors.append("global ACL still uses placeholder bucket")
            for acl in entry.get("aclEntries", []):
                if acl.get("Type") != "USER" or acl.get("Access") not in ("ALLOW", "DENY"):
                    acl_errors.append(f"bad acl entry in {entry.get('keyPrefix')}")
                if acl.get("Name") not in roster_emails:
                    acl_errors.append(f"ACL email not in local role roster for {entry.get('keyPrefix')}")
        prefixes = {e.get("keyPrefix") for e in acl_entries}
        expected_prefixes = {f"s3://{kb_manifest.get('kb_bucket')}/{cfg['kb'].get('restricted_prefix', 'restricted/')}{s['file']}" for s in cfg.get("synthetic_restricted_docs", [])}
        if prefixes != expected_prefixes:
            acl_errors.append("global ACL keyPrefix set does not match configured synthetic restricted docs")
    if placeholder_acl and not require_real_acl_bucket:
        warnings.append("Global ACL keyPrefix uses placeholder <KB_BUCKET> (pending stack deploy).")
    checks.add("kb.global_acl_valid", "Generated global-acl.json parses, covers all restricted docs, and emails match local roster",
               not acl_errors, f"entries={len(acl_entries) if isinstance(acl_entries, list) else 0}; errors={acl_errors[:5]}")
    checks.add("kb.roles_roster_shape", "Local ACL role roster has analyst and lead entries", set(roles) == {"analyst", "lead"},
               f"roles={sorted(roles)}")
    # ensure no real emails leaked into public docs
    real_email_hits = []
    for d in kb_docs:
        p = Path(d["local_path"])
        if not p.exists():
            continue
        txt = p.read_text(encoding="utf-8", errors="replace")
        for email in __import__("re").findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", txt):
            if not is_example_email(email):
                # Press releases can legitimately include public media contact emails; record as warning only.
                real_email_hits.append((d["doc_id"], email.split("@")[1]))
    if real_email_hits:
        warnings.append(f"Public source documents contain {len(real_email_hits)} email address(es) (public press contacts in fetched pages); these are untracked generated KB docs, not tracked files.")

    report_obj = {
        "checked_at": utc_now(),
        "snapshot_id": snapshot_id,
        "as_of_date": as_of,
        "status": "PASS" if checks.ok else "FAIL",
        "manifest_hash": manifest_hash,
        "counts": {
            "manifest_artifacts": len(artifacts),
            "financial_facts_rows": len(ff),
            "financial_facts_concepts": len({r["concept"] for r in ff}),
            "filings_index_rows": len(fi),
            "segment_quarterly_rows": len(sq),
            "segment_quarters": quarter_count,
            "segment_annual_periods": len(by_period) - quarter_count,
            "corporate_events_rows": len(events),
            "corporate_events_by_category": dict(sorted(parts.items())),
            "kb_documents": len(kb_docs),
            "kb_documents_by_type": kb_manifest.get("counts_by_doc_type", {}),
            "kb_documents_by_sensitivity": kb_manifest.get("counts_by_sensitivity", {}),
            "kb_total_bytes": kb_manifest.get("total_bytes") or sum(Path(d["local_path"]).stat().st_size for d in kb_docs if Path(d["local_path"]).exists()),
        },
        "checks": checks.items,
        "failed_checks": checks.failed,
        "warnings": warnings,
        "segment_reconciliation": recon,
        "legacy_current_overlap_years": overlap,
        "reviewer_signoffs": {
            "segment_quarterly_verified_by": dict(Counter(r.get("verified_by") for r in sq)),
            "corporate_events_confidence": dict(Counter(e.get("confidence") for e in events)),
            "note": "Segment rows carry automated cross-check + agent-review labels only; human reviewer initials/date sign-off is still pending and is required before freezing the golden set for Phase 3.",
        },
        "samples": {
            "financial_facts": [{k: str(v) for k, v in r.items()} for r in ff[:3]],
            "segment_quarterly": [{k: str(v) for k, v in r.items()} for r in sq[:3]],
            "corporate_events": [{k: v for k, v in e.items() if k in ("event_id", "event_category", "title", "event_date", "status", "amount_usd")} for e in events[:3]],
            "filings_index": [{k: str(v) for k, v in r.items()} for r in fi[:3]],
        },
    }
    return report_obj


def render_markdown(report: dict[str, Any]) -> str:
    counts = report["counts"]
    lines = [
        "# Phase 1 Data Quality Report",
        "",
        f"- Generated: {report['checked_at']}",
        f"- Snapshot: `{report['snapshot_id']}` (as of `{report['as_of_date']}`)",
        f"- Manifest hash: `{report['manifest_hash']}`",
        f"- Overall status: **{report['status']}** ({sum(1 for c in report['checks'] if c['passed'])}/{len(report['checks'])} checks passed)",
        "",
        "## Row counts",
        "",
        "| Artifact | Count |",
        "|---|---|",
        f"| Manifest artifacts | {counts['manifest_artifacts']} |",
        f"| financial_facts | {counts['financial_facts_rows']:,} rows / {counts['financial_facts_concepts']} concepts |",
        f"| filings_index | {counts['filings_index_rows']} rows |",
        f"| segment_quarterly | {counts['segment_quarterly_rows']} rows ({counts['segment_quarters']} quarters + {counts['segment_annual_periods']} annual periods) |",
        f"| corporate_events | {counts['corporate_events_rows']} rows |",
        f"| KB documents | {counts['kb_documents']} docs ({counts['kb_documents_by_type']}) |",
        f"| KB sensitivity | {counts['kb_documents_by_sensitivity']} |",
        f"| KB total bytes | {counts['kb_total_bytes']:,} |",
        "",
        "## Checks",
        "",
        "| Check | Status | Details |",
        "|---|---|---|",
    ]
    for c in report["checks"]:
        status = "PASS" if c["passed"] else "FAIL"
        detail = str(c.get("details") or "").replace("|", "\\|")[:300]
        lines.append(f"| `{c['id']}` — {c['description']} | {status} | {detail} |")
    if report["warnings"]:
        lines += ["", "## Warnings / documented deviations", ""]
        for w in report["warnings"]:
            lines.append(f"- {w}")
    lines += [
        "",
        "## Segment reconciliation (segment sum vs consolidated XBRL)",
        "",
        f"Tolerance rule: {report['segment_reconciliation'].get('tolerance_rule', '')}",
        "",
        "| Period | Period end | Segment revenue sum (USD) | Consolidated net sales (USD) | Delta (USD) | Method | Segment OI sum (USD) | Consolidated OI (USD) | OI delta (USD) |",
        "|---|---|---:|---:|---:|---|---:|---:|---:|",
    ]
    for p in report["segment_reconciliation"].get("periods", []):
        lines.append(
            f"| {p['fiscal_year']} {p['fiscal_period']} | {p['period_end_date']} | {p['segment_revenue_sum_usd']:,} | "
            f"{p['consolidated_net_sales_usd']:,} | {p['revenue_delta_usd']:,} | {p['revenue_reconciliation_method']} | "
            f"{p['segment_operating_income_sum_usd']:,} | {p['consolidated_operating_income_usd']:,} | {p['operating_income_delta_usd']:,} |"
        )
    lines += [
        "",
        "Note: Q4 consolidated figures are derived as FY annual XBRL fact minus the 9-month YTD XBRL fact because companyfacts does not carry a standalone 90-day Q4 fact; quarterly segment rows come from the Q4 earnings release (Ex. 99.1).",
        "",
        "## Corporate events by category",
        "",
        "| Category | Rows |",
        "|---|---:|",
    ]
    for cat, n in counts["corporate_events_by_category"].items():
        lines.append(f"| {cat} | {n} |")
    lines += [
        "",
        "## Reviewer sign-offs",
        "",
        f"- Segment rows `verified_by`: {report['reviewer_signoffs']['segment_quarterly_verified_by']}",
        f"- Events `confidence`: {report['reviewer_signoffs']['corporate_events_confidence']}",
        f"- {report['reviewer_signoffs']['note']}",
        "",
        "## Legacy/current overlap years",
        "",
        f"- {report['legacy_current_overlap_years']}",
        "",
        "## Sample rows",
        "",
        "### financial_facts",
        "",
        "```json",
        json.dumps(report["samples"]["financial_facts"], indent=2)[:1800],
        "```",
        "",
        "### segment_quarterly",
        "",
        "```json",
        json.dumps(report["samples"]["segment_quarterly"], indent=2)[:1400],
        "```",
        "",
        "### corporate_events",
        "",
        "```json",
        json.dumps(report["samples"]["corporate_events"], indent=2)[:1200],
        "```",
        "",
        "### filings_index",
        "",
        "```json",
        json.dumps(report["samples"]["filings_index"], indent=2)[:1000],
        "```",
        "",
        "## Manifest hash",
        "",
        f"`{report['manifest_hash']}`",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate snapshot, curated tables and KB documents")
    parser.add_argument("--curated-dir", default=str(CURATED_DIR))
    parser.add_argument("--kb-dir", default=str(KB_DIR))
    parser.add_argument("--artifacts-dir", default=str(ARTIFACTS_DIR))
    parser.add_argument("--local-acl", default=None)
    parser.add_argument("--require-real-acl-bucket", action="store_true")
    parser.add_argument("--plan", default=str(PLAN_PATH))
    args = parser.parse_args(argv)

    cfg = load_config("sources")
    manifest = load_manifest(str(cfg["snapshot_id"]))
    if not manifest:
        raise SystemExit("missing snapshot manifest")
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    roles = load_acl_roles(Path(args.local_acl) if args.local_acl else None)
    report = validate_all(
        cfg=cfg, manifest=manifest, plan=plan, curated_dir=Path(args.curated_dir), kb_dir=Path(args.kb_dir),
        roles=roles, require_real_acl_bucket=args.require_real_acl_bucket,
    )
    md = render_markdown(report)
    out_dir = Path(args.artifacts_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    write_text(out_dir / "data_quality_report.md", md)
    write_json(out_dir / "data_quality_report.json", report)
    write_text(out_dir / "manifest_hash.txt", f"{report['manifest_hash']}\n")
    qa_dir = QA_DIR
    qa_dir.mkdir(parents=True, exist_ok=True)
    write_text(qa_dir / "data_quality_report.md", md)
    write_json(qa_dir / "data_quality_report.json", report)

    print(f"Data quality: {report['status']} ({sum(1 for c in report['checks'] if c['passed'])}/{len(report['checks'])} checks)")
    for c in report["failed_checks"]:
        print(f"  FAIL {c['id']}: {c['details']}")
    for w in report["warnings"]:
        print(f"  WARN {w}")
    print(f"Manifest hash: {report['manifest_hash']}")
    print(f"Wrote {out_dir / 'data_quality_report.md'}")
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
