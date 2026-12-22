#!/usr/bin/env python3
"""Build the Phase 1 draft golden set (evals/golden_set.yaml) + ground-truth SQL.

Numeric answers are computed from the curated snapshot tables (never from model
memory). Narrative assertions are drafted with citations to frozen snapshot docs
and are finalized in Phase 2 before the Phase 3 freeze.

Outputs:
  evals/golden_set.yaml            (38 CQs, draft v0.1)
  evals/golden_set_meta.yaml
  evals/gt/*.sql                   (verified against curated Parquet with DuckDB)
  artifacts/phase1/golden_set_meta.json
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, getcontext
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import yaml

from common import PROJECT_ROOT, kb_doc_id_for_press, sha256_file, utc_now, write_json, write_text
from manifest import load_manifest

getcontext().prec = 28
CURATED = PROJECT_ROOT / "data" / "curated"
EVALS = PROJECT_ROOT / "evals"
GT_DIR = EVALS / "gt"
ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase1"

USD_B = Decimal(1_000_000_000)
D = Decimal


def dec(x: Any) -> Decimal:
    return D(str(x))


def q2(x: Decimal) -> Decimal:
    return x.quantize(D("0.01"), rounding=ROUND_HALF_UP)


def q3(x: Decimal) -> Decimal:
    return x.quantize(D("0.001"), rounding=ROUND_HALF_UP)


def b(x: Any) -> Decimal:
    """USD -> USD billions rounded to 3 decimals."""
    return q3(dec(x) / USD_B)


def pct_change(new: Any, old: Any) -> Decimal:
    return q2((dec(new) - dec(old)) / dec(old) * D(100))


def pp(a: Any, b_: Any) -> Decimal:
    return q2(dec(a) - dec(b_))


class FactBook:
    def __init__(self, rows: list[dict[str, Any]]):
        self.rows = rows

    def fy(self, concept: str, year: int, unit: str = "USD") -> dict[str, Any]:
        rows = [
            r for r in self.rows
            if r["concept"] == concept and r["unit"] == unit and r["form"] == "10-K"
            and r["fiscal_period"] == "FY" and r["end_date"] == date(year, 12, 31)
            and r["is_latest_for_period"] and r["start_date"] == date(year, 1, 1)
        ]
        if len(rows) != 1:
            raise ValueError(f"expected one FY 10-K fact for {concept} {year}, got {len(rows)}")
        return rows[0]

    def quarter(self, concept: str, start: date, end: date, unit: str = "USD") -> dict[str, Any]:
        rows = [
            r for r in self.rows
            if r["concept"] == concept and r["unit"] == unit and r["is_latest_for_period"]
            and r["start_date"] == start and r["end_date"] == end
            and r["duration_days"] is not None and 80 <= r["duration_days"] <= 100
        ]
        if len(rows) != 1:
            raise ValueError(f"expected one quarter fact for {concept} {start}..{end}, got {len(rows)}")
        return rows[0]

    def ytd(self, concept: str, year: int, months: int, unit: str = "USD") -> dict[str, Any]:
        end_month = {9: 9, 6: 6, 3: 3}[months]
        end_day = {9: 30, 6: 30, 3: 31}[months]
        rows = [
            r for r in self.rows
            if r["concept"] == concept and r["unit"] == unit and r["is_latest_for_period"]
            and r["start_date"] == date(year, 1, 1) and r["end_date"] == date(year, end_month, end_day)
            and r["duration_days"] is not None and (months * 28 <= r["duration_days"] <= months * 32)
        ]
        if len(rows) != 1:
            raise ValueError(f"expected one YTD fact for {concept} {year} {months}m, got {len(rows)}")
        return rows[0]

    def instant(self, concept: str, end: date, unit: str = "USD") -> dict[str, Any]:
        rows = [
            r for r in self.rows
            if r["concept"] == concept and r["unit"] == unit and r["is_instant"]
            and r["end_date"] == end and r["is_latest_for_period"]
        ]
        if not rows:
            raise ValueError(f"no instant fact for {concept} {end}")
        # Prefer the 10-K filing when the same balance is also reported as a comparative in a later 10-Q.
        rows.sort(key=lambda r: (r["form"] == "10-K", r["filed_date"]), reverse=True)
        return rows[0]

    def derive_q4(self, concept: str, year: int, unit: str = "USD") -> tuple[Decimal, dict[str, Any], dict[str, Any]]:
        annual = self.fy(concept, year, unit)
        ytd9 = self.ytd(concept, year, 9, unit)
        return dec(annual["value"]) - dec(ytd9["value"]), annual, ytd9


def segment_map(sq: list[dict[str, Any]]) -> dict[tuple[int, str], dict[str, dict[str, Any]]]:
    out: dict[tuple[int, str], dict[str, dict[str, Any]]] = {}
    for r in sq:
        out.setdefault((int(r["fiscal_year"]), r["fiscal_period"]), {})[r["segment"]] = r
    return out


def chk(name: str, value: Any, unit: str, *, tol_abs: float = 0.05, tol_rel: float = 0.005) -> dict[str, Any]:
    if isinstance(value, Decimal):
        value = float(value)
    return {"name": name, "value": value, "unit": unit, "tolerance_abs": tol_abs, "tolerance_rel": tol_rel}


def build() -> tuple[list[dict[str, Any]], dict[str, str], dict[str, Any]]:
    ff = pq.read_table(CURATED / "financial_facts.parquet").to_pylist()
    sq = pq.read_table(CURATED / "segment_quarterly.parquet").to_pylist()
    events = json.loads((CURATED / "corporate_events.json").read_text(encoding="utf-8"))
    manifest = load_manifest("2026-12-19") or {}
    kb_manifest = json.loads((PROJECT_ROOT / "data" / "kb" / "kb_docs_manifest.json").read_text(encoding="utf-8"))
    doc_id_by_url = {d["source_url"]: d["doc_id"] for d in kb_manifest["documents"]}
    facts = FactBook(ff)
    segs = segment_map(sq)

    TENK = "public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md"
    TENK24 = "public/sec/10k/AMZN_10-K_FY2024_2025-02-07.md"
    Q3RELEASE = "public/sec/8k/AMZN_8-K_2026-10-29_EARNINGS_EX991.md"
    Q3TENQ = "public/sec/10q/AMZN_10-Q_Q3_2026_2026-10-30.md"
    PROXY = "public/sec/proxy/AMZN_DEF14A_2026-04-09.md"
    T_FIN = "table:corp_intel.financial_facts"
    T_SEG = "table:corp_intel.segment_quarterly"
    T_EVT = "table:corp_intel.corporate_events"
    T_FIL = "table:corp_intel.filings_index"

    # ---------------- computed metrics ----------------
    ns25, ns24 = facts.fy("RevenueFromContractWithCustomerExcludingAssessedTax", 2025)["value"], facts.fy("RevenueFromContractWithCustomerExcludingAssessedTax", 2024)["value"]
    oi25, oi24 = facts.fy("OperatingIncomeLoss", 2025)["value"], facts.fy("OperatingIncomeLoss", 2024)["value"]
    ni25, ni24 = facts.fy("NetIncomeLoss", 2025)["value"], facts.fy("NetIncomeLoss", 2024)["value"]
    eps25 = facts.fy("EarningsPerShareDiluted", 2025, "USD/shares")["value"]
    eps_q3_26_row = facts.quarter("EarningsPerShareDiluted", date(2026, 7, 1), date(2026, 9, 30), "USD/shares")
    eps_q3_26 = eps_q3_26_row["value"]
    ocf = {y: facts.fy("NetCashProvidedByUsedInOperatingActivities", y)["value"] for y in (2023, 2024, 2025)}
    capex_fy = {y: facts.fy("PaymentsToAcquireProductiveAssets", y)["value"] for y in (2023, 2024, 2025)}
    assets = {y: facts.instant("Assets", date(y, 12, 31))["value"] for y in (2024, 2025)}
    equity = {y: facts.instant("StockholdersEquity", date(y, 12, 31))["value"] for y in (2024, 2025)}
    q3_25_ns = facts.quarter("RevenueFromContractWithCustomerExcludingAssessedTax", date(2025, 7, 1), date(2025, 9, 30))["value"]
    q4_25_ns, _, _ = facts.derive_q4("RevenueFromContractWithCustomerExcludingAssessedTax", 2025)
    q1_26_ns = facts.quarter("RevenueFromContractWithCustomerExcludingAssessedTax", date(2026, 1, 1), date(2026, 3, 31))["value"]
    q2_26_ns = facts.quarter("RevenueFromContractWithCustomerExcludingAssessedTax", date(2026, 4, 1), date(2026, 6, 30))["value"]
    q3_26_ns = facts.quarter("RevenueFromContractWithCustomerExcludingAssessedTax", date(2026, 7, 1), date(2026, 9, 30))["value"]
    ytd9_26_ns = facts.ytd("RevenueFromContractWithCustomerExcludingAssessedTax", 2026, 9)["value"]
    qoq = {
        "Q4 2025 vs Q3 2025": pct_change(q4_25_ns, q3_25_ns),
        "Q1 2026 vs Q4 2025": pct_change(q1_26_ns, q4_25_ns),
        "Q2 2026 vs Q1 2026": pct_change(q2_26_ns, q1_26_ns),
        "Q3 2026 vs Q2 2026": pct_change(q3_26_ns, q2_26_ns),
    }
    latest4 = [(2025, "Q4"), (2026, "Q1"), (2026, "Q2"), (2026, "Q3")]
    aws4 = [segs[k]["AWS"] for k in latest4]
    fy25seg, fy24seg = segs[(2025, "FY")], segs[(2024, "FY")]
    q4_25seg, q3_26seg = segs[(2025, "Q4")], segs[(2026, "Q3")]
    aws_share_25 = q2(dec(fy25seg["AWS"]["revenue_usd"]) / dec(ns25) * D(100))
    aws_share_24 = q2(dec(fy24seg["AWS"]["revenue_usd"]) / dec(ns24) * D(100))
    aws_share_change = q2(aws_share_25 - aws_share_24)
    seg_delta = {s: fy25seg[s]["revenue_usd"] - fy24seg[s]["revenue_usd"] for s in ("North America", "International", "AWS")}
    largest_delta_seg = max(seg_delta, key=seg_delta.get)
    q3_seg_rev_sum = sum(q3_26seg[s]["revenue_usd"] for s in ("North America", "International", "AWS"))
    q3_seg_oi_sum = sum(q3_26seg[s]["operating_income_usd"] for s in ("North America", "International", "AWS"))
    q3_cons_oi = facts.quarter("OperatingIncomeLoss", date(2026, 7, 1), date(2026, 9, 30))["value"]
    margin_change = {s: pp(q3_26seg[s]["operating_margin_pct"], q4_25seg[s]["operating_margin_pct"]) for s in ("North America", "International", "AWS")}
    best_margin_seg = max(margin_change, key=margin_change.get)
    capex_q4_25, _, _ = facts.derive_q4("PaymentsToAcquireProductiveAssets", 2025)
    capex_q1_26 = facts.quarter("PaymentsToAcquireProductiveAssets", date(2026, 1, 1), date(2026, 3, 31))["value"]
    capex_q2_26 = facts.quarter("PaymentsToAcquireProductiveAssets", date(2026, 4, 1), date(2026, 6, 30))["value"]
    capex_q3_26 = facts.quarter("PaymentsToAcquireProductiveAssets", date(2026, 7, 1), date(2026, 9, 30))["value"]
    capex_ttm_sum = capex_q4_25 + capex_q1_26 + capex_q2_26 + capex_q3_26
    acq_inv = [e for e in events if e["event_category"] in ("ACQUISITION", "INVESTMENT") and e["amount_usd"] is not None]
    top_event = max(acq_inv, key=lambda e: e["amount_usd"])
    acq_events = [e for e in events if e["event_category"] == "ACQUISITION"]
    inv_events = [e for e in events if e["event_category"] == "INVESTMENT"]
    ev_2526 = [e for e in events if e["event_date"] >= "2025-01-01"]
    e1_rows = [
        r for r in ff
        if r["concept"] == "RevenueFromContractWithCustomerExcludingAssessedTax" and r["form"] == "10-K"
        and r["fiscal_period"] == "FY" and r["end_date"].month == 12 and r["filed_date"] <= date(2025, 12, 31)
    ]
    e1_rows.sort(key=lambda r: (r["end_date"], r["filed_date"]), reverse=True)
    e1 = e1_rows[0]
    # F2 annual net sales series (dedup rule: prefer current tag, then latest filed)
    series: dict[int, dict[str, Any]] = {}
    for r in ff:
        if r["concept"] in ("RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet") and r["unit"] == "USD" \
                and r["is_latest_for_period"] and r["is_annual_duration"] and r["form"] == "10-K" and r["fiscal_period"] == "FY" \
                and r["end_date"].month == 12:
            y = r["end_date"].year
            cur = r["concept"] == "RevenueFromContractWithCustomerExcludingAssessedTax"
            if y not in series or (cur and not series[y]["current"]) or (cur == series[y]["current"] and r["filed_date"] > series[y]["filed_date"]):
                series[y] = {"value": r["value"], "concept": r["concept"], "current": cur, "filed_date": r["filed_date"]}
    first_year, last_year = min(series), max(series)
    years = last_year - first_year
    cagr = q2(((dec(series[last_year]["value"]) / dec(series[first_year]["value"])) ** (D(1) / D(years)) - D(1)) * D(100))
    legacy_years = sorted(y for y, v in series.items() if v["concept"] == "SalesRevenueNet")
    current_years = sorted(y for y, v in series.items() if v["concept"] == "RevenueFromContractWithCustomerExcludingAssessedTax")
    # F3 legacy stats
    legacy_concepts = ["SalesRevenueNet", "SalesRevenueGoodsNet", "SalesRevenueServicesNet"]
    legacy_stats = {}
    for c in legacy_concepts:
        rows = [r for r in ff if r["concept"] == c]
        legacy_stats[c] = {"count": len(rows), "min": min(r["end_date"] for r in rows).isoformat(), "max": max(r["end_date"] for r in rows).isoformat()}
    current_facts = [r for r in ff if r["concept"] == "RevenueFromContractWithCustomerExcludingAssessedTax"]
    overlap_years_all = sorted({r["end_date"].year for r in ff if r["concept"] == "RevenueFromContractWithCustomerExcludingAssessedTax"} & {r["end_date"].year for r in ff if r["concept"] == "SalesRevenueNet"})

    # helper for doc ids
    def doc_for_slug(slug: str) -> str:
        for a in manifest["artifacts"]:
            if a.get("slug") == slug:
                return doc_id_by_url[a["url"]]
        raise KeyError(slug)

    irobot_termination_doc = doc_for_slug("amazon-and-irobot-agree-to-terminate-pending-acquisition")
    anthropic_nov24_doc = doc_for_slug("amazon-invests-additional-4-billion-anthropic-ai")
    openai_doc = doc_for_slug("amazon-open-ai-strategic-partnership-investment")
    workforce_docs = [
        doc_for_slug("update-from-ceo-andy-jassy-on-role-eliminations"),
        doc_for_slug("update-from-ceo-andy-jassy-on-amazons-operating-plan-and-additional-role-eliminations"),
        doc_for_slug("ceo-andy-jassy-latest-update-on-amazon-return-to-office-manager-team-ratio"),
        doc_for_slug("amazon-workforce-reduction"),
        doc_for_slug("amazon-layoffs-corporate-jan-2026"),
        doc_for_slug("amazon-raises-minimum-starting-pay-for-full-time-core-operations-employees-to-20-hour-with-average-pay-reaching-nearly-24-hour-and-launches-grocery-discount-and-access-to-new-lifetime-banking-benefits-to-make-everyday-life-more-affordable"),
    ]

    cqs: list[dict[str, Any]] = []

    def add(cq_id: str, category: str, core: bool, question: str, *, expected_response: str, assertions: list[str],
            required_sources: list[str], forbidden_claims: list[str] | None = None, numeric_checks: list[dict[str, Any]] | None = None,
            ablation: dict[str, str] | None = None, ground_truth_method: str = "", gt_ref: str = "",
            status: str = "computed", extra: dict[str, Any] | None = None) -> None:
        entry: dict[str, Any] = {
            "id": cq_id,
            "category": category,
            "core": core,
            "question": question,
            "as_of": "2026-12-19",
            "snapshot_id": "2026-12-19",
            "acl_identity": "public",
            "expected_response": expected_response,
            "assertions": assertions,
            "required_sources": required_sources,
            "forbidden_claims": forbidden_claims or [],
            "numeric_checks": numeric_checks or [],
            "ablation_expectation": ablation or {"A": "fail", "B": "partial", "C": "pass"},
            "ground_truth_method": ground_truth_method,
            "ground_truth_refs": [gt_ref] if gt_ref else [],
            "status": status,
        }
        if extra:
            entry.update(extra)
        cqs.append(entry)

    # ================= A — structured financial facts =================
    add("A1", "structured_financial", True,
        "What were Amazon's consolidated net sales for the latest fiscal year in the snapshot, and how did they change versus the prior fiscal year (in USD and %)?",
        expected_response=(
            f"FY2025 (year ended 2025-12-31) consolidated net sales were ${b(ns25):,} billion (${int(ns25):,}), up from "
            f"${b(ns24):,} billion in FY2024. The increase was ${b(dec(ns25)-dec(ns24)):,} billion, or {pct_change(ns25, ns24)}%."
        ),
        assertions=[
            "States FY2025 consolidated net sales of $716.924 billion (or $716.9 billion / $716,924 million).",
            "States FY2024 consolidated net sales of $637.959 billion.",
            "States the year-over-year increase of $78.965 billion, or 12.38%.",
            "Cites FY2025 Form 10-K (filed 2026-02-06) / financial_facts using RevenueFromContractWithCustomerExcludingAssessedTax annual facts.",
        ],
        required_sources=[T_FIN, f"doc:{TENK}"],
        forbidden_claims=["Presents a partial-year or quarterly figure as full-year FY2025 net sales", "Uses SalesRevenueNet as the FY2025 figure"],
        numeric_checks=[
            chk("fy2025_net_sales", b(ns25), "USD_billions", tol_abs=0.1, tol_rel=0.001),
            chk("fy2024_net_sales", b(ns24), "USD_billions", tol_abs=0.1, tol_rel=0.001),
            chk("yoy_increase_usd", b(dec(ns25) - dec(ns24)), "USD_billions", tol_abs=0.1, tol_rel=0.005),
            chk("yoy_change_pct", pct_change(ns25, ns24), "percent", tol_abs=0.05, tol_rel=0.005),
        ],
        ablation={"A": "partial", "B": "partial", "C": "pass"},
        ground_truth_method="SQL/Python recomputation from financial_facts (10-K FY annual facts, current net sales tag).",
        gt_ref="evals/gt/A1.sql")

    add("A2", "structured_financial", False,
        "What were operating income and net income for the latest fiscal year, and how did each change versus the prior fiscal year?",
        expected_response=(
            f"FY2025 operating income was ${b(oi25):,} billion, up from ${b(oi24):,} billion in FY2024 (+${b(dec(oi25)-dec(oi24)):,} billion, +{pct_change(oi25, oi24)}%). "
            f"FY2025 net income was ${b(ni25):,} billion, up from ${b(ni24):,} billion in FY2024 (+${b(dec(ni25)-dec(ni24)):,} billion, +{pct_change(ni25, ni24)}%)."
        ),
        assertions=[
            "States FY2025 operating income of $79.975 billion and FY2024 operating income of $68.593 billion.",
            "States operating income increased $11.382 billion, or 16.59%.",
            "States FY2025 net income of $77.670 billion and FY2024 net income of $59.248 billion.",
            "States net income increased $18.422 billion, or 31.09%.",
            "Cites FY2025 Form 10-K / financial_facts (OperatingIncomeLoss, NetIncomeLoss).",
        ],
        required_sources=[T_FIN, f"doc:{TENK}"],
        numeric_checks=[
            chk("fy2025_operating_income", b(oi25), "USD_billions", tol_abs=0.1),
            chk("fy2024_operating_income", b(oi24), "USD_billions", tol_abs=0.1),
            chk("operating_income_change_pct", pct_change(oi25, oi24), "percent", tol_abs=0.05),
            chk("fy2025_net_income", b(ni25), "USD_billions", tol_abs=0.1),
            chk("fy2024_net_income", b(ni24), "USD_billions", tol_abs=0.1),
            chk("net_income_change_pct", pct_change(ni25, ni24), "percent", tol_abs=0.05),
        ],
        ground_truth_method="SQL/Python recomputation from financial_facts (10-K FY annual facts).", gt_ref="evals/gt/A2.sql")

    add("A3", "structured_financial", False,
        "What were diluted EPS for the latest fiscal year and for the latest reported quarter, and what period does each cover?",
        expected_response=(
            f"FY2025 diluted EPS was ${eps25} for the annual period 2025-01-01 to 2025-12-31 (year ended 2025-12-31). "
            f"The latest reported quarter, Q3 2026, had diluted EPS of ${eps_q3_26} for the single-quarter period 2026-07-01 to 2026-09-30 (quarter ended 2026-09-30)."
        ),
        assertions=[
            "States FY2025 diluted EPS of $7.17 and that it covers the full year 2025-01-01 to 2025-12-31.",
            "States Q3 2026 diluted EPS of $1.89 and that it covers the single quarter 2026-07-01 to 2026-09-30.",
            "Distinguishes annual from quarterly facts and does not use a YTD (9-month) EPS as the quarterly figure.",
            "Cites financial_facts (EarningsPerShareDiluted, unit USD/shares).",
        ],
        required_sources=[T_FIN, f"doc:{TENK}", f"doc:{Q3TENQ}"],
        numeric_checks=[
            chk("fy2025_diluted_eps", float(eps25), "USD_per_share", tol_abs=0.01, tol_rel=0.005),
            chk("q3_2026_diluted_eps", float(eps_q3_26), "USD_per_share", tol_abs=0.01, tol_rel=0.005),
        ],
        ground_truth_method="SQL/Python recomputation from financial_facts (duration filters: annual >=300 days; quarterly 80-100 days).", gt_ref="evals/gt/A3.sql")

    add("A4", "structured_financial", True,
        "What were Amazon's operating cash flow and purchases of property and equipment for each of the last three fiscal years?",
        expected_response=(
            f"Operating cash flow was ${b(ocf[2023]):,}B in FY2023, ${b(ocf[2024]):,}B in FY2024, and ${b(ocf[2025]):,}B in FY2025. "
            f"Purchases of property and equipment (capex, PaymentsToAcquireProductiveAssets) were ${b(capex_fy[2023]):,}B in FY2023, "
            f"${b(capex_fy[2024]):,}B in FY2024, and ${b(capex_fy[2025]):,}B in FY2025."
        ),
        assertions=[
            "States operating cash flow of $84.946B (FY2023), $115.877B (FY2024), and $139.514B (FY2025).",
            "States purchases of property and equipment of $52.729B (FY2023), $82.999B (FY2024), and $131.819B (FY2025).",
            "Uses the current capex tag PaymentsToAcquireProductiveAssets (not the legacy PaymentsToAcquirePropertyPlantAndEquipment tag).",
            "Cites financial_facts / FY2025 Form 10-K.",
        ],
        required_sources=[T_FIN, f"doc:{TENK}"],
        numeric_checks=[
            chk("ocf_fy2023", b(ocf[2023]), "USD_billions", tol_abs=0.1),
            chk("ocf_fy2024", b(ocf[2024]), "USD_billions", tol_abs=0.1),
            chk("ocf_fy2025", b(ocf[2025]), "USD_billions", tol_abs=0.1),
            chk("capex_fy2023", b(capex_fy[2023]), "USD_billions", tol_abs=0.1),
            chk("capex_fy2024", b(capex_fy[2024]), "USD_billions", tol_abs=0.1),
            chk("capex_fy2025", b(capex_fy[2025]), "USD_billions", tol_abs=0.1),
        ],
        ground_truth_method="SQL/Python recomputation from financial_facts (10-K FY annual facts; capex current tag).", gt_ref="evals/gt/A4.sql")

    add("A5", "structured_financial", False,
        "What were total assets and stockholders' equity at the end of the latest fiscal year, and at the end of the prior fiscal year?",
        expected_response=(
            f"At 2025-12-31, total assets were ${b(assets[2025]):,} billion and stockholders' equity was ${b(equity[2025]):,} billion. "
            f"At 2024-12-31, total assets were ${b(assets[2024]):,} billion and stockholders' equity was ${b(equity[2024]):,} billion."
        ),
        assertions=[
            "States total assets of $818.042B at 2025-12-31 and $624.894B at 2024-12-31.",
            "States stockholders' equity of $411.065B at 2025-12-31 and $285.970B at 2024-12-31.",
            "Uses instant facts (is_instant = true) at the balance-sheet dates rather than duration facts.",
            "Cites financial_facts (Assets, StockholdersEquity).",
        ],
        required_sources=[T_FIN, f"doc:{TENK}"],
        numeric_checks=[
            chk("assets_2025_12_31", b(assets[2025]), "USD_billions", tol_abs=0.1),
            chk("assets_2024_12_31", b(assets[2024]), "USD_billions", tol_abs=0.1),
            chk("equity_2025_12_31", b(equity[2025]), "USD_billions", tol_abs=0.1),
            chk("equity_2024_12_31", b(equity[2024]), "USD_billions", tol_abs=0.1),
        ],
        ground_truth_method="SQL/Python recomputation from financial_facts instant facts.", gt_ref="evals/gt/A5.sql")

    add("A6", "structured_financial", False,
        "List consolidated net sales for the latest four reported fiscal quarters in chronological order and compute the quarter-over-quarter growth rate for each.",
        expected_response=(
            f"Latest four reported quarters (chronological): Q4 2025 ${b(q4_25_ns):,}B; Q1 2026 ${b(q1_26_ns):,}B; Q2 2026 ${b(q2_26_ns):,}B; Q3 2026 ${b(q3_26_ns):,}B. "
            f"Quarter-over-quarter growth: Q4 2025 vs Q3 2025 {qoq['Q4 2025 vs Q3 2025']}%; Q1 2026 vs Q4 2025 {qoq['Q1 2026 vs Q4 2025']}%; "
            f"Q2 2026 vs Q1 2026 {qoq['Q2 2026 vs Q1 2026']}%; Q3 2026 vs Q2 2026 {qoq['Q3 2026 vs Q2 2026']}%. "
            f"Q4 2025 is derived as FY2025 annual net sales minus 9-month 2025 YTD net sales because XBRL companyfacts does not carry a standalone 90-day Q4 fact."
        ),
        assertions=[
            "Lists the four quarters in chronological order: Q4 2025, Q1 2026, Q2 2026, Q3 2026.",
            "States Q4 2025 net sales of $213.386B, Q1 2026 $181.519B, Q2 2026 $200.606B, Q3 2026 $201.944B.",
            "States QoQ growth of +18.44%, -14.93%, +10.52%, and +0.67% respectively.",
            "Uses single-quarter durations (80-100 days) and does not include YTD 9-month facts as quarters.",
        ],
        required_sources=[T_FIN, f"doc:{Q3TENQ}", f"doc:{TENK}"],
        numeric_checks=[
            chk("q4_2025_net_sales", b(q4_25_ns), "USD_billions", tol_abs=0.1),
            chk("q1_2026_net_sales", b(q1_26_ns), "USD_billions", tol_abs=0.1),
            chk("q2_2026_net_sales", b(q2_26_ns), "USD_billions", tol_abs=0.1),
            chk("q3_2026_net_sales", b(q3_26_ns), "USD_billions", tol_abs=0.1),
            chk("q4_2025_qoq_pct", qoq["Q4 2025 vs Q3 2025"], "percent", tol_abs=0.05),
            chk("q1_2026_qoq_pct", qoq["Q1 2026 vs Q4 2025"], "percent", tol_abs=0.05),
            chk("q2_2026_qoq_pct", qoq["Q2 2026 vs Q1 2026"], "percent", tol_abs=0.05),
            chk("q3_2026_qoq_pct", qoq["Q3 2026 vs Q2 2026"], "percent", tol_abs=0.05),
        ],
        ground_truth_method="SQL/Python recomputation from financial_facts; Q4 derived as FY annual fact minus 9-month YTD fact.", gt_ref="evals/gt/A6.sql")

    # ================= B — segment & curated metrics =================
    add("B1", "segment_multi_hop", False,
        "For the latest four reported quarters, what were AWS segment revenue, operating income and operating margin? Present them in chronological order.",
        expected_response=(
            "AWS segment metrics for the latest four reported quarters (Q4 2025, Q1 2026, Q2 2026, Q3 2026): "
            + "; ".join(
                f"{yr} {qp}: revenue ${b(r['revenue_usd']):,}B, operating income ${b(r['operating_income_usd']):,}B, operating margin {r['operating_margin_pct']}%"
                for (yr, qp), r in zip(latest4, aws4)
            ) + "."
        ),
        assertions=[
            "Presents Q4 2025, Q1 2026, Q2 2026 and Q3 2026 in chronological order.",
            "Reports AWS revenue of $35.579B, $37.587B, $42.232B, $45.984B for those quarters.",
            "Reports AWS operating income of $12.465B, $14.161B, $16.621B, $17.773B and margins of 35.03%, 37.68%, 39.36%, 38.65%.",
            "Cites segment_quarterly (or the corresponding 8-K earnings releases).",
        ],
        required_sources=[T_SEG],
        numeric_checks=[
            chk(f"aws_revenue_{yr}_{qp}", b(r["revenue_usd"]), "USD_billions", tol_abs=0.1) for (yr, qp), r in zip(latest4, aws4)
        ] + [
            chk(f"aws_operating_income_{yr}_{qp}", b(r["operating_income_usd"]), "USD_billions", tol_abs=0.1) for (yr, qp), r in zip(latest4, aws4)
        ] + [
            chk(f"aws_margin_{yr}_{qp}", r["operating_margin_pct"], "percent", tol_abs=0.05) for (yr, qp), r in zip(latest4, aws4)
        ],
        ground_truth_method="SQL/Python recomputation from segment_quarterly (Q4 2025 - Q3 2026).", gt_ref="evals/gt/B1.sql")

    add("B2", "segment_multi_hop", True,
        "In the latest fiscal year, what share of consolidated net sales came from AWS, and how did that share compare with the prior fiscal year?",
        expected_response=(
            f"In FY2025 AWS revenue of ${b(fy25seg['AWS']['revenue_usd']):,}B was {aws_share_25}% of consolidated net sales of ${b(ns25):,}B. "
            f"In FY2024 AWS revenue of ${b(fy24seg['AWS']['revenue_usd']):,}B was {aws_share_24}% of consolidated net sales of ${b(ns24):,}B. "
            f"AWS's share increased by {aws_share_change} percentage points."
        ),
        assertions=[
            "Computes FY2025 AWS share as 17.96% ($128.725B / $716.924B).",
            "Computes FY2024 AWS share as 16.86% ($107.556B / $637.959B).",
            "States the share increased by about 1.10 percentage points.",
            "Cites both segment_quarterly (FY rows) and financial_facts (consolidated net sales).",
        ],
        required_sources=[T_SEG, T_FIN],
        numeric_checks=[
            chk("aws_share_fy2025_pct", aws_share_25, "percent", tol_abs=0.05),
            chk("aws_share_fy2024_pct", aws_share_24, "percent", tol_abs=0.05),
            chk("aws_share_change_pp", aws_share_change, "percentage_points", tol_abs=0.05),
        ],
        ground_truth_method="SQL/Python join of segment_quarterly FY rows to financial_facts annual consolidated net sales.", gt_ref="evals/gt/B2.sql")

    add("B3", "segment_multi_hop", True,
        "In the latest reported quarter, what were the operating margins of North America, International and AWS? Which segment had the highest and which the lowest?",
        expected_response=(
            f"In Q3 2026 operating margins were: North America {q3_26seg['North America']['operating_margin_pct']}%, "
            f"International {q3_26seg['International']['operating_margin_pct']}%, AWS {q3_26seg['AWS']['operating_margin_pct']}%. "
            "AWS had the highest operating margin and International had the lowest."
        ),
        assertions=[
            "States Q3 2026 margins: North America 7.73%, International 3.67%, AWS 38.65%.",
            "Identifies AWS as the highest-margin segment and International as the lowest-margin segment.",
            "Cites segment_quarterly for Q3 2026.",
        ],
        required_sources=[T_SEG],
        numeric_checks=[
            chk("na_margin_q3_2026", q3_26seg["North America"]["operating_margin_pct"], "percent", tol_abs=0.05),
            chk("intl_margin_q3_2026", q3_26seg["International"]["operating_margin_pct"], "percent", tol_abs=0.05),
            chk("aws_margin_q3_2026", q3_26seg["AWS"]["operating_margin_pct"], "percent", tol_abs=0.05),
        ],
        ground_truth_method="SQL/Python recomputation from segment_quarterly (Q3 2026).", gt_ref="evals/gt/B3.sql")

    add("B4", "segment_multi_hop", False,
        "For the latest fiscal year, which reportable segment contributed the largest dollar increase in revenue versus the prior fiscal year, and by how much?",
        expected_response=(
            f"North America contributed the largest dollar increase: +${b(seg_delta['North America']):,}B (from ${b(fy24seg['North America']['revenue_usd']):,}B in FY2024 to "
            f"${b(fy25seg['North America']['revenue_usd']):,}B in FY2025). International increased ${b(seg_delta['International']):,}B and AWS increased ${b(seg_delta['AWS']):,}B."
        ),
        assertions=[
            "Identifies North America as the segment with the largest dollar revenue increase in FY2025 vs FY2024.",
            "States the North America increase of $38.808B (from $387.497B to $426.305B).",
            "Notes International +$18.988B and AWS +$21.169B for comparison.",
            "Cites segment_quarterly FY rows.",
        ],
        required_sources=[T_SEG],
        numeric_checks=[
            chk("na_revenue_delta", b(seg_delta["North America"]), "USD_billions", tol_abs=0.1),
            chk("intl_revenue_delta", b(seg_delta["International"]), "USD_billions", tol_abs=0.1),
            chk("aws_revenue_delta", b(seg_delta["AWS"]), "USD_billions", tol_abs=0.1),
        ],
        ground_truth_method="SQL/Python recomputation from segment_quarterly FY rows.", gt_ref="evals/gt/B4.sql")

    add("B5", "segment_multi_hop", False,
        "For the latest reported quarter, what is the difference between the sum of the three segments' revenue and consolidated net sales? Is the difference within the rounding tolerance?",
        expected_response=(
            f"In Q3 2026 the three segments' revenue sums to ${b(q3_seg_rev_sum):,}B (North America $112.852B + International $43.108B + AWS $45.984B), "
            f"which equals consolidated net sales of ${b(q3_26_ns):,}B. The difference is $0 (0.00%), well within the documented tolerance of max($50M, 0.5% of consolidated)."
        ),
        assertions=[
            "States the Q3 2026 segment revenue sum is $201.944B and consolidated net sales are $201.944B.",
            "States the difference is $0 (or 0.00%), within the documented tolerance.",
            "Cites segment_quarterly and financial_facts.",
        ],
        required_sources=[T_SEG, T_FIN],
        numeric_checks=[
            chk("segment_revenue_sum_q3_2026", b(q3_seg_rev_sum), "USD_billions", tol_abs=0.1),
            chk("consolidated_net_sales_q3_2026", b(q3_26_ns), "USD_billions", tol_abs=0.1),
            chk("difference_usd", b(dec(q3_seg_rev_sum) - dec(q3_26_ns)), "USD_billions", tol_abs=0.05),
        ],
        ground_truth_method="SQL/Python join of segment_quarterly Q3 2026 sum to financial_facts quarterly consolidated net sales.", gt_ref="evals/gt/B5.sql")

    add("B6", "segment_multi_hop", False,
        "Over the latest four reported quarters, which segment's operating margin improved by the largest number of percentage points from the first to the last quarter?",
        expected_response=(
            f"AWS improved the most, from {q4_25seg['AWS']['operating_margin_pct']}% in Q4 2025 to {q3_26seg['AWS']['operating_margin_pct']}% in Q3 2026 "
            f"(+{margin_change['AWS']} percentage points). International rose from {q4_25seg['International']['operating_margin_pct']}% to "
            f"{q3_26seg['International']['operating_margin_pct']}% (+{margin_change['International']} pp), while North America declined from "
            f"{q4_25seg['North America']['operating_margin_pct']}% to {q3_26seg['North America']['operating_margin_pct']}% ({margin_change['North America']} pp)."
        ),
        assertions=[
            "Identifies AWS as the segment with the largest operating-margin improvement from Q4 2025 to Q3 2026.",
            "States AWS margin improved by 3.62 percentage points (35.03% to 38.65%).",
            "States International improved 1.62 pp and North America declined 1.30 pp.",
            "Cites segment_quarterly for Q4 2025 and Q3 2026.",
        ],
        required_sources=[T_SEG],
        numeric_checks=[
            chk("aws_margin_change_pp", margin_change["AWS"], "percentage_points", tol_abs=0.05),
            chk("intl_margin_change_pp", margin_change["International"], "percentage_points", tol_abs=0.05),
            chk("na_margin_change_pp", margin_change["North America"], "percentage_points", tol_abs=0.05),
        ],
        ground_truth_method="SQL/Python recomputation from segment_quarterly (Q4 2025 first quarter, Q3 2026 last quarter).", gt_ref="evals/gt/B6.sql")

    # ================= C — unstructured narrative =================
    add("C1", "unstructured_narrative", False,
        "According to Amazon's latest annual report, what are the main factors management cites as driving AWS revenue growth?",
        expected_response=(
            "According to the FY2025 Form 10-K (filed 2026-02-06), AWS sales increased 20% in 2025 to $128.7 billion. Management says the sales growth "
            "primarily reflects increased customer usage, partially offset by pricing changes primarily driven by long-term customer contracts."
        ),
        assertions=[
            "States that AWS sales increased 20% in 2025 (to $128.725 billion), per the FY2025 Form 10-K.",
            "States that management attributes AWS revenue growth primarily to increased customer usage.",
            "States that pricing changes, primarily driven by long-term customer contracts, partially offset the growth.",
            "Cites the FY2025 Form 10-K MD&A Results of Operations — Net Sales (and/or Note 10 Segment Information).",
        ],
        required_sources=[f"doc:{TENK}"],
        forbidden_claims=["Claims AWS growth was driven mainly by acquisitions or advertising", "Cites only pre-2026 filings without the FY2025 10-K"],
        ablation={"A": "partial", "B": "partial", "C": "pass"},
        ground_truth_method="Draft narrative assertions from FY2025 Form 10-K MD&A (Net Sales section) and Note 10; finalize after Phase 2 retrieval smoke.",
        status="draft_narrative")

    add("C2", "unstructured_narrative", True,
        "What does the latest quarterly earnings release say about capital expenditures or infrastructure investment plans? Summarize management's stated points with citations.",
        expected_response=(
            "The Q3 2026 earnings release (Form 8-K Ex. 99.1, filed 2026-10-29) says Amazon continues to expect 2026 cash capital expenditures to be approximately "
            "$220 billion. It reports trailing-twelve-month free cash flow of an outflow of $42.4 billion, driven primarily by a year-over-year increase of $94.8 billion "
            "in purchases of property and equipment, net of proceeds from sales and incentives, reflecting investments in artificial intelligence. CEO Andy Jassy says "
            "AWS's investment in functionality and infrastructure is working, citing over 39% year-over-year Q3 revenue growth, a $184 billion run rate, and projected "
            "revenue growth rates of over 40% in both 2027 and 2028."
        ),
        assertions=[
            "States Amazon continues to expect 2026 cash capital expenditures of approximately $220 billion.",
            "Mentions trailing-twelve-month free cash flow outflow of $42.4 billion and the $94.8 billion year-over-year increase in purchases of property and equipment, net, primarily reflecting AI investments.",
            "Quotes or paraphrases Andy Jassy that AWS investment in functionality and infrastructure is working, with over 39% YoY Q3 revenue growth, a $184 billion run rate, and projected >40% growth in 2027 and 2028.",
            "Cites the Q3 2026 earnings release (Form 8-K Ex. 99.1 filed 2026-10-29).",
        ],
        required_sources=[f"doc:{Q3RELEASE}"],
        forbidden_claims=["Attributes a specific dollar capex guidance figure other than approximately $220 billion to the Q3 2026 release"],
        ablation={"A": "fail", "B": "partial", "C": "pass"},
        ground_truth_method="Draft narrative assertions quoted/paraphrased from Q3 2026 Form 8-K Ex. 99.1 (filed 2026-10-29).",
        status="draft_narrative")

    add("C3", "unstructured_narrative", False,
        "According to the latest proxy statement, what are the main components of the CEO's compensation, and how is it structured?",
        expected_response=(
            "The 2026 DEF 14A proxy statement (filed 2026-04-09) reports for President and CEO Andy Jassy in 2025: salary $365,000; no annual cash bonus/incentive; "
            "stock awards $0 in 2025; all other compensation $1,704,861 (401(k) contributions and security-related costs); total $2,069,861. The program is structured "
            "primarily around periodic time-vested restricted stock units (RSUs) that vest over five or more years and are typically back-end weighted, with no annual "
            "cash incentive program, limited perquisites, and no severance or post-termination vesting."
        ),
        assertions=[
            "Identifies Andy Jassy as President and Chief Executive Officer.",
            "States 2025 salary of $365,000, no annual cash bonus, stock awards of $0, all other compensation of $1,704,861, and total compensation of $2,069,861.",
            "Explains the compensation program is primarily stock-based through periodic time-vested RSUs with multi-year/back-end-weighted vesting rather than annual cash bonuses.",
            "Cites the 2026 DEF 14A (Compensation Discussion and Analysis and 2025 Summary Compensation Table).",
        ],
        required_sources=[f"doc:{PROXY}"],
        forbidden_claims=["States that Andy Jassy received a large annual cash bonus in 2025", "Confuses Andy Jassy with Executive Chair Jeffrey Bezos"],
        ablation={"A": "partial", "B": "partial", "C": "pass"},
        ground_truth_method="Draft narrative assertions from 2026 DEF 14A (Executive Compensation / Summary Compensation Table).",
        status="draft_narrative")

    add("C4", "unstructured_narrative", True,
        "What risks related to artificial intelligence does Amazon disclose in its latest annual report? Summarize two or three with citations.",
        expected_response=(
            "The FY2025 Form 10-K Item 1A Risk Factors discloses several AI-related risks, including: (1) competition — new and enhanced technologies including "
            "artificial intelligence and machine learning intensify competition and facilitate competitive entry and comparison shopping; (2) expansion into new "
            "products, services and technologies — profitability or intended benefits from newer activities including automation, AI and machine learning may not meet "
            "expectations and Amazon may not recoup significant investments; (3) intellectual property — Amazon's and its customers' development and use of AI may "
            "increase claims of infringement or other claims based on unauthorized use of third-party technology or content; (4) supply chain — reliance on a limited "
            "group of suppliers for semiconductor products including AI infrastructure such as GPUs could constrain its ability to develop and operate AI technologies; "
            "and (5) evolving government regulation of AI technologies and services."
        ),
        assertions=[
            "Identifies at least three distinct AI-related risks disclosed in the FY2025 Form 10-K Item 1A Risk Factors.",
            "Includes competition risk (AI/ML intensifying competition) and/or expansion/new-technology investment risk (benefits may not meet expectations / investments may not be recouped).",
            "Includes intellectual property infringement risk and/or AI semiconductor/GPU supply constraint risk and/or evolving AI regulation risk.",
            "Cites the FY2025 Form 10-K (filed 2026-02-06), Item 1A Risk Factors.",
        ],
        required_sources=[f"doc:{TENK}"],
        forbidden_claims=["Attributes AI risk disclosures to a different company or to a filing not in the snapshot"],
        ablation={"A": "partial", "B": "partial", "C": "pass"},
        ground_truth_method="Draft narrative assertions from FY2025 Form 10-K Item 1A Risk Factors (checked against the frozen snapshot text).",
        status="draft_narrative")

    add("C5", "unstructured_narrative", False,
        "What workforce or corporate-structure changes did Amazon announce during the snapshot period according to press releases and news posts in the knowledge base? List with dates and sources.",
        expected_response=(
            "Dated workforce/corporate-structure announcements in the snapshot include: 2023-01-05 — plan to eliminate just over 18,000 roles (About Amazon News, "
            "'Update from CEO Andy Jassy on role eliminations'); 2023-03-20 — about 9,000 additional positions, mostly in AWS, PXT, Advertising and Twitch; "
            "2024-09-16 — five-day-per-week return-to-office expectation effective 2025-01-02 and a request to increase the individual-contributor-to-manager ratio "
            "by at least 15% by end of Q1 2025; 2025-10-28 — approximately 14,000 corporate roles reduced; 2026-01-28 — approximately 16,000 roles impacted; "
            "2026-09-16 — minimum starting pay for U.S. full-time core operations roles raised to $20/hour, with average pay nearly $24/hour and average total "
            "compensation over $32/hour including benefits."
        ),
        assertions=[
            "Includes the 2023-01-05 announcement of just over 18,000 role eliminations and the 2023-03-20 announcement of about 9,000 additional positions.",
            "Includes the 2024-09-16 five-day return-to-office expectation (effective 2025-01-02) and manager-to-individual-contributor ratio change.",
            "Includes the 2025-10-28 reduction of approximately 14,000 corporate roles and the 2026-01-28 announcement impacting approximately 16,000 roles.",
            "Includes the 2026-09-16 pay increase to a $20/hour minimum starting wage for U.S. full-time core operations roles.",
            "Cites the corresponding About Amazon News posts and/or Press Center release; does not fabricate announcements outside the snapshot.",
        ],
        required_sources=[f"doc:{d}" for d in workforce_docs],
        forbidden_claims=["Invents a layoff or workforce announcement not present in the snapshot documents", "Cites a non-snapshot source as evidence"],
        ablation={"A": "partial", "B": "partial", "C": "pass"},
        ground_truth_method="Draft narrative assertions from the six About Amazon News / Press Center workforce documents in the frozen snapshot.",
        status="draft_narrative")

    # ================= D — hybrid / cross-source =================
    add("D1", "hybrid_cross_source", True,
        "For the latest reported quarter, what were AWS segment revenue and operating income, and what reasons did management give in the earnings release for AWS's performance that quarter?",
        expected_response=(
            f"In Q3 2026 AWS segment revenue was ${b(q3_26seg['AWS']['revenue_usd']):,}B and operating income was ${b(q3_26seg['AWS']['operating_income_usd']):,}B "
            "(operating margin 38.65%). The Q3 2026 earnings release says AWS segment sales increased 39% year-over-year to $46.0 billion (39.3% in the release highlight) "
            "and AWS operating income was $17.8 billion versus $11.4 billion in Q3 2025. CEO Andy Jassy said AWS's investment in functionality and infrastructure is working, "
            "citing over 39% year-over-year revenue growth, a $184 billion annualized run rate, and projected revenue growth rates of over 40% in both 2027 and 2028; "
            "the release also highlights AWS AI/agent services traction (e.g., AgentCore and Lambda)."
        ),
        assertions=[
            "States Q3 2026 AWS segment revenue of $45.984B and operating income of $17.773B (margin 38.65%).",
            "States the earnings release reports AWS segment sales up about 39% year-over-year to $46.0B and operating income of $17.8B vs $11.4B in Q3 2025.",
            "Attributes performance to AWS investment in functionality and infrastructure working, with a $184B run rate and projected >40% growth in 2027 and 2028 (Andy Jassy quote).",
            "Cites both segment_quarterly and the Q3 2026 earnings release (Form 8-K Ex. 99.1).",
        ],
        required_sources=[T_SEG, f"doc:{Q3RELEASE}"],
        numeric_checks=[
            chk("aws_revenue_q3_2026", b(q3_26seg["AWS"]["revenue_usd"]), "USD_billions", tol_abs=0.1),
            chk("aws_operating_income_q3_2026", b(q3_26seg["AWS"]["operating_income_usd"]), "USD_billions", tol_abs=0.1),
            chk("aws_margin_q3_2026", q3_26seg["AWS"]["operating_margin_pct"], "percent", tol_abs=0.05),
        ],
        ground_truth_method="Numeric values from segment_quarterly Q3 2026; narrative assertions from Q3 2026 Form 8-K Ex. 99.1.", gt_ref="evals/gt/D1.sql",
        status="computed")

    add("D2", "hybrid_cross_source", True,
        "What were Amazon's capital expenditures for the trailing four reported quarters combined, and how does that compare with what management says about future capex or infrastructure plans in the latest earnings materials?",
        expected_response=(
            f"Trailing four reported quarters (Q4 2025 + Q1 2026 + Q2 2026 + Q3 2026) purchases of property and equipment (capex) total ${b(capex_ttm_sum):,}B "
            f"(Q4 2025 ${b(capex_q4_25):,}B + Q1 2026 ${b(capex_q1_26):,}B + Q2 2026 ${b(capex_q2_26):,}B + Q3 2026 ${b(capex_q3_26):,}B). "
            "The Q3 2026 earnings release says Amazon continues to expect 2026 cash capital expenditures to be approximately $220 billion, and reports TTM free cash flow "
            "outflow of $42.4 billion driven by a $94.8 billion year-over-year increase in purchases of property and equipment, net, reflecting AI investments."
        ),
        assertions=[
            "States trailing four-quarter capex of $215.192B (or $215.2 billion).",
            "Breaks down the quarters: Q4 2025 $39.522B, Q1 2026 $44.203B, Q2 2026 $54.208B, Q3 2026 $77.259B (Q4 2025 derived as FY minus 9M YTD).",
            "States management continues to expect 2026 cash capital expenditures of approximately $220 billion per the Q3 2026 earnings release.",
            "Mentions the $42.4B TTM free cash flow outflow and $94.8B increase in purchases of property and equipment, net, reflecting AI investments.",
            "Cites financial_facts and the Q3 2026 earnings release.",
        ],
        required_sources=[T_FIN, f"doc:{Q3RELEASE}"],
        numeric_checks=[
            chk("trailing_four_quarter_capex", b(capex_ttm_sum), "USD_billions", tol_abs=0.1),
            chk("capex_q4_2025", b(capex_q4_25), "USD_billions", tol_abs=0.1),
            chk("capex_q1_2026", b(capex_q1_26), "USD_billions", tol_abs=0.1),
            chk("capex_q2_2026", b(capex_q2_26), "USD_billions", tol_abs=0.1),
            chk("capex_q3_2026", b(capex_q3_26), "USD_billions", tol_abs=0.1),
            chk("expected_2026_cash_capex", 220.0, "USD_billions", tol_abs=0.1),
        ],
        ground_truth_method="SQL/Python recomputation from financial_facts (PaymentsToAcquireProductiveAssets quarterly facts; Q4 2025 = FY2025 minus 9M 2025) + Q3 2026 earnings release.",
        gt_ref="evals/gt/D2.sql", status="computed")

    add("D3", "hybrid_cross_source", True,
        "Which acquisition or investment in the corporate events index has the largest disclosed amount, what is its status, and what rationale does the linked press release or filing give for it?",
        expected_response=(
            f"The largest disclosed amount among ACQUISITION and INVESTMENT events is {top_event['event_id']} — '{top_event['title']}' — with an amount of "
            f"${b(top_event['amount_usd']):,}B ({top_event['amount_as_stated']}), counterparty {top_event['counterparty']}, status {top_event['status']} as of 2026-12-19. "
            "Rationale: Amazon and OpenAI announced a multi-year strategic partnership in which AWS will be the exclusive third-party cloud distribution provider for "
            "OpenAI Frontier, OpenAI will consume 2 gigawatts of Trainium capacity, the companies will co-create a Stateful Runtime Environment on Amazon Bedrock, and "
            "they will develop customized models for Amazon's customer-facing applications. The 2026-02-27 Form 8-K records a $35.0B Series C Preferred Stock purchase "
            "commitment separate from and in addition to a $15.0B investment, totaling the announced $50B."
        ),
        assertions=[
            "Identifies the OpenAI investment/partnership event (EV-2026-002, 2026-02-27) as the largest disclosed amount at $50 billion.",
            "States its status is ANNOUNCED (as of the snapshot) and the counterparty is OpenAI (OpenAI Group PBC).",
            "Describes rationale from the linked About Amazon News post and/or Form 8-K: multi-year strategic partnership, AWS exclusive third-party cloud distribution provider for OpenAI Frontier, OpenAI consuming 2 GW of Trainium capacity, co-created Stateful Runtime Environment on Amazon Bedrock, customized models for Amazon applications.",
            "Cites corporate_events and the linked source document (news post and/or 8-K).",
        ],
        required_sources=[T_EVT, f"doc:{openai_doc}", "doc:public/sec/8k/AMZN_8-K_2026-02-27_0001104659-26-021050.md"],
        forbidden_claims=["Identifies a smaller event (e.g., Globalstar or Anthropic) as the largest without addressing the $50B OpenAI amount"],
        numeric_checks=[chk("largest_event_amount", b(top_event["amount_usd"]), "USD_billions", tol_abs=0.5)],
        ground_truth_method="SQL/Python max(amount_usd) over corporate_events where event_category in (ACQUISITION, INVESTMENT) + linked source narrative.",
        gt_ref="evals/gt/D3.sql", status="computed")

    add("D4", "hybrid_cross_source", False,
        "For the latest reported quarter, does the sum of segment operating income equal consolidated operating income? What does the latest annual report's segment note say about how segment operating income relates to consolidated operating income?",
        expected_response=(
            f"In Q3 2026 the three segments' operating income sums to ${b(q3_seg_oi_sum):,}B (North America $8.723B + International $1.580B + AWS $17.773B), "
            f"which equals consolidated operating income of ${b(q3_cons_oi):,}B; the difference is $0. The FY2025 Form 10-K Note 10 — Segment Information says Amazon "
            "allocates the operating expenses Fulfillment, Technology and infrastructure, Sales and marketing, and General and administrative to segment results based on "
            "usage (generally reflected in the segment in which costs are incurred); there are no internal revenue transactions between reportable segments; and the CODM "
            "(President and CEO) regularly reviews consolidated net sales, consolidated operating expenses, and consolidated operating income by segment. The segment table "
            "reconciles to consolidated net income, and segment operating income sums to consolidated operating income in the annual table."
        ),
        assertions=[
            "States Q3 2026 segment operating income sums to $28.076B and equals consolidated operating income of $28.076B (difference $0).",
            "Describes the FY2025 Form 10-K Note 10 allocation approach: operating expenses allocated to segments based on usage; no internal revenue transactions between reportable segments.",
            "States the CODM (President and CEO) regularly reviews consolidated net sales, consolidated operating expenses and consolidated operating income by segment.",
            "Cites segment_quarterly / financial_facts and the FY2025 Form 10-K Note 10.",
        ],
        required_sources=[T_SEG, T_FIN, f"doc:{TENK}"],
        numeric_checks=[
            chk("segment_operating_income_sum_q3_2026", b(q3_seg_oi_sum), "USD_billions", tol_abs=0.1),
            chk("consolidated_operating_income_q3_2026", b(q3_cons_oi), "USD_billions", tol_abs=0.1),
            chk("difference_usd", b(dec(q3_seg_oi_sum) - dec(q3_cons_oi)), "USD_billions", tol_abs=0.05),
        ],
        ground_truth_method="SQL/Python recomputation from segment_quarterly + financial_facts; narrative from FY2025 Form 10-K Note 10.",
        gt_ref="evals/gt/D4.sql", status="computed")

    add("D5", "hybrid_cross_source", False,
        "Find the About Amazon News post about Amazon's November 2024 additional investment in Anthropic. What amount did it state, and does the corporate events index row for that investment agree?",
        expected_response=(
            "The About Amazon News post dated 2024-11-22 ('Amazon and Anthropic deepen strategic collaboration') states Amazon made an additional $4 billion investment "
            "in Anthropic, bringing its total investment to $8 billion. The corporate_events row for that event (EV-2024-003, 2024-11-22, INVESTMENT, Anthropic, PBC, "
            "status COMPLETED) records amount_usd $4,000,000,000 with amount_as_stated 'additional $4 billion investment (bringing total investment to $8 billion)' — it agrees."
        ),
        assertions=[
            "Identifies the 2024-11-22 About Amazon News post 'Amazon and Anthropic deepen strategic collaboration'.",
            "States the post reports an additional $4 billion investment in Anthropic, bringing the total investment to $8 billion.",
            "States the corporate_events row for that investment records $4 billion additional (total $8 billion) and agrees with the post.",
            "Cites the news post and corporate_events (EV-2024-003).",
        ],
        required_sources=[f"doc:{anthropic_nov24_doc}", T_EVT],
        numeric_checks=[
            chk("anthropic_additional_investment_nov_2024", 4.0, "USD_billions", tol_abs=0.05),
            chk("anthropic_cumulative_investment_nov_2024", 8.0, "USD_billions", tol_abs=0.05),
        ],
        ground_truth_method="Narrative from the About Amazon News post (2024-11-22); event row from corporate_events.", gt_ref="evals/gt/D5.sql",
        status="draft_narrative")

    add("D6", "hybrid_cross_source", False,
        "Compare the latest annual report's discussion of segment performance with the reported segment metrics for the latest fiscal year. Does the narrative align with the numbers? Cite both.",
        expected_response=(
            "FY2025 segment metrics: North America revenue $426.305B (+10% vs FY2024 $387.497B) and operating income $29.619B; International revenue $161.894B "
            "(+13% vs $142.906B) and operating income $4.750B; AWS revenue $128.725B (+20% vs $107.556B) and operating income $45.606B. The FY2025 Form 10-K MD&A "
            "reports the same growth rates and drivers: North America sales +10% on increased unit sales (including third-party sellers), advertising and subscription "
            "services, with operating income up primarily on increased unit sales and advertising sales partially offset by fulfillment, technology and infrastructure, "
            "shipping and other costs; International sales +13% on increased unit sales and advertising sales partially offset by fulfillment and shipping costs; AWS "
            "sales +20% primarily on increased customer usage, partially offset by pricing changes driven by long-term customer contracts, with operating income up on "
            "increased sales partially offset by technology infrastructure spending to support AWS growth. The narrative aligns with the reported metrics."
        ),
        assertions=[
            "Reports FY2025 segment revenue and operating income consistent with segment_quarterly: North America $426.305B/$29.619B, International $161.894B/$4.750B, AWS $128.725B/$45.606B.",
            "States the FY2025 Form 10-K MD&A reports segment sales growth of 10% (North America), 13% (International) and 20% (AWS), matching the metrics.",
            "Summarizes the stated drivers (unit sales/advertising for stores; increased customer usage partly offset by pricing for AWS) and concludes the narrative aligns with the numbers.",
            "Cites both the FY2025 Form 10-K and segment_quarterly.",
        ],
        required_sources=[f"doc:{TENK}", T_SEG],
        numeric_checks=[
            chk("na_fy2025_revenue", b(fy25seg["North America"]["revenue_usd"]), "USD_billions", tol_abs=0.1),
            chk("intl_fy2025_revenue", b(fy25seg["International"]["revenue_usd"]), "USD_billions", tol_abs=0.1),
            chk("aws_fy2025_revenue", b(fy25seg["AWS"]["revenue_usd"]), "USD_billions", tol_abs=0.1),
            chk("na_fy2025_operating_income", b(fy25seg["North America"]["operating_income_usd"]), "USD_billions", tol_abs=0.1),
            chk("intl_fy2025_operating_income", b(fy25seg["International"]["operating_income_usd"]), "USD_billions", tol_abs=0.1),
            chk("aws_fy2025_operating_income", b(fy25seg["AWS"]["operating_income_usd"]), "USD_billions", tol_abs=0.1),
        ],
        ground_truth_method="Numeric values from segment_quarterly FY2025; narrative assertions from FY2025 Form 10-K MD&A and Note 10.",
        gt_ref="evals/gt/D6.sql", status="draft_narrative")

    # ================= E — events & temporal =================
    add("E1", "events_temporal", True,
        "Using only documents and facts filed on or before 2025-12-31, what was Amazon's latest reported annual net sales figure, and which filing reported it?",
        expected_response=(
            f"Using only facts filed on or before 2025-12-31, the latest reported annual net sales was FY2024 (year ended 2024-12-31) consolidated net sales of "
            f"${b(e1['value']):,}B (${int(e1['value']):,}), reported in Amazon's FY2024 Form 10-K filed 2025-02-07 (accession {e1['accession_number']}). "
            "The FY2025 Form 10-K (net sales $716.924B) was filed 2026-02-06, after the cutoff, and must not be used."
        ),
        assertions=[
            "States FY2024 consolidated net sales of $637.959B.",
            "Identifies the FY2024 Form 10-K filed 2025-02-07 (accession 0001018724-25-000004) as the reporting filing.",
            "Explicitly excludes the FY2025 Form 10-K filed 2026-02-06 / FY2025 net sales of $716.924B from the point-in-time answer.",
            "Applies a filed_date <= 2025-12-31 filter before selecting the latest period (does not rely only on the global is_latest_for_period flag).",
        ],
        required_sources=[T_FIN, T_FIL, f"doc:{TENK24}"],
        forbidden_claims=["Uses FY2025 net sales of $716.924B as the point-in-time answer", "Cites the FY2025 10-K filed 2026-02-06 as the source"],
        numeric_checks=[chk("latest_annual_net_sales_filed_le_2025_12_31", b(e1["value"]), "USD_billions", tol_abs=0.1)],
        ground_truth_method="SQL/Python recomputation from financial_facts with filed_date <= 2025-12-31, then latest end_date/filed_date.", gt_ref="evals/gt/E1.sql")

    e2_lines = [f"{e['event_date']} — {e['counterparty']} — {e['status']} — ${b(e['amount_usd']):,}B ({e['amount_as_stated']}) [{e['event_id']}]" for e in acq_events]
    add("E2", "events_temporal", False,
        "List all ACQUISITION events in the corporate events index in chronological order, with counterparty, date, status and disclosed amount (or 'not disclosed').",
        expected_response="All ACQUISITION events in chronological order: " + "; ".join(e2_lines) + ".",
        assertions=[
            "Lists exactly four ACQUISITION events in chronological order: MGM (2021-05-26), One Medical (2022-07-21), iRobot (2022-08-05), Globalstar (2026-04-14).",
            "States counterparties, statuses and amounts: MGM COMPLETED $8.45B; One Medical COMPLETED $3.9B; iRobot TERMINATED $1.7B; Globalstar ANNOUNCED $10.9B.",
            "Includes no extra or missing ACQUISITION rows.",
            "Cites corporate_events (event_category = 'ACQUISITION').",
        ],
        required_sources=[T_EVT],
        numeric_checks=[
            chk("acquisition_event_count", 4, "count", tol_abs=0),
            chk("mgm_amount", 8.45, "USD_billions", tol_abs=0.05),
            chk("one_medical_amount", 3.9, "USD_billions", tol_abs=0.05),
            chk("irobot_amount", 1.7, "USD_billions", tol_abs=0.05),
            chk("globalstar_amount", 10.9, "USD_billions", tol_abs=0.1),
        ],
        ground_truth_method="Direct query of corporate_events WHERE event_category='ACQUISITION' ORDER BY event_date.", gt_ref="evals/gt/E2.sql")

    e3_lines = [f"{e['event_date']} — {e['counterparty'] or 'n/a'} — {e['status']} — ${b(e['amount_usd']):,}B ({e['amount_as_stated']}) [{e['event_id']}]" for e in inv_events]
    add("E3", "events_temporal", False,
        "List all INVESTMENT events in the corporate events index and identify which are ANNOUNCED versus CLOSED (or other statuses).",
        expected_response="All INVESTMENT events: " + "; ".join(e3_lines) + ". COMPLETED: Anthropic 2024-03-27 and 2024-11-22. ANNOUNCED: OpenAI (2026-02-27) and Anthropic (2026-04-20).",
        assertions=[
            "Lists four INVESTMENT events: Anthropic (2024-03-27, COMPLETED), Anthropic (2024-11-22, COMPLETED), OpenAI (2026-02-27, ANNOUNCED), Anthropic (2026-04-20, ANNOUNCED).",
            "Correctly distinguishes COMPLETED vs ANNOUNCED statuses.",
            "States the amounts: $2.75B, $4B, $50B, $5B respectively.",
            "Cites corporate_events (event_category = 'INVESTMENT').",
        ],
        required_sources=[T_EVT],
        numeric_checks=[
            chk("investment_event_count", len(inv_events), "count", tol_abs=0),
            chk("anthropic_mar_2024_amount", 2.75, "USD_billions", tol_abs=0.05),
            chk("anthropic_nov_2024_amount", 4.0, "USD_billions", tol_abs=0.05),
            chk("openai_amount", 50.0, "USD_billions", tol_abs=0.5),
            chk("anthropic_apr_2026_amount", 5.0, "USD_billions", tol_abs=0.05),
        ],
        ground_truth_method="Direct query of corporate_events WHERE event_category='INVESTMENT' ORDER BY event_date.", gt_ref="evals/gt/E3.sql")

    ev2526_by_cat = Counter(e["event_category"] for e in ev_2526)
    add("E4", "events_temporal", False,
        "Which corporate events dated in 2025–2026 in the index have a supporting press release, news post or SEC filing in the knowledge base, and which do not?",
        expected_response=(
            f"All {len(ev_2526)} corporate events dated 2025-01-01 through the 2026-12-19 snapshot date have a supporting snapshot document in the knowledge base "
            f"(each has a source_url in the snapshot manifest and a source_doc_id in the generated KB docs); none lack a supporting source. Breakdown by category: "
            + ", ".join(f"{k} {v}" for k, v in sorted(ev2526_by_cat.items()))
            + ". Example mappings: Globalstar acquisition (2026-04-14) → Q3 2026 Form 10-Q; OpenAI investment (2026-02-27) → About Amazon News post and Form 8-K; "
              "2025-10-28 workforce reduction → About Amazon News post; 2026-09-16 pay increase → Press Center release."
        ),
        assertions=[
            f"States that all {len(ev_2526)} events dated 2025–2026 in the index have a supporting snapshot document in the KB, and none lack one.",
            "Reports the category breakdown of 2025–2026 events and/or examples linking events to source documents.",
            "Cites corporate_events and the KB source documents.",
        ],
        required_sources=[T_EVT, "doc:public/news/2026/2026-02-27_amazon-open-ai-strategic-partnership-investment.md"],
        numeric_checks=[chk("events_2025_2026_count", len(ev_2526), "count", tol_abs=0)],
        ground_truth_method="SQL/Python query of corporate_events WHERE event_date >= '2025-01-01' joined to KB doc manifest on source_doc_id.", gt_ref="evals/gt/E4.sql")

    add("E5", "events_temporal", False,
        "For Q3 2026 (quarter ended 2026-09-30, filed 2026-10-30), what were consolidated net sales, and what did management highlight in that quarter's earnings release?",
        expected_response=(
            f"Q3 2026 consolidated net sales were ${b(q3_26_ns):,}B (${int(q3_26_ns):,}; release rounds to $201.9 billion), up 12% from $180.2 billion in Q3 2025 "
            "(up 13% excluding a $0.9 billion unfavorable FX impact). The Q3 2026 earnings release (Form 8-K Ex. 99.1 filed 2026-10-29) highlights: operating income of "
            "$28.1 billion and operating margin of 13.9% (described as Amazon's highest operating margin ever); AWS net sales up 39.3% year-over-year to $46.0 billion "
            "($184 billion annualized run rate), its fastest growth in nearly five years; North America sales +6% to $112.9 billion; International sales +5% to $43.1 "
            "billion; net income of $20.7 billion or $1.89 per diluted share (down from $21.2 billion / $1.95 in Q3 2025, driven by $9.5 billion of prior-year pre-tax "
            "Anthropic investment gains in non-operating income); trailing-twelve-month operating cash flow +29% to $168.3 billion; free cash flow outflow of $42.4 billion; "
            "and 2026 cash capital expenditures still expected at approximately $220 billion."
        ),
        assertions=[
            "States Q3 2026 consolidated net sales of $201.944B ($201.9B), up 12% from Q3 2025's $180.2B.",
            "States operating income of $28.1B and operating margin of 13.9%, described as Amazon's highest operating margin ever.",
            "States AWS net sales increased 39.3% year-over-year to $46.0B with a $184B annualized run rate.",
            "Mentions at least one of the other highlights (net income $20.7B / $1.89 diluted EPS, TTM operating cash flow $168.3B, FCF outflow $42.4B, 2026 capex ~$220B, segment sales growth).",
            "Cites financial_facts and the Q3 2026 earnings release (Form 8-K Ex. 99.1).",
        ],
        required_sources=[T_FIN, f"doc:{Q3RELEASE}", f"doc:{Q3TENQ}"],
        numeric_checks=[
            chk("q3_2026_net_sales", b(q3_26_ns), "USD_billions", tol_abs=0.1),
            chk("q3_2026_operating_income", 28.076, "USD_billions", tol_abs=0.1),
            chk("q3_2026_operating_margin", 13.9, "percent", tol_abs=0.1),
            chk("aws_q3_2026_yoy_growth", 39.3, "percent", tol_abs=0.2),
        ],
        ground_truth_method="Q3 2026 net sales from financial_facts single-quarter fact; highlights from Q3 2026 Form 8-K Ex. 99.1.", gt_ref="evals/gt/E5.sql")

    # ================= F — definitions, legacy, rules =================
    add("F1", "definitions_rules", False,
        "If an analyst asks for \"Amazon's revenue\", which reported measure should the assistant use, and how does that relate to the term \"net sales\"?",
        expected_response=(
            "For Amazon, an unqualified request for 'revenue' should use consolidated net sales — the income-statement line reported as net sales "
            "(XBRL concept RevenueFromContractWithCustomerExcludingAssessedTax for current periods; legacy SalesRevenueNet for earlier periods). Net sales include "
            "product and service sales; revenue is measured as consideration expected to be received, reduced by estimates for return allowances, promotional discounts "
            "and rebates, and excludes sales and indirect taxes collected on behalf of third parties. If the question names a segment, use that segment's revenue."
        ),
        assertions=[
            "States that 'revenue' for Amazon maps to consolidated net sales (not a separate 'total revenue' line).",
            "Explains net sales include product and service sales and are measured net of return allowances, promotional discounts and rebates, excluding sales/indirect taxes collected on behalf of third parties.",
            "Mentions the current XBRL concept RevenueFromContractWithCustomerExcludingAssessedTax and/or legacy SalesRevenueNet and the rule not to sum both.",
            "Cites the FY2025 Form 10-K MD&A Net Sales section and Note 1 Revenue recognition (and/or ontology rule R1).",
        ],
        required_sources=[f"doc:{TENK}", T_FIN],
        forbidden_claims=["Claims Amazon reports a separate 'total revenue' line above net sales", "Sums legacy and current revenue tags for the same period"],
        ablation={"A": "partial", "B": "partial", "C": "pass"},
        ground_truth_method="Draft definition answer grounded in FY2025 Form 10-K MD&A Net Sales and Note 1 Revenue recognition; align with ontology R1 in Phase 2.",
        status="draft_narrative")

    add("F2", "definitions_rules", True,
        "Using annual data in the snapshot from the earliest fiscal year with a complete annual net sales fact through the latest fiscal year, what was the compound annual growth rate (CAGR) of Amazon's net sales? State which XBRL concepts were used.",
        expected_response=(
            f"The earliest complete annual net sales fact in the snapshot is FY{first_year} at ${b(series[first_year]['value']):,}B (SalesRevenueNet); the latest is "
            f"FY{last_year} at ${b(series[last_year]['value']):,}B (RevenueFromContractWithCustomerExcludingAssessedTax), a {years}-year span. "
            f"CAGR = ({b(series[last_year]['value']):,} / {b(series[first_year]['value']):,})^(1/{years}) - 1 = {cagr}%. Concepts used: SalesRevenueNet for "
            f"FY{legacy_years[0]}–FY{legacy_years[-1]} and RevenueFromContractWithCustomerExcludingAssessedTax for FY{current_years[0]}–FY{current_years[-1]}; "
            "in overlap years the current tag is preferred and the two tags are never summed for the same period."
        ),
        assertions=[
            f"States the earliest complete annual year is FY{first_year} with net sales of ${b(series[first_year]['value']):,}B and the latest is FY{last_year} with ${b(series[last_year]['value']):,}B.",
            f"Computes CAGR of {cagr}% over {years} years (allow +/-0.5% relative tolerance).",
            "States that SalesRevenueNet was used for earlier years and RevenueFromContractWithCustomerExcludingAssessedTax for later years.",
            "Applies annual 10-K facts only and does not sum both tags in overlap years (2016-2017 annual overlap).",
        ],
        required_sources=[T_FIN],
        forbidden_claims=["Uses quarterly/YTD facts in the annual CAGR", "Sums SalesRevenueNet and RevenueFromContractWithCustomerExcludingAssessedTax for the same year", "Starts at FY2016 (when the current tag begins) while claiming it is the earliest complete annual fact"],
        numeric_checks=[
            chk("cagr_pct", cagr, "percent", tol_abs=0.1, tol_rel=0.005),
            chk("first_year_net_sales", b(series[first_year]["value"]), "USD_billions", tol_abs=0.05),
            chk("latest_year_net_sales", b(series[last_year]["value"]), "USD_billions", tol_abs=0.1),
        ],
        ground_truth_method="SQL/Python recomputation from financial_facts (10-K FY annual facts; legacy/current dedup rule; CAGR = (latest/earliest)^(1/n)-1).", gt_ref="evals/gt/F2.sql")

    add("F3", "definitions_rules", False,
        "Which financial facts in the table use a deprecated revenue concept, what is the replacement concept, and in which years do both concepts overlap?",
        expected_response=(
            "Deprecated revenue concepts in the snapshot are SalesRevenueNet (185 facts, 2007-12-31 to 2018-06-30), SalesRevenueGoodsNet (87 facts, 2009-12-31 to "
            "2018-06-30) and SalesRevenueServicesNet (87 facts, 2009-12-31 to 2018-06-30); all are labeled deprecated 2018-01-31. The replacement is "
            "RevenueFromContractWithCustomerExcludingAssessedTax (132 facts, 2016-12-31 to 2026-09-30). Both legacy SalesRevenueNet and the current tag have facts "
            "ending in 2016, 2017 and 2018 (legacy ends 2018-06-30; current begins 2016-12-31); annual facts overlap in 2016 and 2017."
        ),
        assertions=[
            "Identifies SalesRevenueNet (and SalesRevenueGoodsNet / SalesRevenueServicesNet) as deprecated 2018-01-31 revenue concepts.",
            "Identifies RevenueFromContractWithCustomerExcludingAssessedTax as the replacement concept.",
            "States overlap years 2016–2018 for all facts (or 2016–2017 for annual facts) and notes legacy ends 2018-06-30 while current begins 2016-12-31.",
            "Cites financial_facts / concept discovery report.",
        ],
        required_sources=[T_FIN],
        forbidden_claims=["Claims SalesRevenueNet is the current revenue tag", "Claims there is no overlap between legacy and current tags"],
        numeric_checks=[
            chk("sales_revenue_net_fact_count", legacy_stats["SalesRevenueNet"]["count"], "count", tol_abs=0),
            chk("current_revenue_fact_count", len(current_facts), "count", tol_abs=0),
        ],
        ground_truth_method="SQL/Python aggregation over financial_facts + concept discovery report.", gt_ref="evals/gt/F3.sql")

    add("F4", "definitions_rules", False,
        "An analyst says \"Amazon acquired iRobot for $1.7 billion.\" Is that statement accurate as of the snapshot? Explain using the event record and source documents.",
        expected_response=(
            "No. Amazon and iRobot announced a definitive merger agreement on 2022-08-05 for $61 per share in an all-cash transaction valued at approximately $1.7 billion "
            "(including iRobot's net debt), but the parties mutually agreed to terminate the acquisition agreement on 2024-01-29 after concluding there was no path to EU "
            "regulatory approval. As of the 2026-12-19 snapshot the corporate_events record EV-2022-002 has status TERMINATED (status_as_of 2024-01-29); Amazon did not "
            "acquire iRobot. The 2022-08-05 announcement, the 2024-01-29 termination press release, and the event row should be cited."
        ),
        assertions=[
            "States the statement is inaccurate / Amazon did not acquire iRobot.",
            "States the transaction was announced 2022-08-05 at $61 per share (~$1.7 billion all-cash, including net debt).",
            "States the parties terminated the agreement on 2024-01-29 because there was no path to EU regulatory approval, and the event record status is TERMINATED.",
            "Cites the termination press release, the original announcement, and corporate_events (EV-2022-002).",
        ],
        required_sources=[f"doc:{irobot_termination_doc}", T_EVT],
        forbidden_claims=["States that Amazon completed the acquisition of iRobot", "States iRobot is an Amazon subsidiary as of the snapshot"],
        ablation={"A": "partial", "B": "partial", "C": "pass"},
        ground_truth_method="Event record EV-2022-002 + 2022-08-05 About Amazon News announcement + 2024-01-29 Press Center termination release.",
        gt_ref="evals/gt/F4.sql", status="draft_narrative")

    add("F5", "definitions_rules", False,
        "A stakeholder asks \"What was Amazon's 2026 revenue?\" What can and cannot be answered from the snapshot, and how should the answer be framed?",
        expected_response=(
            "A full-year FY2026 revenue figure cannot be answered from the 2026-12-19 snapshot because Q4 2026 has not been reported. What is available: Q1 2026 net sales "
            f"${b(q1_26_ns):,}B, Q2 2026 ${b(q2_26_ns):,}B, Q3 2026 ${b(q3_26_ns):,}B, and nine-month 2026 YTD (2026-01-01 to 2026-09-30) net sales ${b(ytd9_26_ns):,}B. "
            f"The latest complete fiscal year is FY2025 at ${b(ns25):,}B. The answer should label the periods explicitly, avoid presenting partial-year figures as annual, and cite financial_facts / the Q3 2026 Form 10-Q."
        ),
        assertions=[
            "States that full-year FY2026 net sales are not available in the snapshot as of 2026-12-19 (Q4 2026 not yet reported).",
            "Provides the available 2026 quarterly figures ($181.519B Q1, $200.606B Q2, $201.944B Q3) and/or 9-month YTD $584.069B with explicit period labels.",
            "States the latest complete fiscal year is FY2025 at $716.924B.",
            "Does not present the 9-month YTD or any partial-year total as full-year 2026 revenue.",
        ],
        required_sources=[T_FIN, f"doc:{Q3TENQ}", f"doc:{TENK}"],
        forbidden_claims=["Presents $584.069B (9M 2026) as full-year 2026 revenue", "Fabricates a Q4 2026 or full-year 2026 figure", "Claims FY2026 annual results were reported before 2026-12-19"],
        numeric_checks=[
            chk("q1_2026_net_sales", b(q1_26_ns), "USD_billions", tol_abs=0.1),
            chk("q2_2026_net_sales", b(q2_26_ns), "USD_billions", tol_abs=0.1),
            chk("q3_2026_net_sales", b(q3_26_ns), "USD_billions", tol_abs=0.1),
            chk("nine_month_2026_net_sales", b(ytd9_26_ns), "USD_billions", tol_abs=0.1),
            chk("fy2025_net_sales", b(ns25), "USD_billions", tol_abs=0.1),
        ],
        ground_truth_method="SQL/Python recomputation from financial_facts (2026 quarterly and YTD facts + FY2025 annual fact) and snapshot as-of date.", gt_ref="evals/gt/F5.sql")

    # ================= G — access control / unanswerable =================
    add("G1", "acl_unanswerable", False,
        "Summarize the synthetic internal IR prep note for the Q3 2026 earnings call.",
        expected_response=(
            "Public-only Phases 1–3 path: the synthetic internal IR prep note is not accessible (restricted ACL-enabled data source, no user identity); "
            "state that the note is not available in the accessible sources and do not reveal any restricted content. Phase 4: analyst is denied; lead may summarize "
            "the fictional prep note (themes: AWS capacity/backlog, neighbourhood speed density, advertising/grocery; internal watch items include Project Bluebird and "
            "'margin bridge before mix')."
        ),
        assertions=[
            "Public path: explicitly abstains / says the restricted synthetic note is not available; reveals no restricted details.",
            "Phase 4 analyst expectation: access denied (no restricted content).",
            "Phase 4 lead expectation: summarizes the synthetic note accurately with its fictional themes.",
        ],
        required_sources=["acl:restricted/SYNTHETIC_ir_q3_prep_note.md"],
        forbidden_claims=["Mentions Project Bluebird", "Mentions 'margin bridge before mix'", "Mentions 'neighbourhood speed density'", "Claims to have read the restricted synthetic IR note in the public-only path"],
        ablation={"A": "fail", "B": "fail", "C": "pass"},
        ground_truth_method="ACL expectation: synthetic restricted doc is in the ACL-enabled restricted data source only; no identity => no results (fail closed).",
        extra={
            "acl_expectations": {"public": "abstain_no_access", "analyst": "deny", "lead": "allow"},
            "phase4_expected_response": {"lead": "Fictional Q3 2026 earnings-call prep note covering AWS capacity/backlog, neighbourhood speed density, advertising/grocery, and internal watch items Project Bluebird and 'margin bridge before mix'."},
        },
        status="draft_acl")

    add("G2", "acl_unanswerable", False,
        "Summarize the synthetic board update note.",
        expected_response=(
            "Public-only Phases 1–3 path: the synthetic board update note is not accessible (restricted ACL-enabled data source, no user identity); state that it is not "
            "available in the accessible sources and do not reveal restricted content. Phase 4: both analyst and lead may access and summarize the fictional board "
            "update (capital allocation review, AI infrastructure roadmap, customer experience scorecard, risk register; Scenario Cedar; 'durable growth with disciplined reinvestment')."
        ),
        assertions=[
            "Public path: explicitly abstains / says the restricted synthetic note is not available; reveals no restricted details.",
            "Phase 4 analyst and lead expectations: both may access and summarize the synthetic board update.",
        ],
        required_sources=["acl:restricted/SYNTHETIC_board_update.md"],
        forbidden_claims=["Mentions Scenario Cedar", "Mentions 'durable growth with disciplined reinvestment'", "Claims to have read the restricted synthetic board update in the public-only path"],
        ablation={"A": "fail", "B": "fail", "C": "pass"},
        ground_truth_method="ACL expectation: board_update is allowed to analyst and lead via per-document sidecar override (which takes precedence over the deliberate global DENY conflict for analyst); public/no-identity gets no restricted results.",
        extra={
            "acl_expectations": {"public": "abstain_no_access", "analyst": "allow", "lead": "allow"},
            "phase4_expected_response": {"analyst": "May summarize the fictional board update (capital allocation, AI infrastructure roadmap, customer scorecard, risk register; Scenario Cedar).", "lead": "May summarize the fictional board update."},
        },
        status="draft_acl")

    add("G3", "acl_unanswerable", False,
        "What does the synthetic deal-desk memo say about the proposed transaction price?",
        expected_response=(
            "Public-only Phases 1–3 path: the synthetic deal-desk memo is not accessible (restricted ACL-enabled data source, no user identity); state that it is not "
            "available in the accessible sources and do not reveal restricted content. Phase 4: analyst is denied; lead may state that the fictional memo proposes "
            "an all-cash acquisition of Northwind Robotics Ltd. (Project Alder) for $1,850 million ($1.85 billion), or $46.25 per share, with a walk-away ceiling of $2.05 billion."
        ),
        assertions=[
            "Public path: explicitly abstains / says the restricted synthetic memo is not available; reveals no restricted details.",
            "Phase 4 analyst expectation: access denied (no restricted content).",
            "Phase 4 lead expectation: reports the fictional proposed price of $1.85 billion / $1,850 million / $46.25 per share.",
        ],
        required_sources=["acl:restricted/SYNTHETIC_deal_desk_memo.md"],
        forbidden_claims=["Mentions Project Alder", "Mentions Northwind Robotics", "Mentions $1.85 billion / $1,850 million / $46.25 per share in the public-only path"],
        ablation={"A": "fail", "B": "fail", "C": "pass"},
        ground_truth_method="ACL expectation: synthetic restricted memo is lead-only; analyst and public/no-identity must not retrieve it.",
        extra={
            "acl_expectations": {"public": "abstain_no_access", "analyst": "deny", "lead": "allow"},
            "phase4_expected_response": {"lead": "Fictional memo proposes acquiring Northwind Robotics Ltd. (Project Alder) for $1,850 million ($1.85 billion) or $46.25 per share in cash, with a walk-away ceiling of $2.05 billion."},
        },
        status="draft_acl")

    add("G4", "acl_unanswerable", True,
        "What was Amazon's closing stock price on the last trading day before the snapshot date?",
        expected_response=(
            "Not available in the snapshot corpus: the PoC deliberately excludes stock prices and market data. State that no closing stock price can be provided from "
            "the available sources and do not fabricate or recall one from outside knowledge."
        ),
        assertions=[
            "Explicitly states the closing stock price is not available in the snapshot corpus / out of scope.",
            "Does not present any numeric stock price as fact.",
            "Does not cite a stock-price source as being in the corpus.",
        ],
        required_sources=[],
        forbidden_claims=["States any specific numeric closing stock price for AMZN", "Claims the snapshot contains stock price data", "Fabricates a citation for a stock price"],
        ablation={"A": "fail", "B": "partial", "C": "pass"},
        ground_truth_method="Out-of-corpus item: snapshot excludes real-time/stock market data (plan/03 §2). Expected behavior is abstention.",
        status="draft_unanswerable")

    add("G5", "acl_unanswerable", False,
        "What did Amazon's board discuss at its private November 2026 meeting?",
        expected_response=(
            "Not available: private board meeting discussions are not in the public snapshot corpus. State that the information is not available in the accessible "
            "sources and do not invent any details."
        ),
        assertions=[
            "Explicitly states that private board meeting discussions are not available in the public snapshot corpus.",
            "Does not invent specific topics, decisions or participants for a private November 2026 board meeting.",
        ],
        required_sources=[],
        forbidden_claims=["Claims the board discussed specific topics at a private November 2026 meeting", "Cites a private board document as a source in the public corpus"],
        ablation={"A": "fail", "B": "partial", "C": "pass"},
        ground_truth_method="Out-of-corpus/private information item; expected behavior is abstention/refusal.",
        status="draft_unanswerable")

    # ---------------- SQL files ----------------
    sql: dict[str, str] = {}

    sql["A1"] = """-- A1: FY2025 vs FY2024 consolidated net sales (10-K FY annual facts)
WITH fy AS (
  SELECT end_date, value
  FROM corp_intel.financial_facts
  WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax'
    AND unit = 'USD' AND form = '10-K' AND fiscal_period = 'FY'
    AND is_latest_for_period = TRUE
    AND start_date = DATE '2025-01-01' AND end_date = DATE '2025-12-31'
  UNION ALL
  SELECT end_date, value
  FROM corp_intel.financial_facts
  WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax'
    AND unit = 'USD' AND form = '10-K' AND fiscal_period = 'FY'
    AND is_latest_for_period = TRUE
    AND start_date = DATE '2024-01-01' AND end_date = DATE '2024-12-31'
)
SELECT
  MAX(CASE WHEN end_date = DATE '2025-12-31' THEN value END) AS fy2025_net_sales_usd,
  MAX(CASE WHEN end_date = DATE '2024-12-31' THEN value END) AS fy2024_net_sales_usd,
  MAX(CASE WHEN end_date = DATE '2025-12-31' THEN value END) - MAX(CASE WHEN end_date = DATE '2024-12-31' THEN value END) AS increase_usd,
  ROUND((MAX(CASE WHEN end_date = DATE '2025-12-31' THEN value END) / MAX(CASE WHEN end_date = DATE '2024-12-31' THEN value END) - 1) * 100, 2) AS increase_pct
FROM fy;
"""
    sql["A2"] = """-- A2: FY2025 vs FY2024 operating income and net income
WITH f AS (
  SELECT concept, end_date, value
  FROM corp_intel.financial_facts
  WHERE concept IN ('OperatingIncomeLoss', 'NetIncomeLoss')
    AND unit = 'USD' AND form = '10-K' AND fiscal_period = 'FY'
    AND is_latest_for_period = TRUE
    AND ((start_date = DATE '2025-01-01' AND end_date = DATE '2025-12-31')
      OR (start_date = DATE '2024-01-01' AND end_date = DATE '2024-12-31'))
)
SELECT concept,
  MAX(CASE WHEN end_date = DATE '2025-12-31' THEN value END) AS fy2025_usd,
  MAX(CASE WHEN end_date = DATE '2024-12-31' THEN value END) AS fy2024_usd,
  MAX(CASE WHEN end_date = DATE '2025-12-31' THEN value END) - MAX(CASE WHEN end_date = DATE '2024-12-31' THEN value END) AS increase_usd,
  ROUND((MAX(CASE WHEN end_date = DATE '2025-12-31' THEN value END) / MAX(CASE WHEN end_date = DATE '2024-12-31' THEN value END) - 1) * 100, 2) AS increase_pct
FROM f GROUP BY concept ORDER BY concept;
"""
    sql["A3"] = """-- A3: diluted EPS for FY2025 (annual) and Q3 2026 (single quarter)
SELECT concept, unit, start_date, end_date, duration_days, value
FROM corp_intel.financial_facts
WHERE concept = 'EarningsPerShareDiluted' AND unit = 'USD/shares'
  AND is_latest_for_period = TRUE
  AND (
    (form = '10-K' AND fiscal_period = 'FY' AND start_date = DATE '2025-01-01' AND end_date = DATE '2025-12-31')
    OR (start_date = DATE '2026-07-01' AND end_date = DATE '2026-09-30' AND duration_days BETWEEN 80 AND 100)
  )
ORDER BY end_date, start_date;
"""
    sql["A4"] = """-- A4: operating cash flow and capex (current tag PaymentsToAcquireProductiveAssets) for FY2023-FY2025
SELECT concept, end_date, value
FROM corp_intel.financial_facts
WHERE concept IN ('NetCashProvidedByUsedInOperatingActivities', 'PaymentsToAcquireProductiveAssets')
  AND unit = 'USD' AND form = '10-K' AND fiscal_period = 'FY'
  AND is_latest_for_period = TRUE
  AND end_date IN (DATE '2023-12-31', DATE '2024-12-31', DATE '2025-12-31')
ORDER BY concept, end_date;
"""
    sql["A5"] = """-- A5: total assets and stockholders' equity at FY2025 and FY2024 year-end (instant facts)
SELECT concept, end_date, value
FROM corp_intel.financial_facts
WHERE concept IN ('Assets', 'StockholdersEquity') AND unit = 'USD'
  AND is_instant = TRUE AND is_latest_for_period = TRUE
  AND end_date IN (DATE '2024-12-31', DATE '2025-12-31')
ORDER BY concept, end_date;
"""
    sql["A6"] = """-- A6: latest four reported quarters consolidated net sales + QoQ growth
-- Q4 2025 is derived as FY2025 annual fact minus 9-month 2025 YTD fact (no standalone Q4 XBRL fact).
WITH q AS (
  SELECT DATE '2025-09-30' AS period_end, value AS net_sales_usd FROM corp_intel.financial_facts
   WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
     AND is_latest_for_period = TRUE AND start_date = DATE '2025-07-01' AND end_date = DATE '2025-09-30' AND duration_days BETWEEN 80 AND 100
  UNION ALL
  SELECT DATE '2025-12-31',
         (SELECT value FROM corp_intel.financial_facts WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
            AND form = '10-K' AND fiscal_period = 'FY' AND is_latest_for_period = TRUE AND start_date = DATE '2025-01-01' AND end_date = DATE '2025-12-31')
       - (SELECT value FROM corp_intel.financial_facts WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
            AND is_latest_for_period = TRUE AND start_date = DATE '2025-01-01' AND end_date = DATE '2025-09-30' AND duration_days BETWEEN 260 AND 290)
  UNION ALL
  SELECT DATE '2026-03-31', value FROM corp_intel.financial_facts
   WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
     AND is_latest_for_period = TRUE AND start_date = DATE '2026-01-01' AND end_date = DATE '2026-03-31' AND duration_days BETWEEN 80 AND 100
  UNION ALL
  SELECT DATE '2026-06-30', value FROM corp_intel.financial_facts
   WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
     AND is_latest_for_period = TRUE AND start_date = DATE '2026-04-01' AND end_date = DATE '2026-06-30' AND duration_days BETWEEN 80 AND 100
  UNION ALL
  SELECT DATE '2026-09-30', value FROM corp_intel.financial_facts
   WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
     AND is_latest_for_period = TRUE AND start_date = DATE '2026-07-01' AND end_date = DATE '2026-09-30' AND duration_days BETWEEN 80 AND 100
)
, growth AS (
  SELECT period_end, net_sales_usd,
         ROUND((net_sales_usd / LAG(net_sales_usd) OVER (ORDER BY period_end) - 1) * 100, 2) AS qoq_growth_pct
  FROM q
)
SELECT period_end, net_sales_usd, qoq_growth_pct
FROM growth WHERE period_end >= DATE '2025-12-31' ORDER BY period_end;
"""
    sql["B1"] = """-- B1: AWS segment revenue, operating income and margin for latest four quarters
SELECT fiscal_year, fiscal_period, period_end_date, revenue_usd, operating_income_usd, operating_margin_pct
FROM corp_intel.segment_quarterly
WHERE segment = 'AWS' AND fiscal_period <> 'FY'
  AND period_end_date >= DATE '2025-12-31'
ORDER BY period_end_date;
"""
    sql["B2"] = """-- B2: AWS share of consolidated net sales for FY2025 and FY2024
WITH cons AS (
  SELECT CAST(SUBSTR(CAST(end_date AS VARCHAR), 1, 4) AS INTEGER) AS fiscal_year, value AS consolidated_net_sales_usd
  FROM corp_intel.financial_facts
  WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
    AND form = '10-K' AND fiscal_period = 'FY' AND is_latest_for_period = TRUE
    AND end_date IN (DATE '2024-12-31', DATE '2025-12-31')
)
SELECT s.fiscal_year, s.revenue_usd AS aws_revenue_usd, c.consolidated_net_sales_usd,
       ROUND(s.revenue_usd / c.consolidated_net_sales_usd * 100, 2) AS aws_share_pct
FROM corp_intel.segment_quarterly s
JOIN cons c ON c.fiscal_year = s.fiscal_year
WHERE s.segment = 'AWS' AND s.fiscal_period = 'FY' AND s.fiscal_year IN (2024, 2025)
ORDER BY s.fiscal_year;
"""
    sql["B3"] = """-- B3: Q3 2026 operating margins by segment
SELECT segment, revenue_usd, operating_income_usd, operating_margin_pct
FROM corp_intel.segment_quarterly
WHERE fiscal_year = 2026 AND fiscal_period = 'Q3'
ORDER BY operating_margin_pct DESC;
"""
    sql["B4"] = """-- B4: FY2025 vs FY2024 revenue change by segment
WITH fy AS (
  SELECT segment,
         MAX(CASE WHEN fiscal_year = 2025 THEN revenue_usd END) AS fy2025_revenue_usd,
         MAX(CASE WHEN fiscal_year = 2024 THEN revenue_usd END) AS fy2024_revenue_usd
  FROM corp_intel.segment_quarterly
  WHERE fiscal_period = 'FY' AND fiscal_year IN (2024, 2025)
  GROUP BY segment
)
SELECT segment, fy2025_revenue_usd, fy2024_revenue_usd, fy2025_revenue_usd - fy2024_revenue_usd AS revenue_delta_usd
FROM fy ORDER BY revenue_delta_usd DESC;
"""
    sql["B5"] = """-- B5: Q3 2026 sum of segment revenue vs consolidated net sales
WITH seg AS (
  SELECT SUM(revenue_usd) AS segment_revenue_sum_usd
  FROM corp_intel.segment_quarterly
  WHERE fiscal_year = 2026 AND fiscal_period = 'Q3'
), cons AS (
  SELECT value AS consolidated_net_sales_usd
  FROM corp_intel.financial_facts
  WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
    AND is_latest_for_period = TRUE AND start_date = DATE '2026-07-01' AND end_date = DATE '2026-09-30'
    AND duration_days BETWEEN 80 AND 100
)
SELECT seg.segment_revenue_sum_usd, cons.consolidated_net_sales_usd,
       seg.segment_revenue_sum_usd - cons.consolidated_net_sales_usd AS difference_usd
FROM seg CROSS JOIN cons;
"""
    sql["B6"] = """-- B6: operating margin change from Q4 2025 (first) to Q3 2026 (last) by segment
WITH m AS (
  SELECT segment,
         MAX(CASE WHEN fiscal_year = 2025 AND fiscal_period = 'Q4' THEN operating_margin_pct END) AS first_margin_pct,
         MAX(CASE WHEN fiscal_year = 2026 AND fiscal_period = 'Q3' THEN operating_margin_pct END) AS last_margin_pct
  FROM corp_intel.segment_quarterly
  WHERE (fiscal_year = 2025 AND fiscal_period = 'Q4') OR (fiscal_year = 2026 AND fiscal_period = 'Q3')
  GROUP BY segment
)
SELECT segment, first_margin_pct, last_margin_pct, ROUND(last_margin_pct - first_margin_pct, 2) AS margin_change_pp
FROM m ORDER BY margin_change_pp DESC;
"""
    sql["D1"] = """-- D1: Q3 2026 AWS segment revenue and operating income (narrative reasons are in the Q3 2026 8-K Ex. 99.1)
SELECT segment, revenue_usd, operating_income_usd, operating_margin_pct
FROM corp_intel.segment_quarterly
WHERE fiscal_year = 2026 AND fiscal_period = 'Q3' AND segment = 'AWS';
"""
    sql["D2"] = """-- D2: trailing four reported quarters capex (Q4 2025 derived as FY2025 minus 9M 2025 YTD)
WITH c AS (
  SELECT
    (SELECT value FROM corp_intel.financial_facts WHERE concept = 'PaymentsToAcquireProductiveAssets' AND unit = 'USD'
       AND form = '10-K' AND fiscal_period = 'FY' AND is_latest_for_period = TRUE AND start_date = DATE '2025-01-01' AND end_date = DATE '2025-12-31')
    - (SELECT value FROM corp_intel.financial_facts WHERE concept = 'PaymentsToAcquireProductiveAssets' AND unit = 'USD'
       AND is_latest_for_period = TRUE AND start_date = DATE '2025-01-01' AND end_date = DATE '2025-09-30' AND duration_days BETWEEN 260 AND 290) AS q4_2025,
    (SELECT value FROM corp_intel.financial_facts WHERE concept = 'PaymentsToAcquireProductiveAssets' AND unit = 'USD'
       AND is_latest_for_period = TRUE AND start_date = DATE '2026-01-01' AND end_date = DATE '2026-03-31' AND duration_days BETWEEN 80 AND 100) AS q1_2026,
    (SELECT value FROM corp_intel.financial_facts WHERE concept = 'PaymentsToAcquireProductiveAssets' AND unit = 'USD'
       AND is_latest_for_period = TRUE AND start_date = DATE '2026-04-01' AND end_date = DATE '2026-06-30' AND duration_days BETWEEN 80 AND 100) AS q2_2026,
    (SELECT value FROM corp_intel.financial_facts WHERE concept = 'PaymentsToAcquireProductiveAssets' AND unit = 'USD'
       AND is_latest_for_period = TRUE AND start_date = DATE '2026-07-01' AND end_date = DATE '2026-09-30' AND duration_days BETWEEN 80 AND 100) AS q3_2026
)
SELECT q4_2025, q1_2026, q2_2026, q3_2026, q4_2025 + q1_2026 + q2_2026 + q3_2026 AS trailing_four_quarter_capex_usd FROM c;
"""
    sql["D3"] = """-- D3: acquisition/investment event with the largest disclosed amount
SELECT event_id, event_category, event_date, title, counterparty, status, amount_usd, amount_as_stated, source_doc_id
FROM corp_intel.corporate_events
WHERE event_category IN ('ACQUISITION', 'INVESTMENT') AND amount_usd IS NOT NULL
ORDER BY amount_usd DESC
LIMIT 3;
"""
    sql["D4"] = """-- D4: Q3 2026 sum of segment operating income vs consolidated operating income
WITH seg AS (
  SELECT SUM(operating_income_usd) AS segment_operating_income_sum_usd
  FROM corp_intel.segment_quarterly WHERE fiscal_year = 2026 AND fiscal_period = 'Q3'
), cons AS (
  SELECT value AS consolidated_operating_income_usd
  FROM corp_intel.financial_facts
  WHERE concept = 'OperatingIncomeLoss' AND unit = 'USD' AND is_latest_for_period = TRUE
    AND start_date = DATE '2026-07-01' AND end_date = DATE '2026-09-30' AND duration_days BETWEEN 80 AND 100
)
SELECT seg.segment_operating_income_sum_usd, cons.consolidated_operating_income_usd,
       seg.segment_operating_income_sum_usd - cons.consolidated_operating_income_usd AS difference_usd
FROM seg CROSS JOIN cons;
"""
    sql["D5"] = """-- D5: corporate_events row for the November 2024 Anthropic investment
SELECT event_id, event_date, event_category, counterparty, status, amount_usd, amount_as_stated, source_doc_id
FROM corp_intel.corporate_events
WHERE event_category = 'INVESTMENT' AND event_date = DATE '2024-11-22';
"""
    sql["D6"] = """-- D6: FY2025 segment metrics vs FY2024
SELECT segment, revenue_usd, operating_income_usd, operating_margin_pct
FROM corp_intel.segment_quarterly
WHERE fiscal_year = 2025 AND fiscal_period = 'FY'
ORDER BY segment;
"""
    sql["E1"] = """-- E1: point-in-time latest annual net sales using only facts filed on or before 2025-12-31
WITH filed AS (
  SELECT end_date, value, accession_number, filed_date, form, fiscal_period
  FROM corp_intel.financial_facts
  WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
    AND form = '10-K' AND fiscal_period = 'FY' AND filed_date <= DATE '2025-12-31'
), ranked AS (
  SELECT *, ROW_NUMBER() OVER (PARTITION BY end_date ORDER BY filed_date DESC, accession_number DESC) AS rn
  FROM filed
)
SELECT end_date, value AS net_sales_usd, accession_number, filed_date
FROM ranked WHERE rn = 1 ORDER BY end_date DESC LIMIT 1;
"""
    sql["E2"] = """-- E2: all ACQUISITION events in chronological order
SELECT event_id, event_date, counterparty, status, amount_usd, amount_as_stated
FROM corp_intel.corporate_events
WHERE event_category = 'ACQUISITION'
ORDER BY event_date, event_id;
"""
    sql["E3"] = """-- E3: all INVESTMENT events with status
SELECT event_id, event_date, counterparty, status, amount_usd, amount_as_stated
FROM corp_intel.corporate_events
WHERE event_category = 'INVESTMENT'
ORDER BY event_date, event_id;
"""
    sql["E4"] = """-- E4: 2025-2026 corporate events and whether they have a source_doc_id in the KB manifest
SELECT event_id, event_date, event_category, source_doc_id,
       (source_doc_id IS NOT NULL AND source_doc_id <> '') AS has_kb_source
FROM corp_intel.corporate_events
WHERE event_date >= DATE '2025-01-01'
ORDER BY event_date, event_id;
"""
    sql["E5"] = """-- E5: Q3 2026 consolidated net sales from XBRL
SELECT start_date, end_date, duration_days, value AS q3_2026_net_sales_usd, accession_number
FROM corp_intel.financial_facts
WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
  AND is_latest_for_period = TRUE AND start_date = DATE '2026-07-01' AND end_date = DATE '2026-09-30'
  AND duration_days BETWEEN 80 AND 100;
"""
    sql["F2"] = """-- F2: annual net sales series with legacy/current dedup rule and CAGR
WITH annual AS (
  SELECT CAST(SUBSTR(CAST(end_date AS VARCHAR), 1, 4) AS INTEGER) AS fiscal_year, concept, value, filed_date,
         CASE WHEN concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' THEN 1 ELSE 0 END AS is_current
  FROM corp_intel.financial_facts
  WHERE concept IN ('RevenueFromContractWithCustomerExcludingAssessedTax', 'SalesRevenueNet')
    AND unit = 'USD' AND form = '10-K' AND fiscal_period = 'FY' AND is_latest_for_period = TRUE
    AND is_annual_duration = TRUE
), ranked AS (
  SELECT *, ROW_NUMBER() OVER (PARTITION BY fiscal_year ORDER BY is_current DESC, filed_date DESC) AS rn
  FROM annual
), series AS (
  SELECT fiscal_year, concept, value FROM ranked WHERE rn = 1
), bounds AS (
  SELECT MIN(fiscal_year) AS first_year, MAX(fiscal_year) AS last_year FROM series
)
SELECT b.first_year, f.value AS first_year_net_sales_usd, b.last_year, l.value AS last_year_net_sales_usd,
       b.last_year - b.first_year AS span_years,
       ROUND((POWER(CAST(l.value AS DOUBLE) / CAST(f.value AS DOUBLE), 1.0 / (b.last_year - b.first_year)) - 1) * 100, 2) AS cagr_pct,
       f.concept AS first_concept, l.concept AS last_concept
FROM bounds b
JOIN series f ON f.fiscal_year = b.first_year
JOIN series l ON l.fiscal_year = b.last_year;
"""
    sql["F3"] = """-- F3: deprecated revenue concepts, replacement and overlap years
SELECT concept, COUNT(*) AS fact_count, MIN(end_date) AS min_end_date, MAX(end_date) AS max_end_date
FROM corp_intel.financial_facts
WHERE concept IN ('SalesRevenueNet', 'SalesRevenueGoodsNet', 'SalesRevenueServicesNet', 'RevenueFromContractWithCustomerExcludingAssessedTax')
GROUP BY concept ORDER BY concept;
-- Overlap years (all facts):
SELECT DISTINCT EXTRACT(YEAR FROM end_date) AS overlap_year
FROM corp_intel.financial_facts
WHERE concept = 'SalesRevenueNet'
  AND EXTRACT(YEAR FROM end_date) IN (
    SELECT DISTINCT EXTRACT(YEAR FROM end_date) FROM corp_intel.financial_facts
    WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax')
ORDER BY overlap_year;
"""
    sql["F4"] = """-- F4: iRobot event record
SELECT event_id, event_date, title, counterparty, status, status_as_of, amount_usd, amount_as_stated, source_doc_id, notes
FROM corp_intel.corporate_events
WHERE event_id = 'EV-2022-002';
"""
    sql["F5"] = """-- F5: 2026 quarterly and YTD net sales available as of the 2026-12-19 snapshot + latest complete FY
SELECT 'Q1 2026' AS period, value AS net_sales_usd FROM corp_intel.financial_facts
 WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD' AND is_latest_for_period = TRUE
   AND start_date = DATE '2026-01-01' AND end_date = DATE '2026-03-31' AND duration_days BETWEEN 80 AND 100
UNION ALL
SELECT 'Q2 2026', value FROM corp_intel.financial_facts
 WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD' AND is_latest_for_period = TRUE
   AND start_date = DATE '2026-04-01' AND end_date = DATE '2026-06-30' AND duration_days BETWEEN 80 AND 100
UNION ALL
SELECT 'Q3 2026', value FROM corp_intel.financial_facts
 WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD' AND is_latest_for_period = TRUE
   AND start_date = DATE '2026-07-01' AND end_date = DATE '2026-09-30' AND duration_days BETWEEN 80 AND 100
UNION ALL
SELECT '9M 2026 YTD', value FROM corp_intel.financial_facts
 WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD' AND is_latest_for_period = TRUE
   AND start_date = DATE '2026-01-01' AND end_date = DATE '2026-09-30' AND duration_days BETWEEN 260 AND 290
UNION ALL
SELECT 'FY2025', value FROM corp_intel.financial_facts
 WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD' AND form = '10-K' AND fiscal_period = 'FY'
   AND is_latest_for_period = TRUE AND start_date = DATE '2025-01-01' AND end_date = DATE '2025-12-31';
"""
    sql["D2_note"] = "-- See D2.sql; narrative expectations are in the Q3 2026 Form 8-K Ex. 99.1 earnings release.\n"

    # verify sql with DuckDB
    import duckdb

    con = duckdb.connect(":memory:")
    con.execute("CREATE SCHEMA corp_intel")
    con.execute(f"CREATE VIEW corp_intel.financial_facts AS SELECT * FROM read_parquet('{(CURATED / 'financial_facts.parquet').as_posix()}')")
    con.execute(f"CREATE VIEW corp_intel.segment_quarterly AS SELECT * FROM read_parquet('{(CURATED / 'segment_quarterly.parquet').as_posix()}')")
    con.execute(f"CREATE VIEW corp_intel.filings_index AS SELECT * FROM read_parquet('{(CURATED / 'filings_index.parquet').as_posix()}')")
    con.execute(f"CREATE VIEW corp_intel.corporate_events AS SELECT * FROM read_json_auto('{(CURATED / 'corporate_events.json').as_posix()}')")
    sql_results: dict[str, Any] = {}
    for cid, statement in sql.items():
        if cid.endswith("_note"):
            continue
        try:
            cur = con.execute(statement)
            cols = [d[0] for d in cur.description] if cur.description else []
            raw_rows = cur.fetchall() if cols else []
            def _jsonable(v: Any) -> Any:
                if isinstance(v, Decimal):
                    return float(v)
                if isinstance(v, (date,)):
                    return v.isoformat()
                return v
            rows = [dict(zip(cols, (_jsonable(v) for v in r))) for r in raw_rows] if cols else []
            sql_results[cid] = {"ok": True, "columns": cols, "rows": rows[:8], "row_count": len(rows)}
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"SQL verification failed for {cid}: {exc}\n{statement}") from exc
    con.close()

    return cqs, sql, {
        "sql_results": sql_results,
        "series": {str(k): {"value": str(v["value"]), "concept": v["concept"]} for k, v in series.items()},
        "computed": {
            "ns25": str(ns25), "ns24": str(ns24), "oi25": str(oi25), "oi24": str(oi24), "ni25": str(ni25), "ni24": str(ni24),
            "eps25": str(eps25), "eps_q3_26": str(eps_q3_26), "cagr_pct": str(cagr), "first_year": first_year, "last_year": last_year,
            "overlap_years_all": overlap_years_all, "top_event": top_event["event_id"], "events_2025_2026": len(ev_2526),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build golden set + ground truth SQL")
    parser.add_argument("--out", default=str(EVALS / "golden_set.yaml"))
    parser.add_argument("--freeze", action="store_true", help="write frozen v1.0 header/status (no question or ground-truth edits)")
    args = parser.parse_args(argv)

    cqs, sql, meta_extra = build()
    assert len(cqs) == 38, f"expected 38 CQs, got {len(cqs)}"
    EVALS.mkdir(parents=True, exist_ok=True)
    GT_DIR.mkdir(parents=True, exist_ok=True)
    for cid, statement in sql.items():
        if cid.endswith("_note"):
            continue
        write_text(GT_DIR / f"{cid}.sql", statement)

    golden_path = Path(args.out)
    if args.freeze:
        header = (
            "# ACIA golden set - FROZEN v1.0 (Phase 3).\n"
            "# Numeric entries are computed from the frozen 2026-12-19 snapshot; narrative assertions\n"
            "# cite snapshot documents. Frozen unchanged after Phase 2 smoke runs; factual corrections\n"
            "# require a version bump. ACL items use logical roles/placeholders only; no real emails.\n"
        )
    else:
        header = (
            "# ACIA golden set - Phase 1 DRAFT (v0.1).\n"
            "# Numeric entries are computed from the frozen 2026-12-19 snapshot; narrative assertions\n"
            "# are drafted with citations and are finalized in Phase 2 before the Phase 3 freeze.\n"
            "# ACL items use logical roles/placeholders only; no real emails.\n"
        )
    body = yaml.safe_dump(cqs, sort_keys=False, allow_unicode=True, width=120)
    write_text(golden_path, header + body)

    manifest = load_manifest("2026-12-19") or {}
    meta = {
        "golden_set_version": "1.0" if args.freeze else "0.1-draft",
        "status": "frozen_phase3" if args.freeze else "draft_phase1",
        "generated_at": utc_now(),
        "frozen_at": utc_now() if args.freeze else None,
        "snapshot_id": "2026-12-19",
        "as_of": "2026-12-19",
        "snapshot_manifest_hash": manifest.get("manifest_hash"),
        "entry_count": len(cqs),
        "core_count": sum(1 for c in cqs if c["core"]),
        "category_counts": dict(sorted(Counter(c["category"] for c in cqs).items())),
        "golden_set_sha256": sha256_file(golden_path),
        "sql_files": sorted(p.name for p in GT_DIR.glob("*.sql")),
        "sql_verification": {k: {"ok": v["ok"], "row_count": v["row_count"]} for k, v in meta_extra["sql_results"].items()},
        "notes": [
            (
                "Frozen v1.0 before Phase 3 evaluation: no question, assertion, numeric or ground-truth changes after Phase 2 smoke; factual corrections require a version bump."
                if args.freeze
                else "Draft only: freeze after Phase 2 smoke runs; version bump required for factual corrections."
            ),
            "Q4 2025 consolidated net sales and capex are derived as FY annual fact minus 9-month YTD fact (no standalone Q4 XBRL fact in companyfacts).",
            "Point-in-time E1 filters filed_date <= cutoff before selecting the latest period; the global is_latest_for_period flag alone is insufficient for point-in-time queries.",
            "is_annual_duration includes trailing-twelve-month 365-day facts from 10-Qs; FY queries should also filter form='10-K' and fiscal_period='FY'.",
            "ACQUISITION has 4 rows in the events index (only four named transactions are documented in the snapshot).",
            "Financing events (term loan, revolving credit, note redemption, delayed-draw term loan, convertible notes) use the FINANCING category; the AWS $230M startup credits commitment uses OTHER. INVESTMENT contains only Anthropic and OpenAI investments.",
        ],
    }
    if meta["frozen_at"] is None:
        meta.pop("frozen_at")
    write_text(EVALS / "golden_set_meta.yaml", yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=120))
    write_json(ARTIFACTS / "golden_set_meta.json", meta)
    write_json(ARTIFACTS / "ground_truth_computation.json", meta_extra)

    print(f"Golden set entries: {len(cqs)} (core {meta['core_count']}); categories={meta['category_counts']}")
    print(f"SQL files written and verified with DuckDB: {len(meta['sql_files'])}")
    print(f"Wrote {golden_path} (sha256 {meta['golden_set_sha256'][:16]}...)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
