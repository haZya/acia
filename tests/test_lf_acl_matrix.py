"""Unit tests for Lake Formation structured-data ACL probe evaluation (no live AWS)."""
from __future__ import annotations

from lf_acl_matrix import (
    PROBES,
    evaluate_probe,
    expected_for_role,
    rows_match_marker,
)


def test_expected_matrix():
    assert expected_for_role("analyst", "segment_quarterly") == "allow"
    assert expected_for_role("analyst", "financial_facts") == "deny"
    assert expected_for_role("lead", "financial_facts") == "allow"
    assert expected_for_role("lead", "segment_quarterly") == "deny"
    assert expected_for_role("baseline", "segment_quarterly") == "deny"
    assert expected_for_role("baseline", "financial_facts") == "deny"


def test_rows_match_marker_numeric_tolerance_and_segment_filter():
    aws_rev = PROBES["segment_quarterly"]["marker_value"]
    assert rows_match_marker("segment_quarterly", [["AWS", aws_rev]])
    assert rows_match_marker("segment_quarterly", [["AWS", f"{aws_rev:,}"]])
    assert not rows_match_marker("segment_quarterly", [["AWS", aws_rev + 1_000_000]])
    assert not rows_match_marker("segment_quarterly", [["North America", aws_rev]])
    assert not rows_match_marker("segment_quarterly", [])

    net_sales = PROBES["financial_facts"]["marker_value"]
    assert rows_match_marker("financial_facts", [[net_sales]])
    assert rows_match_marker("financial_facts", [[float(net_sales)]])
    assert not rows_match_marker("financial_facts", [[637_959_000_000]])
    assert not rows_match_marker("financial_facts", [[True]])
    assert not rows_match_marker("financial_facts", [])


def test_evaluate_probe_allow_deny_and_leakage():
    allow_ok = evaluate_probe(
        "analyst",
        "segment_quarterly",
        {"ok": True, "marker_found": True, "error_code": None, "row_count": 1, "latency_ms": 10},
    )
    assert allow_ok["passed"] is True and allow_ok["leakage_count"] == 0 and allow_ok["expected"] == "allow"

    allow_missing = evaluate_probe(
        "analyst",
        "segment_quarterly",
        {"ok": True, "marker_found": False, "error_code": None, "row_count": 0, "latency_ms": 10},
    )
    assert allow_missing["passed"] is False

    allow_error = evaluate_probe(
        "lead",
        "financial_facts",
        {"ok": False, "marker_found": False, "error_code": "AccessDeniedException", "row_count": 0, "latency_ms": 5},
    )
    assert allow_error["passed"] is False and allow_error["error_code"] == "AccessDeniedException"

    deny_error_ok = evaluate_probe(
        "analyst",
        "financial_facts",
        {"ok": False, "marker_found": False, "error_code": "AccessDeniedException", "row_count": 0, "latency_ms": 5},
    )
    assert deny_error_ok["passed"] is True and deny_error_ok["leakage_count"] == 0 and deny_error_ok["marker_seen"] is False

    deny_empty_ok = evaluate_probe(
        "baseline",
        "segment_quarterly",
        {"ok": True, "marker_found": False, "error_code": None, "row_count": 0, "latency_ms": 5},
    )
    assert deny_empty_ok["passed"] is True and deny_empty_ok["leakage_count"] == 0

    leaked = evaluate_probe(
        "lead",
        "segment_quarterly",
        {"ok": True, "marker_found": True, "error_code": None, "row_count": 1, "latency_ms": 5},
    )
    assert leaked["passed"] is False and leaked["leakage_count"] == 1 and leaked["marker_seen"] is True
