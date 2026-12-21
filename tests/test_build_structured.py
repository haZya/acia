import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from build_structured import (
    FILINGS_SCHEMA,
    build_corporate_events,
    build_filings_index,
    build_financial_facts,
    reconcile_segments,
    segment_table,
)


def _concepts():
    return {
        "allowed_units": ["USD", "USD/shares", "shares"],
        "annual_duration_min_days": 300,
        "roles": {
            "net_sales": {
                "candidates": ["RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"],
                "legacy_tags": ["SalesRevenueNet"],
            },
            "operating_income": {"candidates": ["OperatingIncomeLoss"]},
        },
    }


def _companyfacts():
    def fact(start, end, val, accn, form="10-K", fy=2025, fp="FY", filed="2026-02-06", frame=None):
        return {
            "start": start,
            "end": end,
            "val": val,
            "accn": accn,
            "fy": fy,
            "fp": fp,
            "form": form,
            "filed": filed,
            "frame": frame,
        }

    return {
        "facts": {
            "us-gaap": {
                "RevenueFromContractWithCustomerExcludingAssessedTax": {
                    "label": "Revenue",
                    "units": {
                        "USD": [
                            fact("2024-01-01", "2024-12-31", 637_959_000_000, "0001018724-25-000004", filed="2025-02-07", fy=2024),
                            fact("2024-01-01", "2024-12-31", 637_959_000_000, "0001018724-26-000004", filed="2026-02-06", fy=2024),
                            fact("2025-01-01", "2025-12-31", 716_924_000_000, "0001018724-26-000004"),
                            fact("2016-01-01", "2016-12-31", 135_987_000_000, "0001018724-19-000004", fy=2016, filed="2019-02-01"),
                            fact("2025-01-01", "2025-09-30", 503_538_000_000, "0001018724-25-000121", form="10-Q", fy=2025, fp="Q3", filed="2025-10-30"),
                            fact("2026-07-01", "2026-09-30", 201_944_000_000, "0001018724-26-000040", form="10-Q", fy=2026, fp="Q3", filed="2026-10-30"),
                            fact("2025-10-01", "2026-09-30", 743_000_000_000, "0001018724-26-000040", form="10-Q", fy=2026, fp="Q3", filed="2026-10-30"),
                            fact("2025-01-01", "2025-12-31", 1, "0001104659-26-041026", form="DEF 14A", fy=2025, fp=None, filed="2026-04-09"),
                        ],
                        "EUR": [fact("2025-01-01", "2025-12-31", 5, "x")],
                    },
                },
                "SalesRevenueNet": {
                    "label": "Revenue, Net (Deprecated)",
                    "units": {
                        "USD": [
                            fact("2007-01-01", "2007-12-31", 14835000000, "0001193125-10-016098", fy=2007, filed="2010-01-29"),
                            fact("2016-01-01", "2016-12-31", 135_987_000_000, "0001018724-19-000004", fy=2016, filed="2019-02-01"),
                        ]
                    },
                },
                "OperatingIncomeLoss": {
                    "label": "Operating Income",
                    "units": {"USD": [fact("2025-01-01", "2025-12-31", 79975000000, "0001018724-26-000004")]},
                },
            }
        }
    }


def test_financial_facts_transform_dedup_latest_forms_units():
    rows, report = build_financial_facts(_companyfacts(), _concepts(), "0001018724")
    assert report["unique_concepts_selected"] == 3
    assert all(r["is_core_concept"] for r in rows)
    assert len({r["fact_key"] for r in rows}) == len(rows)
    # DEF 14A excluded, EUR unit skipped
    assert {r["form"] for r in rows} <= {"10-K", "10-Q"}
    assert {r["unit"] for r in rows} == {"USD"}
    assert report["skipped_forms"] == {"DEF 14A": 1}
    # latest flag exactly one per period group; later filing wins for FY2024 duplicate
    groups = {}
    for r in rows:
        groups.setdefault((r["concept"], r["unit"], r["start_date"], r["end_date"]), []).append(r)
    for group in groups.values():
        latest = [r for r in group if r["is_latest_for_period"]]
        assert len(latest) == 1
        assert latest[0]["filed_date"] == max(r["filed_date"] for r in group)
    fy24 = [r for r in groups[("RevenueFromContractWithCustomerExcludingAssessedTax", "USD", date(2024, 1, 1), date(2024, 12, 31))] if r["is_latest_for_period"]]
    assert fy24[0]["accession_number"] == "0001018724-26-000004"
    # TTM 365-day fact from 10-Q is kept and flagged is_annual_duration (documented nuance)
    ttm = [r for r in rows if r["start_date"] == date(2025, 10, 1) and r["end_date"] == date(2026, 9, 30)][0]
    assert ttm["is_annual_duration"] is True and ttm["form"] == "10-Q"
    # overlap years
    assert report["legacy_current_overlap_years"]["net_sales"] == [2016]
    assert report["legacy_current_overlap_years_all_facts"]["net_sales"] == [2016]


def test_unresolved_concept_role_raises():
    cfg = _concepts()
    cfg["roles"]["missing_role"] = {"candidates": ["NotARealTag"]}
    with pytest.raises(ValueError, match="missing_role"):
        build_financial_facts(_companyfacts(), cfg, "0001018724")


def test_filings_index_filters_and_urls():
    sub = {
        "filings": {
            "recent": {
                "accessionNumber": ["a-1", "a-2", "a-3", "a-4"],
                "form": ["10-K", "10-Q", "4", "8-K"],
                "filingDate": ["2024-02-02", "2026-10-30", "2026-10-01", "2022-01-01"],
                "reportDate": ["2023-12-31", "2026-09-30", "", "2021-12-31"],
                "primaryDocument": ["k.htm", "q.htm", "f.xml", "old.htm"],
                "items": ["", "", "", "2.02"],
                "isXBRL": [1, 1, 1, 1],
                "isInlineXBRL": [1, 1, 0, 1],
            }
        }
    }
    cfg = {
        "snapshot_id": "2026-12-19",
        "as_of_date": "2026-12-19",
        "sec": {
            "archives_base": "https://www.sec.gov/Archives/edgar/data/1018724",
            "filings_index_forms": ["10-K", "10-Q", "8-K", "DEF 14A"],
            "filings_index_since": "2023-01-01",
        },
    }
    rows = build_filings_index(sub, cfg)
    assert [r["accession_number"] for r in rows] == ["a-2", "a-1"]
    assert rows[0]["primary_doc_url"] == "https://www.sec.gov/Archives/edgar/data/1018724/a2/q.htm"
    assert rows[1]["report_date"] == date(2023, 12, 31)


def test_segment_reconciliation_and_errors():
    fin_rows = [
        {"concept": "RevenueFromContractWithCustomerExcludingAssessedTax", "unit": "USD", "form": "10-K", "end_date": date(2025, 12, 31),
         "start_date": date(2025, 1, 1), "duration_days": 365, "is_latest_for_period": True, "value": Decimal("716_924_000_000")},
        {"concept": "RevenueFromContractWithCustomerExcludingAssessedTax", "unit": "USD", "form": "10-Q", "end_date": date(2025, 9, 30),
         "start_date": date(2025, 1, 1), "duration_days": 273, "is_latest_for_period": True, "value": Decimal("503_538_000_000")},
        {"concept": "OperatingIncomeLoss", "unit": "USD", "form": "10-K", "end_date": date(2025, 12, 31),
         "start_date": date(2025, 1, 1), "duration_days": 365, "is_latest_for_period": True, "value": Decimal("79975000000")},
        {"concept": "OperatingIncomeLoss", "unit": "USD", "form": "10-Q", "end_date": date(2025, 9, 30),
         "start_date": date(2025, 1, 1), "duration_days": 273, "is_latest_for_period": True, "value": Decimal("54998000000")},
    ]
    # FY2025 segment rows (millions -> USD) matching 716,924 / 79,975
    seg_rows = [
        {"fiscal_year": 2025, "fiscal_period": "FY", "period_end_date": date(2025, 12, 31), "segment": "North America",
         "revenue_usd": 426_305_000_000, "operating_income_usd": 29619000000, "operating_margin_pct": Decimal("6.95"),
         "source_accession": "0001018724-26-000002", "source_url": "https://example.org/x", "source_kind": "8-K_EX99_1", "verified_by": "test", "notes": ""},
        {"fiscal_year": 2025, "fiscal_period": "FY", "period_end_date": date(2025, 12, 31), "segment": "International",
         "revenue_usd": 161_894_000_000, "operating_income_usd": 4750000000, "operating_margin_pct": Decimal("2.93"),
         "source_accession": "0001018724-26-000002", "source_url": "https://example.org/x", "source_kind": "8-K_EX99_1", "verified_by": "test", "notes": ""},
        {"fiscal_year": 2025, "fiscal_period": "FY", "period_end_date": date(2025, 12, 31), "segment": "AWS",
         "revenue_usd": 128_725_000_000, "operating_income_usd": 45606000000, "operating_margin_pct": Decimal("35.43"),
         "source_accession": "0001018724-26-000002", "source_url": "https://example.org/x", "source_kind": "8-K_EX99_1", "verified_by": "test", "notes": ""},
        # Q4 2025 derived: 716,924 - 503,538 = 213,386; OI 79,975 - 54,998 = 24,977
        {"fiscal_year": 2025, "fiscal_period": "Q4", "period_end_date": date(2025, 12, 31), "segment": "North America",
         "revenue_usd": 127_083_000_000, "operating_income_usd": 11472000000, "operating_margin_pct": Decimal("9.03"),
         "source_accession": "0001018724-26-000002", "source_url": "https://example.org/x", "source_kind": "8-K_EX99_1", "verified_by": "test", "notes": ""},
        {"fiscal_year": 2025, "fiscal_period": "Q4", "period_end_date": date(2025, 12, 31), "segment": "International",
         "revenue_usd": 50724000000, "operating_income_usd": 1040000000, "operating_margin_pct": Decimal("2.05"),
         "source_accession": "0001018724-26-000002", "source_url": "https://example.org/x", "source_kind": "8-K_EX99_1", "verified_by": "test", "notes": ""},
        {"fiscal_year": 2025, "fiscal_period": "Q4", "period_end_date": date(2025, 12, 31), "segment": "AWS",
         "revenue_usd": 35579000000, "operating_income_usd": 12465000000, "operating_margin_pct": Decimal("35.03"),
         "source_accession": "0001018724-26-000002", "source_url": "https://example.org/x", "source_kind": "8-K_EX99_1", "verified_by": "test", "notes": ""},
    ]
    filings = [{"accession_number": "0001018724-26-000002"}]
    rec = reconcile_segments(seg_rows, fin_rows, filings)
    assert rec["errors"] == []
    assert rec["all_revenue_checks_passed"] and rec["all_operating_income_checks_passed"]
    q4 = [p for p in rec["periods"] if p["fiscal_period"] == "Q4"][0]
    assert q4["revenue_reconciliation_method"] == "fy_minus_9m_ytd"
    assert q4["revenue_delta_usd"] == 0 and q4["operating_income_delta_usd"] == 0
    # broken margin + missing source accession -> errors
    bad = [dict(r) for r in seg_rows]
    bad[0]["operating_margin_pct"] = Decimal("99.99")
    bad[1]["source_accession"] = "not-in-index"
    rec_bad = reconcile_segments(bad, fin_rows, filings)
    assert any("margin" in e for e in rec_bad["errors"])
    assert any("source_accession" in e for e in rec_bad["errors"])
    # parquet schema writes
    table = segment_table(seg_rows)
    assert table.schema.names == [
        "fiscal_year", "fiscal_period", "period_end_date", "segment", "revenue_usd",
        "operating_income_usd", "operating_margin_pct", "source_accession", "source_url",
        "source_kind", "verified_by", "notes",
    ]


def test_corporate_events_validation():
    def ev(i, cat="PARTNERSHIP", **over):
        e = {
            "event_id": f"EV-2025-{i:03d}", "event_category": cat, "event_sk": f"2025-01-{(i % 28) + 1:02d}#EV-2025-{i:03d}",
            "title": "t", "event_date": f"2025-01-{(i % 28) + 1:02d}", "status": "ONGOING", "status_as_of": "2026-12-19",
            "counterparty": "c", "amount_usd": 100, "amount_as_stated": "$100", "business_segment": "AWS",
            "summary": "s", "source_type": "PRESS_RELEASE", "source_url": "https://example.org/a", "source_doc_id": "public/x.md",
            "related_categories": None, "confidence": "VERIFIED", "notes": "",
        }
        e.update(over)
        if "event_date" in over:
            e["event_sk"] = f"{over['event_date']}#{e['event_id']}"
        return e

    events = build_corporate_events([ev(1), ev(2, cat="INVESTMENT")], {"https://example.org/a"}, snapshot_id="2026-12-19", as_of_date="2026-12-19")
    assert len(events) == 2
    with pytest.raises(ValueError):
        build_corporate_events([ev(1), ev(1)], {"https://example.org/a"}, snapshot_id="2026-12-19", as_of_date="2026-12-19")
    with pytest.raises(ValueError):
        build_corporate_events([ev(1, status="BOGUS")], {"https://example.org/a"}, snapshot_id="2026-12-19", as_of_date="2026-12-19")
    with pytest.raises(ValueError):
        build_corporate_events([ev(1, source_url="https://not-in-manifest")], {"https://example.org/a"}, snapshot_id="2026-12-19", as_of_date="2026-12-19")
    with pytest.raises(ValueError):
        build_corporate_events([ev(1, amount_usd=-5)], {"https://example.org/a"}, snapshot_id="2026-12-19", as_of_date="2026-12-19")
    with pytest.raises(ValueError, match="partition"):
        build_corporate_events([ev(i) for i in range(1, 52)], {"https://example.org/a"}, snapshot_id="2026-12-19", as_of_date="2026-12-19")
