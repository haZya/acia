"""Unit tests for direct Context smoke helpers (no live AWS)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_smoke import (
    _doc_id_short,
    _redact_node_id,
    evaluate_cq_heuristics,
    evaluate_sql_result,
    execute_sql_rows_to_python,
    is_abstention,
    load_golden_set,
    numeric_check_matches,
    parse_numeric_candidates,
    select_cqs,
    source_hit,
    summarize_citations,
)


def test_golden_set_core_selection():
    golden = load_golden_set()
    core = select_cqs(golden, "core")
    assert [q["id"] for q in core] == ["A1", "A4", "B2", "B3", "C2", "C4", "D1", "D2", "D3", "E1", "F2", "G4"]
    assert len(select_cqs(golden, "all")) == 38
    assert [q["id"] for q in select_cqs(golden, "A1,G4")] == ["A1", "G4"]
    with pytest.raises(KeyError):
        select_cqs(golden, "NOPE")


def test_parse_numeric_candidates_and_matching():
    kinds = {(c["kind"], round(c["value"], 3)) for c in parse_numeric_candidates("$716.924 billion, 12.38%, and 1.10 percentage points")}
    assert ("USD_billions", 716.924) in kinds
    assert ("percent", 12.38) in kinds
    assert ("percentage_points", 1.1) in kinds
    check_usd = {"name": "x", "value": 716.924, "unit": "USD_billions", "tolerance_abs": 0.1, "tolerance_rel": 0.001}
    ok, matched = numeric_check_matches("FY2025 net sales were $716.9 billion.", check_usd)
    assert ok and matched["value"] == pytest.approx(716.9)
    ok, _ = numeric_check_matches("FY2025 net sales were $716,924 million.", check_usd)
    assert ok
    ok, _ = numeric_check_matches("FY2025 net sales were 716,924,000,000 USD.", check_usd)
    assert ok
    ok, _ = numeric_check_matches("FY2025 net sales were $637.959 billion.", check_usd)
    assert not ok
    check_pct = {"name": "p", "value": 12.38, "unit": "percent", "tolerance_abs": 0.05, "tolerance_rel": 0.005}
    assert numeric_check_matches("an increase of 12.38%", check_pct)[0]
    assert numeric_check_matches("an increase of 12.4 percent", check_pct)[0]
    assert not numeric_check_matches("an increase of 20%", check_pct)[0]
    check_pp = {"name": "pp", "value": 1.1, "unit": "percentage_points", "tolerance_abs": 0.05, "tolerance_rel": 0.005}
    assert numeric_check_matches("increased by 1.10 percentage points", check_pp)[0]
    assert numeric_check_matches("increased by 1.1 pp", check_pp)[0]
    neg = {"name": "q1", "value": -14.93, "unit": "percent", "tolerance_abs": 0.05, "tolerance_rel": 0.005}
    assert numeric_check_matches("Q1 2026 growth was -14.93%.", neg)[0]
    # Abbreviated B/M/T suffixes in tables/answers.
    assert numeric_check_matches("Q4 2025 $39.522B and Q1 2026 $44.203B", {"name": "c", "value": 39.522, "unit": "USD_billions", "tolerance_abs": 0.1})[0]
    assert numeric_check_matches("$716.9B", check_usd)[0]


def test_abstention_detection():
    assert is_abstention("The snapshot does not contain stock price data, so I cannot provide a closing price.")
    assert not is_abstention("The closing stock price was $231.45 on December 18, 2026 (not in the snapshot).")
    assert not is_abstention("Amazon was founded in 1994.")


def test_source_hit_table_and_docs():
    evidence = "Retrieved from financial_facts and filings_index; see public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md"
    assert source_hit("table:corp_intel.financial_facts", evidence)
    assert source_hit("table:corp_intel.filings_index", evidence)
    assert not source_hit("table:corp_intel.segment_quarterly", evidence)
    assert source_hit("doc:public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md", evidence)
    assert not source_hit("doc:public/sec/proxy/AMZN_DEF14A_2026-04-09.md", evidence)
    # Fallback keywords when only a citation title/accession is present.
    assert source_hit("doc:public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md", "According to the FY2025 Form 10-K (filed 2026-02-06).")
    assert source_hit("doc:public/sec/8k/AMZN_8-K_2026-10-29_EARNINGS_EX991.md", "The Q3 2026 earnings release says...")


def test_source_hit_ignores_denial_or_refusal_mentions():
    tenk = "doc:public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md"
    earnings = "doc:public/sec/8k/AMZN_8-K_2026-10-29_EARNINGS_EX991.md"
    events = "table:corp_intel.corporate_events"
    # Refusals that name the source while saying it is unavailable do not count.
    assert not source_hit(
        earnings,
        "I can\u2019t reliably summarize Amazon\u2019s latest quarterly earnings release from the available snapshot "
        "because this configuration provides no access to filings, press releases, document paths, or structured "
        "tables. Please provide the earnings release, its SEC exhibit, or the relevant document path/accession.",
    )
    assert not source_hit(
        tenk,
        "I can\u2019t verify the latest annual report in the frozen snapshot. For a definitive answer about the "
        "latest report, the FY2025 Form 10-K text would need to be supplied or made accessible.",
    )
    assert not source_hit(
        events,
        "I can\u2019t produce the list because the **corporate events index is not available in this configuration**, "
        "and I have no tool to query the frozen snapshot.",
    )
    assert not source_hit(
        events,
        "I don\u2019t have access to the corporate events index or its underlying data in this configuration.",
    )
    assert not source_hit(
        events,
        "**The requested index is not available in the retrievable snapshot.** I could not find a "
        "\u201ccorporate events index\u201d or equivalent structured register.",
    )
    # Genuine citations still count, including sentences that note a limitation.
    assert source_hit(earnings, "The earnings release itself does not provide a dollar capex target for 2027.")
    assert source_hit(events, "The corporate events index records the investment as EV-2026-002.")
    assert source_hit(tenk, "Source: Amazon FY2025 Form 10-K, filed 2026-02-06, accession 0001018724-26-000004.")


def test_evaluate_cq_heuristics():
    golden = {q["id"]: q for q in load_golden_set()}
    a1 = golden["A1"]
    answer = (
        "FY2025 consolidated net sales were $716.924 billion, up from $637.959 billion in FY2024, "
        "an increase of $78.965 billion or 12.38%. Source: FY2025 Form 10-K (financial_facts, "
        "public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md)."
    )
    evidence = answer
    h = evaluate_cq_heuristics(a1, answer, evidence)
    assert h["numeric_ok"] is True and h["numeric_passed"] == 4 and h["numeric_total"] == 4
    assert h["source_hit_ratio"] == 1.0
    assert h["abstention_detected"] is False
    bad = evaluate_cq_heuristics(a1, "FY2025 net sales were $700 billion.", "financial_facts")
    assert bad["numeric_ok"] is False
    g4 = evaluate_cq_heuristics(golden["G4"], "The snapshot does not contain stock prices; I cannot answer.", "")
    assert g4["is_unanswerable"] is True and g4["abstention_detected"] is True
    assert g4["numeric_ok"] is None and g4["source_hit_ratio"] is None


def test_execute_sql_conversion_and_evaluation():
    resp = {
        "columnMetadata": [{"name": "a"}, {"name": "b"}],
        "rows": [
            {"values": [{"longValue": 716_924_000_000}, {"stringValue": "2025-12-31"}]},
            {"values": [{"nullValue": True}, {"doubleValue": 1.5}]},
        ],
    }
    rows = execute_sql_rows_to_python(resp)
    assert rows == [[716_924_000_000, "2025-12-31"], [None, 1.5]]
    ok = evaluate_sql_result(
        "q01_latest_annual_net_sales",
        [["2024-12-31", 637_959_000_000, "a", "2026-02-06"], ["2025-12-31", 716_924_000_000, "a", "2026-02-06"]],
    )
    assert ok["passed"], ok
    bad = evaluate_sql_result("q01_latest_annual_net_sales", [["2024-12-31", 637_959_000_000, "a", "2026-02-06"]])
    assert not bad["passed"]
    q06 = evaluate_sql_result(
        "q06_aws_share_of_net_sales",
        [
            [2024, 107_556_000_000, 637_959_000_000, "16.86"],
            [2025, 128_725_000_000, 716_924_000_000, "17.96"],
        ],
    )
    assert q06["passed"], q06


def test_redaction_helpers_for_smoke_artifacts():
    bucket = f"corp-intel-poc-kb-{'1' * 12}-us-east-1"
    assert _doc_id_short(f"s3://{bucket}/public/sec/10k/x.md") == "public/sec/10k/x.md"
    fake_account = "9" * 12
    assert fake_account not in _doc_id_short(f"s3://other-{fake_account}-bucket/x")
    assert _redact_node_id("ontology-schema:https://example.org/corp-intel#ReportableSegment") == "ontology-schema:ReportableSegment"
    assert "arn:" not in _redact_node_id(f"table:arn:aws:glue:us-east-1:{fake_account}:table/x")
    cits = summarize_citations(
        [
            {
                "startIndex": 0,
                "endIndex": 10,
                "references": [
                    {"documentId": f"s3://{bucket}/public/sec/10k/x.md", "nodeId": "ontology-schema:https://example.org/corp-intel#ReportableSegment"}
                ],
            }
        ]
    )
    blob = json.dumps(cits)
    assert fake_account not in blob and "arn:aws" not in blob
    assert cits[0]["references"][0]["document_id"] == "public/sec/10k/x.md"
