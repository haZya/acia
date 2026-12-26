#!/usr/bin/env python3
"""Preflight read-only environment and service checks.

Calls ONLY read-only AWS APIs and writes a redacted JSON report (no account IDs,
ARNs, principal IDs, emails, or credentials) to artifacts/preflight/. Never
mutates AWS. Also records the CloudWatch Transaction Search pre-state if not
already recorded.

Usage:
    python scripts/preflight_checks.py [--region us-east-1] [--profile NAME] [--output-dir DIR]
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from common import list_all as _paginate

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REGION = "us-east-1"
ALLOWED_EXAMPLE_ACCOUNT_IDS = {"111122223333", "123456789012", "012345678901", "210987654321"}
_ARN_RE = re.compile(r"arn:aws[a-z-]*:[^\s\"'`,;)]+")
_ACCOUNT_RE = re.compile(r"(?<![\d-])(\d{12})(?![\d-])")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PRINCIPAL_RE = re.compile(r"\b(?:AIDA|AROA|AGPA|AIPA|ANPA|ANVA|ASIA|AKIA)[A-Z0-9]{16}\b")


def scrub_text(text: str) -> str:
    """Remove account IDs, ARNs, principal IDs and emails from free text."""
    text = _ARN_RE.sub("<redacted-arn>", text)
    text = _PRINCIPAL_RE.sub("<redacted-principal>", text)
    text = _EMAIL_RE.sub("<redacted-email>", text)
    text = _ACCOUNT_RE.sub(
        lambda m: m.group(1) if m.group(1) in ALLOWED_EXAMPLE_ACCOUNT_IDS else "<redacted-account-id>",
        text,
    )
    return text


def _err(exc: Exception) -> dict[str, Any]:
    code = getattr(exc, "response", {}).get("Error", {}).get("Code") or type(exc).__name__
    return {"code": scrub_text(str(code))}


def run_check(fn: Callable[[], Any]) -> dict[str, Any]:
    try:
        return {"ok": True, "value": fn()}
    except Exception as exc:  # noqa: BLE001 - read-only diagnostics
        return {"ok": False, "error": _err(exc)}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def principal_kind_from_arn(arn: str) -> str:
    if ":assumed-role/" in arn:
        return "assumed role"
    if ":user/" in arn:
        return "IAM user"
    if ":role/" in arn:
        return "IAM role"
    if arn.endswith(":root"):
        return "account root"
    return "other"


def collect(session, include_cost_explorer: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (report, tracing_pre_state)."""
    import boto3
    import botocore

    sts = session.client("sts")
    identity = sts.get_caller_identity()
    arn = identity.get("Arn", "")
    principal_kind = principal_kind_from_arn(arn)

    def iam_summary() -> dict[str, Any]:
        iam = session.client("iam")
        if ":assumed-role/" in arn:
            role_name = arn.split(":assumed-role/", 1)[1].split("/", 1)[0]
            attached = iam.list_attached_role_policies(RoleName=role_name).get("AttachedPolicies", [])
            inline = iam.list_role_policies(RoleName=role_name).get("PolicyNames", [])
            return {
                "principal": "assumed-role",
                "policies": sorted([p["PolicyName"] for p in attached] + [f"inline:{n}" for n in inline]),
            }
        user_name = arn.split(":user/", 1)[-1] if ":user/" in arn else None
        if not user_name:
            return {"principal": principal_kind, "note": "IAM summary skipped for this principal type"}
        groups = iam.list_groups_for_user(UserName=user_name).get("Groups", [])
        group_names = sorted(g["GroupName"] for g in groups)
        policies: list[str] = []
        for g in group_names:
            attached = iam.list_attached_group_policies(GroupName=g).get("AttachedPolicies", [])
            inline = iam.list_group_policies(GroupName=g).get("PolicyNames", [])
            policies.extend(p["PolicyName"] for p in attached)
            policies.extend(f"{g}:inline:{n}" for n in inline)
        attached_user = iam.list_attached_user_policies(UserName=user_name).get("AttachedPolicies", [])
        policies.extend(p["PolicyName"] for p in attached_user)
        return {"groups": group_names, "policies": sorted(set(policies))}

    def cfn_types() -> dict[str, Any]:
        cfn = session.client("cloudformation")
        names: list[str] = []
        token = None
        while True:
            kwargs: dict[str, Any] = {"Visibility": "PUBLIC", "Type": "RESOURCE"}
            if token:
                kwargs["NextToken"] = token
            resp = cfn.list_types(**kwargs)
            names.extend(t.get("TypeName", "") for t in resp.get("TypeSummaries", []))
            token = resp.get("NextToken")
            if not token:
                break
        ctx = sorted(n for n in names if n.startswith("AWS::Context::"))
        agentcore = sorted(n for n in names if n.startswith("AWS::BedrockAgentCore::"))
        kb = sorted(n for n in names if n in ("AWS::Bedrock::KnowledgeBase", "AWS::Bedrock::DataSource"))
        return {
            "public_resource_type_count": len(names),
            "aws_context_types": ctx,
            "bedrock_agentcore_types": agentcore,
            "bedrock_kb_types": kb,
        }

    def cfn_schema(check: tuple[str, str]) -> dict[str, Any]:
        type_name, needle = check
        cfn = session.client("cloudformation")
        resp = cfn.describe_type(Type="RESOURCE", TypeName=type_name)
        schema = resp.get("Schema", "")
        return {"type": type_name, "supports": needle, "found": needle in schema, "schema_bytes": len(schema)}

    def cdk_bootstrap() -> dict[str, Any]:
        cfn = session.client("cloudformation")
        try:
            resp = cfn.describe_stacks(StackName="CDKToolkit")
            stacks = resp.get("Stacks", [])
            return {"bootstrapped": bool(stacks), "status": stacks[0].get("StackStatus") if stacks else None}
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "response", {}).get("Error", {}).get("Code") or type(exc).__name__
            if code == "ValidationError" and "does not exist" in str(exc):
                return {"bootstrapped": False, "status": None}
            raise

    def bedrock_ergo() -> dict[str, Any]:
        b = session.client("bedrock")
        profiles = _paginate(b.list_inference_profiles, "inferenceProfileSummaries")
        models = _paginate(b.list_foundation_models, "modelSummaries", byOutputModality="TEXT")
        return {
            "inference_profiles": [
                {"id": p.get("inferenceProfileId"), "status": p.get("status"), "type": p.get("type")}
                for p in profiles
                if "ergo" in (p.get("inferenceProfileId") or "").lower()
            ],
            "foundation_models": [
                {"id": m.get("modelId"), "lifecycle": (m.get("modelLifecycle") or {}).get("status")}
                for m in models
                if "ergo" in (m.get("modelId") or "").lower()
            ],
        }

    def budgets() -> list[dict[str, Any]]:
        b = session.client("budgets")
        resp = b.describe_budgets(AccountId=identity["Account"])
        out = []
        for item in resp.get("Budgets", []):
            out.append(
                {
                    "name": item.get("BudgetName"),
                    "limit": (item.get("BudgetLimit") or {}).get("Amount"),
                    "unit": (item.get("BudgetLimit") or {}).get("Unit"),
                    "actual": ((item.get("CalculatedSpend") or {}).get("ActualSpend") or {}).get("Amount"),
                    "forecast": ((item.get("CalculatedSpend") or {}).get("ForecastedSpend") or {}).get("Amount"),
                }
            )
        return out

    def ce_mtd() -> dict[str, Any]:
        ce = session.client("ce")
        today = datetime.now(timezone.utc).date()
        start = today.replace(day=1).isoformat()
        end = (today + timedelta(days=1)).isoformat()
        resp = ce.get_cost_and_usage(
            TimePeriod={"Start": start, "End": end},
            Granularity="MONTHLY",
            Metrics=["UnblendedCost"],
        )
        total = resp["ResultsByTime"][0]["Total"]["UnblendedCost"]
        return {"period_start": start, "period_end_exclusive": end, "unblended_cost_usd": total.get("Amount")}

    def tracing() -> dict[str, Any]:
        x = session.client("xray")
        dest = x.get_trace_segment_destination()
        logs = session.client("logs")
        policies = _paginate(logs.describe_resource_policies, "resourcePolicies")
        return {
            "destination": dest.get("Destination"),
            "status": dest.get("Status"),
            "logs_resource_policy_names": sorted(p.get("policyName", "") for p in policies),
        }

    def sdk_models() -> dict[str, Any]:
        s = botocore.session.get_session()
        out: dict[str, Any] = {
            "boto3": boto3.__version__,
            "botocore": botocore.__version__,
        }
        csm = s.get_service_model("context")
        cops = sorted(csm.operation_names)
        out["context"] = {
            "api_version": csm.metadata.get("apiVersion"),
            "protocol": csm.metadata.get("protocol"),
            "operation_count": len(cops),
            "has_start_evaluation": "StartEvaluation" in cops,
            "key_operations_present": {
                op: op in cops
                for op in (
                    "CreateOntology",
                    "CreateConnection",
                    "CreateAgentContext",
                    "StartTask",
                    "CreateChangeSet",
                    "ListCurationProposals",
                    "AcceptCurationProposal",
                    "AgenticRetrieveStream",
                    "ExecuteSql",
                )
            },
        }
        for svc, needles in (
            ("bedrock-agentcore-control", ("CreateHarness", "CreateGateway", "CreateGatewayTarget", "CreatePolicyEngine", "CreatePolicy")),
            ("bedrock-agentcore", ("InvokeHarness", "Evaluate", "StartBatchEvaluation")),
            ("bedrock-agent", ("CreateKnowledgeBase", "CreateDataSource", "StartIngestionJob", "Retrieve")),
        ):
            sm = s.get_service_model(svc)
            ops = set(sm.operation_names)
            out[svc] = {"operation_count": len(ops), "has": {n: n in ops for n in needles}}
        try:
            rt = s.get_service_model("bedrock-agent-runtime")
            out["bedrock-agent-runtime"] = {"operation_count": len(rt.operation_names), "has_retrieve": "Retrieve" in rt.operation_names}
        except Exception as exc:  # noqa: BLE001
            out["bedrock-agent-runtime"] = {"error": _err(exc)}
        return out

    def counts(service: str, op: str, key: str, kwargs: dict[str, Any] | None = None) -> int:
        client = session.client(service)
        return len(_paginate(getattr(client, op), key, **(kwargs or {})))

    checks: dict[str, Any] = {
        "caller_identity": {"ok": True, "value": {"principal_kind": principal_kind}},
        "iam": run_check(iam_summary),
        "cloudformation_types": run_check(cfn_types),
        "kb_managed_cfn_support": run_check(
            lambda: cfn_schema(("AWS::Bedrock::KnowledgeBase", "ManagedKnowledgeBaseConfiguration"))
        ),
        "kb_datasource_managed_connector_cfn_support": run_check(
            lambda: cfn_schema(("AWS::Bedrock::DataSource", "MANAGED_KNOWLEDGE_BASE_CONNECTOR"))
        ),
        "cdk_bootstrap": run_check(cdk_bootstrap),
        "bedrock_ergo": run_check(bedrock_ergo),
        "budgets": run_check(budgets),
        "tracing": run_check(tracing),
        "glue_catalog_discovery": run_check(
            lambda: {
                k: v
                for k, v in session.client("glue").get_catalog_discovery().items()
                if k in ("Mode", "Errors")
            }
        ),
        "existing_context_resources": run_check(
            lambda: {
                "agent_contexts": counts("context", "list_agent_contexts", "items"),
                "ontologies": counts("context", "list_ontologies", "items"),
                "connections": counts("context", "list_connections", "items"),
            }
        ),
        "existing_agentcore_control": run_check(
            lambda: {
                "gateways": counts("bedrock-agentcore-control", "list_gateways", "items"),
                "harnesses": counts("bedrock-agentcore-control", "list_harnesses", "harnesses"),
            }
        ),
        "existing_knowledge_bases": run_check(
            lambda: {"count": counts("bedrock-agent", "list_knowledge_bases", "knowledgeBaseSummaries", {"maxResults": 20})}
        ),
        "existing_s3tables_buckets": run_check(lambda: {"count": counts("s3tables", "list_table_buckets", "tableBuckets")}),
        "existing_dynamodb_tables": run_check(lambda: {"count": counts("dynamodb", "list_tables", "TableNames")}),
        "sdk_models": run_check(sdk_models),
    }
    if include_cost_explorer:
        checks["cost_explorer_mtd"] = run_check(ce_mtd)
    report = {"checked_at": _now_iso(), "region": session.region_name, "checks": checks}
    tracing_value = checks["tracing"].get("value") or {}
    tracing_pre_state = {
        "source": "preflight_checks",
        "checked_at": _now_iso(),
        "region": session.region_name,
        "command": "aws xray get-trace-segment-destination",
        "destination": tracing_value.get("destination"),
        "status": tracing_value.get("status"),
        "logs_resource_policies": tracing_value.get("logs_resource_policy_names", []),
        "note": "Recorded read-only before any PoC changes. Destination XRay means Transaction Search was off.",
    }
    return report, tracing_pre_state


def _assert_scrubbed(obj: Any) -> None:
    """Defensive check: refuse to write a report containing unredacted identifiers."""
    text = json.dumps(obj)
    if re.search(r"arn:aws", text):
        raise ValueError("report contains an ARN; refusing to write")
    for m in _ACCOUNT_RE.finditer(text):
        after = text[m.end() : m.end() + 1]
        before = text[max(0, m.start() - 1) : m.start()]
        if after == "-" or before == "-":  # ISO dates are not account IDs
            continue
        if m.group(1) not in ALLOWED_EXAMPLE_ACCOUNT_IDS:
            raise ValueError("report contains a non-example 12-digit account ID; refusing to write")
    if _EMAIL_RE.search(text):
        raise ValueError("report contains an email address; refusing to write")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Preflight read-only AWS checks (writes redacted artifacts)")
    parser.add_argument("--region", default=DEFAULT_REGION)
    parser.add_argument("--profile", default=None, help="AWS profile (defaults to environment)")
    parser.add_argument("--output-dir", default=str(PROJECT_ROOT / "artifacts" / "preflight"))
    parser.add_argument("--include-cost-explorer", action="store_true", help="also call ce:GetCostAndUsage (may incur a small per-request charge)")
    args = parser.parse_args(argv)

    from common import make_boto3_session

    session = make_boto3_session(args.region, args.profile)
    report, pre_state = collect(session, include_cost_explorer=args.include_cost_explorer)
    glue_mode = ((report["checks"].get("glue_catalog_discovery") or {}).get("value") or {}).get("Mode")
    glue_pre = {
        "source": "preflight_checks",
        "checked_at": _now_iso(),
        "mode": glue_mode,
        "note": "Recorded read-only before any PoC changes.",
    }
    _assert_scrubbed(report)
    _assert_scrubbed(pre_state)
    if glue_mode in ("OPTED_IN", "OPTED_OUT"):
        _assert_scrubbed(glue_pre)

    outdir = Path(args.output_dir)
    outdir.mkdir(parents=True, exist_ok=True)
    pre_path = outdir / "tracing-pre-state.json"
    if not pre_path.exists():
        pre_path.write_text(json.dumps(pre_state, indent=2) + "\n", encoding="utf-8")
        pre_note = f"recorded new pre-state at {pre_path}"
    else:
        current_path = outdir / "tracing-current.json"
        current_path.write_text(json.dumps(pre_state, indent=2) + "\n", encoding="utf-8")
        pre_note = f"kept original pre-state at {pre_path}; wrote current state to {current_path}"

    if glue_mode in ("OPTED_IN", "OPTED_OUT"):
        glue_pre_path = outdir.parent / "context" / "glue-discovery-pre-state.json"
        if not glue_pre_path.exists():
            glue_pre_path.parent.mkdir(parents=True, exist_ok=True)
            glue_pre_path.write_text(json.dumps(glue_pre, indent=2) + "\n", encoding="utf-8")
            pre_note += f"; recorded glue discovery pre-state at {glue_pre_path}"

    report_path = outdir / "readonly-checks.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {report_path}; {pre_note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
