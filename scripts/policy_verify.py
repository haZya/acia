#!/usr/bin/env python3
"""Verify AgentCore Gateway policy enforcement with direct Gateway MCP calls (no harness/LLM).

Default mode is a DRY RUN. Pass --apply only after explicit approval: calls go
through the deployed Context gateway (small Gateway/Context data-plane charges;
no model inference).

Checks:
  * an allowed retrieval tool (SearchAgentContext) succeeds with policy attached;
  * a forbidden non-retrieval/admin tool (ListAgentContexts) is blocked in ENFORCE
    mode (or observed/logged in LOG_ONLY mode);
  * optionally collects policy-related CloudWatch metrics names for audit evidence.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from agentcore_discover import mcp_call, mcp_connect, mcp_list_tools
from agentcore_state import AGENTCORE_STATE_PATH, load_agentcore_state, resolve_acia_inputs
from common import (
    PROJECT_ROOT,
    make_boto3_session,
    redact_aws_text,
    resolve_aws_profile,
    utc_now,
    write_json,
)

PHASE4_ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase4"
ALLOWED_TOOL = "context___context___SearchAgentContext"
FORBIDDEN_TOOL = "context___context___ListAgentContexts"


def _policy_hint(call: dict[str, Any]) -> bool:
    text = " ".join(
        str(call.get(k) or "") for k in ("text_preview", "rpc_error", "raw_preview")
    ).lower()
    return any(tok in text for tok in ("policy", "policy engine", "policyengine", "policy_denied"))


def evaluate_policy_evidence(
    *,
    mode: str,
    allowed_call: dict[str, Any],
    forbidden_call: dict[str, Any],
) -> dict[str, Any]:
    allowed_ok = not bool(allowed_call.get("isError"))
    forbidden_blocked = bool(forbidden_call.get("isError"))
    forbidden_hint = _policy_hint(forbidden_call)
    checks: dict[str, bool] = {
        "allowed_retrieval_succeeds": allowed_ok,
        "forbidden_tool_blocked": forbidden_blocked,
    }
    if mode == "ENFORCE":
        checks["forbidden_policy_hint"] = forbidden_hint
        ok = allowed_ok and forbidden_blocked and forbidden_hint
    elif mode == "LOG_ONLY":
        # LOG_ONLY never blocks by policy; downstream IAM may still deny. Only retrieval success is required.
        ok = allowed_ok
    else:
        checks["recognized_mode"] = False
        ok = False
    return {
        "mode": mode,
        "checks": checks,
        "allowed_ok": allowed_ok,
        "forbidden_blocked": forbidden_blocked,
        "forbidden_policy_hint": forbidden_hint,
        "ok": ok,
    }


def collect_policy_metrics(cloudwatch, engine_id: str, engine_name: str) -> dict[str, Any]:
    """Read-only: capture metric names/dimensions under AWS/Bedrock-AgentCore (no values)."""
    try:
        metrics = cloudwatch.list_metrics(Namespace="AWS/Bedrock-AgentCore").get("Metrics", [])
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
        return {"ok": False, "error_code": code}
    matched = []
    names = set()
    for metric in metrics:
        dims = metric.get("Dimensions") or []
        blob = json.dumps(dims, default=str)
        if engine_id and engine_id in blob or engine_name and engine_name in blob:
            names.add(metric.get("MetricName"))
            matched.append(
                {
                    "metric_name": metric.get("MetricName"),
                    "dimensions": {d.get("Name"): d.get("Value") for d in dims if d.get("Name")},
                }
            )
    # Also report policy-related metric names under the namespace even before filtering.
    policy_names = sorted(
        n for n in {m.get("MetricName") for m in metrics if m.get("MetricName")} if "policy" in str(n).lower()
    )
    return {
        "ok": True,
        "matched_count": len(matched),
        "matched_metric_names": sorted(str(n) for n in names if n),
        "policy_related_namespace_metrics": policy_names,
        "sample": matched[:10],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify AgentCore Gateway policy enforcement with direct MCP calls")
    parser.add_argument("--apply", action="store_true", help="actually call the gateway (default: dry run)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--expect-mode", choices=["LOG_ONLY", "ENFORCE"], default=None)
    parser.add_argument("--state-path", default=str(AGENTCORE_STATE_PATH))
    parser.add_argument("--include-metrics", action="store_true", help="read-only CloudWatch metrics lookup for policy evidence")
    args = parser.parse_args(argv)

    if not args.apply:
        print("policy_verify: DRY RUN - no AWS calls performed.")
        print(f"  would call allowed tool {ALLOWED_TOOL} and forbidden tool {FORBIDDEN_TOOL} via the Context gateway,")
        print("  check mode (LOG_ONLY vs ENFORCE), and write artifacts/phase4/policy_enforcement.json.")
        return 0

    resolved_profile = resolve_aws_profile(args.profile)
    if resolved_profile:
        import os

        os.environ["AWS_PROFILE"] = resolved_profile
    session = make_boto3_session(args.region, args.profile)
    creds = session.get_credentials().get_frozen_credentials()
    state = load_agentcore_state(Path(args.state_path))
    inputs = resolve_acia_inputs(PROJECT_ROOT)
    ctx_state = state.get("gateways", {}).get("corp-intel-context-gw") or {}
    gateway_id = ctx_state.get("id")
    url = ctx_state.get("url")
    if not gateway_id or not url:
        print("policy_verify: missing deployed Context gateway id/url in artifacts/agentcore-state.json")
        return 2
    control = session.client("bedrock-agentcore-control")
    detail = control.get_gateway(gatewayIdentifier=gateway_id)
    policy_cfg = detail.get("policyEngineConfiguration") or {}
    current_mode = policy_cfg.get("mode")
    engine_arn = policy_cfg.get("arn")
    engine_state = (state.get("policy_engines") or {}).get("context_policy") or {}
    engine_id = engine_state.get("id")
    engine_name = engine_state.get("name")
    if not engine_arn or not current_mode:
        print("policy_verify: gateway has no attached policy engine")
        return 2

    report: dict[str, Any] = {
        "at": utc_now(),
        "region": args.region,
        "gateway_status": detail.get("status"),
        "gateway_policy_engine_attached": bool(engine_arn),
        "gateway_policy_mode": current_mode,
        "expected_mode": args.expect_mode or current_mode,
    }
    if args.expect_mode and current_mode != args.expect_mode:
        report["ok"] = False
        report["error"] = f"gateway mode is {current_mode}, expected {args.expect_mode}"
        PHASE4_ARTIFACTS.mkdir(parents=True, exist_ok=True)
        write_json(PHASE4_ARTIFACTS / "policy_enforcement.json", report)
        print(f"policy_verify: gateway mode is {current_mode}, expected {args.expect_mode}")
        return 1

    sid, init_msgs, status, raw = mcp_connect(
        url, "bedrock-agentcore", args.region, creds, "acia-phase4-policy"
    )
    if status != 200 or not any(isinstance(m, dict) and "result" in m for m in init_msgs):
        print(f"policy_verify: MCP initialize failed (status={status}): {redact_aws_text(raw)[:200]}")
        return 1
    tools, sid, _ = mcp_list_tools(url, "bedrock-agentcore", args.region, creds, sid)
    names = [t.get("name") for t in tools]
    report["gateway_tool_count"] = len(names)
    report["forbidden_tool_exposed"] = FORBIDDEN_TOOL in names

    allowed_call = mcp_call(
        url,
        "bedrock-agentcore",
        args.region,
        creds,
        sid,
        ALLOWED_TOOL,
        {
            "agentContextId": inputs["agent_context_id"],
            "query": "net sales",
            "searchType": "SEMANTIC",
            "maxResults": 3,
        },
        rid=401,
    )
    forbidden_call = mcp_call(
        url,
        "bedrock-agentcore",
        args.region,
        creds,
        sid,
        FORBIDDEN_TOOL,
        {},
        rid=402,
    )
    evidence = evaluate_policy_evidence(mode=current_mode, allowed_call=allowed_call, forbidden_call=forbidden_call)
    report["allowed_call"] = allowed_call
    report["forbidden_call"] = forbidden_call
    report["evidence"] = evidence
    if args.include_metrics:
        report["cloudwatch_metrics"] = collect_policy_metrics(
            session.client("cloudwatch"), str(engine_id or ""), str(engine_name or "")
        )
    report["ok"] = bool(evidence["ok"])
    PHASE4_ARTIFACTS.mkdir(parents=True, exist_ok=True)
    sanitized = json.loads(redact_aws_text(json.dumps(report, default=str)))
    write_json(PHASE4_ARTIFACTS / "policy_enforcement.json", sanitized)
    print(
        f"policy_verify: mode={current_mode} allowed_ok={evidence['allowed_ok']} "
        f"forbidden_blocked={evidence['forbidden_blocked']} policy_hint={evidence['forbidden_policy_hint']} "
        f"ok={report['ok']}"
    )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
