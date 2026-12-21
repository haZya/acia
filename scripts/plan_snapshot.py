#!/usr/bin/env python3
"""Build and print the deterministic Phase 1 snapshot plan (no downloads).

Reads cached SEC metadata from data/raw/sec/ (submissions.json, companyfacts.json,
and index/<accession>.json for earnings 8-K exhibits). If metadata is missing, run
`python scripts/fetch_sec.py --metadata-only` first.

Outputs data/plan/snapshot_plan.json and prints the exact selection for review.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from common import (
    PROJECT_ROOT,
    canonical_json,
    load_config,
    sha256_bytes,
    utc_now,
    write_json,
)

RAW_SEC_DIR = PROJECT_ROOT / "data" / "raw" / "sec"
PLAN_PATH = PROJECT_ROOT / "data" / "plan" / "snapshot_plan.json"


def load_submissions(path: Path | None = None) -> dict[str, Any]:
    p = Path(path) if path else RAW_SEC_DIR / "submissions.json"
    if not p.exists():
        raise FileNotFoundError(
            f"missing {p}; run `python scripts/fetch_sec.py --metadata-only` first"
        )
    return json.loads(p.read_text(encoding="utf-8"))


def recent_rows(submissions: dict[str, Any]) -> list[dict[str, Any]]:
    recent = submissions["filings"]["recent"]
    cols = list(recent.keys())
    return [dict(zip(cols, values)) for values in zip(*recent.values())]


def _as_of_filter(rows: list[dict[str, Any]], as_of: str) -> list[dict[str, Any]]:
    return [r for r in rows if r.get("filingDate") and r["filingDate"] <= as_of]


def _quarter_from_report_date(report_date: str) -> str:
    month = int(report_date[5:7])
    return {3: "Q1", 6: "Q2", 9: "Q3", 12: "Q4"}.get(month, f"M{month}")


def _fiscal_year_from_report_date(report_date: str) -> int:
    return int(report_date[:4])


def select_earnings_8k(rows: list[dict[str, Any]], as_of: str, latest_count: int) -> list[dict[str, Any]]:
    candidates = [
        r
        for r in _as_of_filter(rows, as_of)
        if r["form"] == "8-K" and "2.02" in (r.get("items") or "")
    ]
    candidates.sort(key=lambda r: (r["filingDate"], r["accessionNumber"]), reverse=True)
    return candidates[:latest_count]


def resolve_exhibit_99_1(accession: str, primary_document: str, index_dir: Path | None = None) -> str:
    """Resolve Ex. 99.1 filename from cached filing index.json (no network)."""
    idx_dir = Path(index_dir) if index_dir else RAW_SEC_DIR / "index"
    path = idx_dir / f"{accession}.json"
    if not path.exists():
        raise FileNotFoundError(
            f"missing filing index {path}; run `python scripts/fetch_sec.py --metadata-only` first"
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    names = [item["name"] for item in data.get("directory", {}).get("item", []) if item.get("name")]
    html_names = [
        n
        for n in names
        if n.lower().endswith((".htm", ".html"))
        and n != primary_document
        and not n.lower().startswith(("r", "0001018724-"))
        and "-index" not in n.lower()
    ]
    pattern = re.compile(r"ex[-_]?99[-_]?1", re.IGNORECASE)
    matches = [n for n in html_names if pattern.search(n)]
    if not matches:
        raise ValueError(f"could not locate Ex. 99.1 in filing index for {accession}; candidates={html_names[:8]}")
    # Prefer the shortest matching filename for determinism.
    matches.sort(key=lambda n: (len(n), n))
    return matches[0]


def build_plan(
    cfg: dict[str, Any],
    submissions: dict[str, Any],
    *,
    index_dir: Path | None = None,
) -> dict[str, Any]:
    as_of = str(cfg["as_of_date"])
    snapshot_id = str(cfg["snapshot_id"])
    cik = str(cfg["company"]["cik"])
    rows = recent_rows(submissions)
    filings = _as_of_filter(rows, as_of)

    forms_cfg = cfg["sec"]["forms"]
    annual_years = [int(y) for y in forms_cfg["annual_reports"]["fiscal_years"]]
    annual_count = int(forms_cfg["annual_reports"]["count"])

    # --- 10-K annual reports (by fiscal year of period end) ---
    tenks: list[dict[str, Any]] = []
    for year in annual_years:
        candidates = [
            r
            for r in filings
            if r["form"] == "10-K" and (r.get("reportDate") or "")[:4] == str(year)
        ]
        if not candidates:
            raise ValueError(f"no 10-K found for fiscal year {year} as of {as_of}")
        candidates.sort(key=lambda r: (r["filingDate"], r["accessionNumber"]), reverse=True)
        tenks.append(candidates[0])
    if len(tenks) != annual_count:
        raise ValueError(f"expected {annual_count} 10-K filings, selected {len(tenks)}")
    tenks.sort(key=lambda r: r["reportDate"])

    # --- latest 10-Q filings ---
    tenqs = [r for r in filings if r["form"] == "10-Q"]
    tenqs.sort(key=lambda r: (r["filingDate"], r["accessionNumber"]), reverse=True)
    tenqs = tenqs[: int(forms_cfg["quarterly_reports"]["latest_count"])]
    tenqs.sort(key=lambda r: r["reportDate"])

    # --- latest 8-K earnings releases (Item 2.02) + Ex. 99.1 ---
    earnings = select_earnings_8k(rows, as_of, int(forms_cfg["earnings_8k_ex99_1"]["latest_count"]))
    earnings.sort(key=lambda r: r["filingDate"])

    # --- latest DEF 14A ---
    proxies = [r for r in filings if r["form"] == "DEF 14A"]
    proxies.sort(key=lambda r: (r["filingDate"], r["accessionNumber"]), reverse=True)
    proxies = proxies[: int(forms_cfg["proxy_def14a"]["latest_count"])]

    # --- curated extra 8-K primary documents ---
    extra_8k_cfg = cfg["sec"].get("extra_curated_8k", []) or []
    by_accession = {r["accessionNumber"]: r for r in rows}
    extra_8ks: list[tuple[dict[str, Any], str]] = []
    for item in extra_8k_cfg:
        acc = str(item["accession"])
        if acc not in by_accession:
            raise ValueError(f"curated extra 8-K {acc} not found in submissions recent filings")
        r = by_accession[acc]
        if r["form"] != "8-K":
            raise ValueError(f"curated extra filing {acc} is form {r['form']}, expected 8-K")
        if r["filingDate"] > as_of:
            raise ValueError(f"curated extra filing {acc} filed after as_of")
        extra_8ks.append((r, str(item.get("reason", ""))))

    archive_base = cfg["sec"]["archives_base"].rstrip("/")

    def sec_url(accession: str, filename: str) -> str:
        return f"{archive_base}/{accession.replace('-', '')}/{filename}"

    sec_documents: list[dict[str, Any]] = []

    for r in tenks:
        fy = _fiscal_year_from_report_date(r["reportDate"])
        acc = r["accessionNumber"]
        doc = r["primaryDocument"]
        kb_id = f"public/sec/10k/AMZN_10-K_FY{fy}_{r['filingDate']}.md"
        sec_documents.append(
            {
                "artifact_id": f"sec:10-K:{acc}",
                "source_system": "SEC",
                "form": "10-K",
                "title": f"Amazon.com, Inc. Form 10-K for fiscal year {fy}",
                "accession_number": acc,
                "filing_date": r["filingDate"],
                "report_date": r.get("reportDate") or None,
                "filename": doc,
                "url": sec_url(acc, doc),
                "kb_doc_id": kb_id,
                "scope_tags": ["form:10-K", f"fy:{fy}"],
                "notes": "Primary 10-K document (HTML).",
            }
        )

    for r in tenqs:
        fy = _fiscal_year_from_report_date(r["reportDate"])
        q = _quarter_from_report_date(r["reportDate"])
        acc = r["accessionNumber"]
        doc = r["primaryDocument"]
        kb_id = f"public/sec/10q/AMZN_10-Q_{q}_{fy}_{r['filingDate']}.md"
        sec_documents.append(
            {
                "artifact_id": f"sec:10-Q:{acc}",
                "source_system": "SEC",
                "form": "10-Q",
                "title": f"Amazon.com, Inc. Form 10-Q for {q} {fy}",
                "accession_number": acc,
                "filing_date": r["filingDate"],
                "report_date": r.get("reportDate") or None,
                "filename": doc,
                "url": sec_url(acc, doc),
                "kb_doc_id": kb_id,
                "scope_tags": ["form:10-Q", f"fy:{fy}", f"fp:{q}"],
                "notes": "Primary 10-Q document (HTML).",
            }
        )

    for r in earnings:
        acc = r["accessionNumber"]
        exhibit = resolve_exhibit_99_1(acc, r["primaryDocument"], index_dir=index_dir)
        # 8-K submissions reportDate is the event/filing date; the fiscal period end is
        # encoded in the earnings exhibit filename (e.g. amzn-20260930xex991.htm).
        m = re.search(r"(\d{4})(\d{2})(\d{2})", exhibit)
        period_end = f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else (r.get("reportDate") or r["filingDate"])
        fy = _fiscal_year_from_report_date(period_end)
        q = _quarter_from_report_date(period_end)
        kb_id = f"public/sec/8k/AMZN_8-K_{r['filingDate']}_EARNINGS_EX991.md"
        sec_documents.append(
            {
                "artifact_id": f"sec:8-K-ex991:{acc}",
                "source_system": "SEC",
                "form": "8-K",
                "exhibit": "EX-99.1",
                "title": f"Amazon.com, Inc. earnings release ({q} {fy})",
                "accession_number": acc,
                "filing_date": r["filingDate"],
                "report_date": period_end,
                "filename": exhibit,
                "primary_document": r["primaryDocument"],
                "url": sec_url(acc, exhibit),
                "kb_doc_id": kb_id,
                "scope_tags": ["form:8-K", "exhibit:99.1", "doc:earnings-release", f"fy:{fy}", f"fp:{q}"],
                "notes": "Quarterly earnings release exhibit (Ex. 99.1).",
            }
        )

    for r in proxies:
        acc = r["accessionNumber"]
        doc = r["primaryDocument"]
        kb_id = f"public/sec/proxy/AMZN_DEF14A_{r['filingDate']}.md"
        sec_documents.append(
            {
                "artifact_id": f"sec:DEF14A:{acc}",
                "source_system": "SEC",
                "form": "DEF 14A",
                "title": "Amazon.com, Inc. definitive proxy statement (DEF 14A)",
                "accession_number": acc,
                "filing_date": r["filingDate"],
                "report_date": r.get("reportDate") or None,
                "filename": doc,
                "url": sec_url(acc, doc),
                "kb_doc_id": kb_id,
                "scope_tags": ["form:DEF 14A"],
                "notes": "Definitive proxy statement.",
            }
        )

    for r, reason in extra_8ks:
        acc = r["accessionNumber"]
        doc = r["primaryDocument"]
        kb_id = f"public/sec/8k/AMZN_8-K_{r['filingDate']}_{acc}.md"
        items = r.get("items") or ""
        sec_documents.append(
            {
                "artifact_id": f"sec:8-K:{acc}",
                "source_system": "SEC",
                "form": "8-K",
                "title": f"Amazon.com, Inc. Form 8-K filed {r['filingDate']} (Items {items})",
                "accession_number": acc,
                "filing_date": r["filingDate"],
                "report_date": None,
                "filename": doc,
                "url": sec_url(acc, doc),
                "kb_doc_id": kb_id,
                "scope_tags": ["form:8-K", "curated:true"] + [f"item:{i.strip()}" for i in items.split(",") if i.strip()],
                "notes": f"Curated non-earnings 8-K: {reason}",
            }
        )

    # --- filings_index selection (table rows; not all docs are downloaded) ---
    index_forms = set(cfg["sec"].get("filings_index_forms", []))
    index_since = str(cfg["sec"].get("filings_index_since", "2023-01-01"))
    filings_index_rows = [
        {
            "accession_number": r["accessionNumber"],
            "form": r["form"],
            "filing_date": r["filingDate"],
            "report_date": r.get("reportDate") or None,
            "primary_document": r.get("primaryDocument") or "",
            "primary_doc_url": sec_url(r["accessionNumber"], r["primaryDocument"]),
            "items": r.get("items") or None,
            "is_xbrl": bool(r.get("isXBRL")),
            "is_inline_xbrl": bool(r.get("isInlineXBRL")),
        }
        for r in filings
        if r["form"] in index_forms and r["filingDate"] >= index_since
    ]
    filings_index_rows.sort(key=lambda x: (x["filing_date"], x["accession_number"]), reverse=True)

    # --- press / news / synthetic ---
    press_urls = list(cfg["press"].get("curated_urls") or [])
    if len(press_urls) > int(cfg["press"].get("max_items", 70)):
        raise ValueError("press curated_urls exceeds max_items")
    if len(set(press_urls)) != len(press_urls):
        raise ValueError("duplicate URLs in press.curated_urls")
    press_documents = []
    for url in press_urls:
        slug = url.rstrip("/").rsplit("/", 1)[-1]
        year_match = re.search(r"/(20\d\d)/", url)
        year = year_match.group(1) if year_match else "unknown"
        press_documents.append(
            {
                "artifact_id": f"press:{slug}",
                "source_system": "PRESS",
                "url": url,
                "year": year,
                "planned_local_path": f"data/raw/press/html/{slug}.html",
                "scope_tags": ["doc:press-release", f"year:{year}"],
            }
        )

    news_urls = list(cfg["about_amazon_news"].get("allowlist") or [])
    if len(news_urls) > int(cfg["about_amazon_news"].get("max_items", 20)):
        raise ValueError("about_amazon_news allowlist exceeds max_items")
    if len(set(news_urls)) != len(news_urls):
        raise ValueError("duplicate URLs in about_amazon_news.allowlist")
    news_documents = []
    for url in news_urls:
        slug = url.rstrip("/").rsplit("/", 1)[-1]
        news_documents.append(
            {
                "artifact_id": f"news:{slug}",
                "source_system": "NEWS",
                "url": url,
                "planned_local_path": f"data/raw/news/html/{slug}.html",
                "scope_tags": ["doc:news-article"],
            }
        )

    synthetic_documents = []
    for item in cfg.get("synthetic_restricted_docs", []) or []:
        synthetic_documents.append(
            {
                "artifact_id": f"synthetic:{item['id']}",
                "source_system": "SYNTHETIC",
                "id": item["id"],
                "title": item.get("title", item["id"]),
                "file": item["file"],
                "url": None,
                "local_path": f"data/synthetic/restricted/{item['file']}",
                "kb_doc_id": f"restricted/{item['file']}",
                "allowed_roles": item.get("allowed_roles", []),
                "acl_source": item.get("acl_source", "global"),
                "scope_tags": ["sensitivity:synthetic-restricted", "doc:synthetic-internal-note"],
            }
        )

    total_kb_docs = len(sec_documents) + len(press_documents) + len(news_documents) + len(synthetic_documents)
    max_docs = int(cfg.get("corpus_limits", {}).get("max_kb_documents", 120))
    if total_kb_docs > max_docs:
        raise ValueError(f"planned KB docs {total_kb_docs} exceed max_kb_documents {max_docs}")

    plan = {
        "plan_version": 1,
        "generated_at": utc_now(),
        "status": "pending_review",
        "snapshot_id": snapshot_id,
        "as_of_date": as_of,
        "region": cfg.get("region"),
        "name_prefix": cfg.get("name_prefix"),
        "sec_cik": cik,
        "company_name": cfg["company"]["name"],
        "user_agent_contact": "<redacted: supplied via ACIA_SEC_CONTACT_EMAIL>",
        "counts": {
            "sec_documents": len(sec_documents),
            "sec_10k": len(tenks),
            "sec_10q": len(tenqs),
            "sec_8k_earnings_ex991": len(earnings),
            "sec_def14a": len(proxies),
            "sec_extra_8k": len(extra_8ks),
            "filings_index_rows": len(filings_index_rows),
            "press_documents": len(press_documents),
            "news_documents": len(news_documents),
            "synthetic_restricted_documents": len(synthetic_documents),
            "total_kb_documents": total_kb_docs,
        },
        "filings_index_selection": {
            "forms": sorted(index_forms),
            "since": index_since,
            "as_of": as_of,
            "rows": filings_index_rows,
        },
        "sec_documents": sec_documents,
        "press_documents": press_documents,
        "news_documents": news_documents,
        "synthetic_documents": synthetic_documents,
        "notes": [
            "No downloads were performed by plan_snapshot.py.",
            "Review this plan before running fetch_sec.py and fetch_press.py.",
            "Raw bucket stores originals + manifest; KB docs are generated from this snapshot only.",
        ],
    }
    hashable = {k: v for k, v in plan.items() if k not in ("generated_at", "status", "plan_content_sha256")}
    plan["plan_content_sha256"] = sha256_bytes(canonical_json(hashable).encode("utf-8"))
    return plan


def format_plan_summary(plan: dict[str, Any]) -> str:
    counts = plan["counts"]
    lines = [
        f"Snapshot plan {plan['snapshot_id']} (as of {plan['as_of_date']})",
        f"  SEC documents: {counts['sec_documents']} "
        f"(10-K {counts['sec_10k']}, 10-Q {counts['sec_10q']}, 8-K earnings Ex.99.1 {counts['sec_8k_earnings_ex991']}, "
        f"DEF 14A {counts['sec_def14a']}, curated 8-K {counts['sec_extra_8k']})",
        f"  filings_index rows: {counts['filings_index_rows']}",
        f"  Press Center items: {counts['press_documents']}",
        f"  About Amazon News posts: {counts['news_documents']}",
        f"  Synthetic restricted notes: {counts['synthetic_restricted_documents']}",
        f"  Total planned KB docs: {counts['total_kb_documents']}",
        "",
        "SEC documents:",
    ]
    for d in plan["sec_documents"]:
        lines.append(
            f"  [{d['form']:<7}] {d['filing_date']} {d['accession_number']} "
            f"{d.get('exhibit', '')} {d['filename']}"
        )
    lines.append("")
    lines.append("Press Center items:")
    for d in plan["press_documents"]:
        lines.append(f"  {d['url']}")
    lines.append("")
    lines.append("About Amazon News posts:")
    for d in plan["news_documents"]:
        lines.append(f"  {d['url']}")
    lines.append("")
    lines.append("Synthetic restricted notes:")
    for d in plan["synthetic_documents"]:
        lines.append(f"  {d['kb_doc_id']} (roles={d['allowed_roles']}, acl={d['acl_source']})")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and print the deterministic snapshot plan")
    parser.add_argument("--output", default=str(PLAN_PATH))
    parser.add_argument("--submissions", default=str(RAW_SEC_DIR / "submissions.json"))
    parser.add_argument("--index-dir", default=str(RAW_SEC_DIR / "index"))
    parser.add_argument("--quiet", action="store_true", help="only print the summary, not every URL")
    args = parser.parse_args(argv)

    cfg = load_config("sources")
    submissions = load_submissions(Path(args.submissions))
    plan = build_plan(cfg, submissions, index_dir=Path(args.index_dir))
    out = write_json(Path(args.output), plan)
    print(format_plan_summary(plan))
    print(f"\nWrote {out}")
    print("Review the plan, then run fetch_sec.py and fetch_press.py.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
