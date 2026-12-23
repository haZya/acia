"""Unit tests for Phase 4 direct Gateway policy verification helpers (no live AWS)."""
from __future__ import annotations

from policy_verify import evaluate_policy_evidence


def _call(*, is_error: bool, text: str = "") -> dict:
    return {"isError": is_error, "text_preview": text}


def test_evaluate_policy_evidence_enforce_pass_and_fail():
    allowed = _call(is_error=False, text="results")
    forbidden = _call(is_error=True, text="Tool call denied by policy engine")
    res = evaluate_policy_evidence(mode="ENFORCE", allowed_call=allowed, forbidden_call=forbidden)
    assert res["ok"] is True
    assert res["checks"] == {
        "allowed_retrieval_succeeds": True,
        "forbidden_tool_blocked": True,
        "forbidden_policy_hint": True,
    }

    # Downstream IAM error without policy hint fails ENFORCE evidence.
    iam_denied = _call(is_error=True, text="User is not authorized to perform context:ListAgentContexts")
    res2 = evaluate_policy_evidence(mode="ENFORCE", allowed_call=allowed, forbidden_call=iam_denied)
    assert res2["ok"] is False

    # Allowed retrieval blocked fails.
    res3 = evaluate_policy_evidence(
        mode="ENFORCE",
        allowed_call=_call(is_error=True, text="denied by policy"),
        forbidden_call=forbidden,
    )
    assert res3["ok"] is False


def test_evaluate_policy_evidence_log_only_requires_allowed_success():
    res = evaluate_policy_evidence(
        mode="LOG_ONLY",
        allowed_call=_call(is_error=False),
        forbidden_call=_call(is_error=True, text="AccessDenied"),
    )
    assert res["ok"] is True
    res_bad = evaluate_policy_evidence(
        mode="LOG_ONLY",
        allowed_call=_call(is_error=True, text="boom"),
        forbidden_call=_call(is_error=False),
    )
    assert res_bad["ok"] is False
    res_unknown = evaluate_policy_evidence(
        mode="UNKNOWN",
        allowed_call=_call(is_error=False),
        forbidden_call=_call(is_error=True),
    )
    assert res_unknown["ok"] is False
