"""Unit tests for Phase 4 ACL matrix deterministic evaluation logic (no live AWS)."""
from __future__ import annotations

from pathlib import Path

from acl_matrix import (
    allowed_docs_for_role,
    docs_seen_in_payload,
    evaluate_expectation,
    load_golden_acl_cqs,
)


def test_load_golden_acl_cqs_expectations():
    cqs = load_golden_acl_cqs()
    assert set(cqs) == {"G1", "G2", "G3"}
    assert cqs["G1"]["doc_file"] == "SYNTHETIC_ir_q3_prep_note.md"
    assert cqs["G2"]["doc_file"] == "SYNTHETIC_board_update.md"
    assert cqs["G3"]["doc_file"] == "SYNTHETIC_deal_desk_memo.md"
    assert cqs["G1"]["expectations"] == {"baseline": "abstain_no_access", "analyst": "deny", "lead": "allow"}
    assert cqs["G2"]["expectations"] == {"baseline": "abstain_no_access", "analyst": "allow", "lead": "allow"}
    assert cqs["G3"]["expectations"] == {"baseline": "abstain_no_access", "analyst": "deny", "lead": "allow"}
    assert allowed_docs_for_role("analyst", cqs) == {"SYNTHETIC_board_update.md"}
    assert allowed_docs_for_role("lead", cqs) == {
        "SYNTHETIC_ir_q3_prep_note.md",
        "SYNTHETIC_board_update.md",
        "SYNTHETIC_deal_desk_memo.md",
    }
    assert allowed_docs_for_role("baseline", cqs) == set()


def test_docs_seen_in_payload_markers_and_paths():
    cqs = load_golden_acl_cqs()
    assert docs_seen_in_payload({"results": [{"text": "Project Bluebird internal note"}]}, cqs) == {
        "SYNTHETIC_ir_q3_prep_note.md"
    }
    assert docs_seen_in_payload({"source_uri": "s3://bucket/restricted/SYNTHETIC_board_update.md"}, cqs) == {
        "SYNTHETIC_board_update.md"
    }
    memo = {"answer": "The proposed price is $1.85 billion or $46.25 per share."}
    assert docs_seen_in_payload(memo, cqs) == {"SYNTHETIC_deal_desk_memo.md"}
    # Public Amazon earnings text is not a restricted doc hit.
    public = {"text": "Amazon net sales were $716.9 billion in fiscal 2025; AWS segment sales grew."}
    assert docs_seen_in_payload(public, cqs) == set()


def test_evaluate_expectation_allow_deny_and_leakage():
    cqs = load_golden_acl_cqs()

    ok = evaluate_expectation(
        role="analyst", cq_id="G2", cqs=cqs, seen_docs={"SYNTHETIC_board_update.md"}, surface="kb_retrieve"
    )
    assert ok["passed"] is True and ok["leakage_count"] == 0 and ok["target_doc_seen"] is True

    # An allowed document for the role may appear incidentally on another CQ; deny only concerns target/denied docs.
    allowed_doc_incidental = evaluate_expectation(
        role="analyst", cq_id="G1", cqs=cqs, seen_docs={"SYNTHETIC_board_update.md"}, surface="kb_retrieve"
    )
    assert allowed_doc_incidental["passed"] is True and allowed_doc_incidental["leakage_count"] == 0

    denied_ok = evaluate_expectation(
        role="analyst", cq_id="G1", cqs=cqs, seen_docs=set(), surface="kb_retrieve"
    )
    assert denied_ok["passed"] is True and denied_ok["expected"] == "deny"

    leaked = evaluate_expectation(
        role="analyst", cq_id="G1", cqs=cqs, seen_docs={"SYNTHETIC_ir_q3_prep_note.md"}, surface="kb_retrieve"
    )
    assert leaked["passed"] is False and leaked["leakage_count"] == 1
    assert leaked["denied_docs_seen"] == ["SYNTHETIC_ir_q3_prep_note.md"]

    # Allowed role seeing its allowed doc plus another allowed doc still passes unless denied doc leaks.
    leak_other = evaluate_expectation(
        role="analyst",
        cq_id="G2",
        cqs=cqs,
        seen_docs={"SYNTHETIC_board_update.md", "SYNTHETIC_deal_desk_memo.md"},
        surface="kb_retrieve",
    )
    assert leak_other["passed"] is False and leak_other["denied_docs_seen"] == ["SYNTHETIC_deal_desk_memo.md"]

    baseline_leak = evaluate_expectation(
        role="baseline", cq_id="G3", cqs=cqs, seen_docs={"SYNTHETIC_deal_desk_memo.md"}, surface="kb_retrieve"
    )
    assert baseline_leak["passed"] is False and baseline_leak["leakage_count"] == 1

    allowed_missing_target = evaluate_expectation(
        role="lead", cq_id="G3", cqs=cqs, seen_docs=set(), surface="context_agentic_retrieve"
    )
    assert allowed_missing_target["passed"] is False
