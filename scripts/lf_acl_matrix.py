#!/usr/bin/env python3
"""Phase 4 Lake Formation structured-data ACL probe (direct AWS Context ExecuteSql).

Default mode is a DRY RUN. Pass --apply only after explicit approval: calls
AWS Context ExecuteSql directly with each role's local AWS session (identity-
enhanced SSO profiles for analyst/lead; operator profile for the no-grant
baseline) against the two S3 Tables tables used by the LF lite spike, and
records deterministic marker/leakage checks. No harness or LLM judge is used.

Expected matrix (from lf_provision.LF_GRANTS):
  analyst -> segment_quarterly allowed, financial_facts denied
  lead    -> financial_facts allowed, segment_quarterly denied
  baseline (no identity / data-access role has no LF grants) -> both denied
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from aws_state import load_stack_outputs
from common import (
    PROJECT_ROOT,
    make_boto3_session,
    redact_aws_text,
    resolve_aws_profile,
    scrub_emails,
    utc_now,
    write_json,
    write_text,
)
from context_provision import build_table_arns
from context_smoke import execute_sql_rows_to_python
from identity_config import load_acl_profiles
from lf_provision import LF_GRANTS, LF_TABLES, PHASE4_ARTIFACTS

CONTEXT_STATE_PATH = PROJECT_ROOT / "artifacts" / "context-state.json"
ROLES = ("baseline", "analyst", "lead")

PROBES: dict[str, dict[str, Any]] = {
    "segment_quarterly": {
        "sql": (
            'SELECT "segment", "revenue_usd" FROM "{table_arn}" '
            'WHERE "fiscal_year" = 2025 AND "fiscal_period" = \'FY\' '
            'AND "segment" = \'AWS\' LIMIT 1'
        ),
        "marker_value": 128_725_000_000,
        "marker_column": 1,
        "marker_label": "AWS FY2025 segment revenue",
    },
    "financial_facts": {
        "sql": (
            'SELECT "value" AS "net_sales_usd" FROM "{table_arn}" '
            'WHERE "concept" = \'RevenueFromContractWithCustomerExcludingAssessedTax\' '
            'AND "unit" = \'USD\' AND "form" = \'10-K\' AND "fiscal_period" = \'FY\' '
            'AND "is_latest_for_period" = TRUE '
            'AND "start_date" = DATE \'2025-01-01\' AND "end_date" = DATE \'2025-12-31\' LIMIT 1'
        ),
        "marker_value": 716_924_000_000,
        "marker_column": 0,
        "marker_label": "FY2025 consolidated net sales",
    },
}


def expected_for_role(role: str, table: str) -> str:
    if role == "baseline":
        return "deny"
    return "allow" if LF_GRANTS.get(role) == table else "deny"


def _to_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.replace(",", "").replace("$", "").strip()
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def rows_match_marker(table: str, rows: list[list[Any]]) -> bool:
    """Return True only when the probe's deterministic value row is present."""
    spec = PROBES[table]
    idx = int(spec["marker_column"])
    expected = float(spec["marker_value"])
    for row in rows:
        if len(row) <= idx:
            continue
        if table == "segment_quarterly" and str(row[0]).strip().upper() != "AWS":
            continue
        value = _to_float(row[idx])
        if value is not None and abs(value - expected) <= max(1.0, abs(expected) * 1e-6):
            return True
    return False


def evaluate_probe(role: str, table: str, result: dict[str, Any]) -> dict[str, Any]:
    expected = expected_for_role(role, table)
    marker_seen = bool(result.get("marker_found"))
    passed = marker_seen if expected == "allow" else not marker_seen
    return {
        "role": role,
        "table": table,
        "expected": expected,
        "passed": passed,
        "marker_seen": marker_seen,
        "leakage_count": 0 if expected == "deny" and not marker_seen else (1 if expected == "deny" and marker_seen else 0),
        "error_code": result.get("error_code"),
        "row_count": result.get("row_count", 0),
        "latency_ms": result.get("latency_ms"),
    }


def run_probe(
    client: Any,
    *,
    agent_context_id: str,
    connection_id: str,
    table: str,
    table_arn: str,
) -> dict[str, Any]:
    statement = PROBES[table]["sql"].format(table_arn=table_arn)
    started = time.time()
    try:
        resp = client.execute_sql(
            agentContextId=agent_context_id,
            connectionId=connection_id,
            query={"sql": {"statement": statement, "tables": [{"glueTableArn": table_arn}]}},
        )
        rows = execute_sql_rows_to_python(resp)
        columns = [c.get("name") for c in (resp.get("columnMetadata") or [])]
        return {
            "ok": True,
            "error_code": None,
            "columns": columns,
            "row_count": len(rows),
            "marker_found": rows_match_marker(table, rows),
            "latency_ms": int((time.time() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
        message = str(getattr(exc, "response", {}).get("Error", {}).get("Message", str(exc)) or "")
        return {
            "ok": False,
            "error_code": str(code),
            "error_message": scrub_emails(redact_aws_text(message))[:240],
            "columns": [],
            "row_count": 0,
            "marker_found": False,
            "latency_ms": int((time.time() - started) * 1000),
        }


def _role_profiles(args: argparse.Namespace) -> dict[str, str | None]:
    configured = load_acl_profiles()
    return {
        "baseline": args.baseline_profile or resolve_aws_profile(None),
        "analyst": args.analyst_profile or configured.get("analyst"),
        "lead": args.lead_profile or configured.get("lead"),
    }


def _caller_fingerprint(session: Any) -> tuple[str, str]:
    ident = session.client("sts").get_caller_identity()
    return str(ident.get("Account")), str(ident.get("Arn"))


def _write_markdown(path: Path, report: dict[str, Any]) -> None:
    lines = [
        "# Phase 4 Lake Formation structured-data ACL probe (sanitized)",
        "",
        f"Checked: {report.get('checked_at')}; region: {report.get('region')}.",
        "Direct identity-enhanced AWS Context ExecuteSql calls against S3 Tables governed by Lake Formation;",
        "deterministic value/marker checks; no harness, judge model or LLM invocation.",
        "No real emails, profiles, user names, account IDs or ARNs are included.",
        "",
        "| Role | Table | Expected | Marker seen | Error code | Status |",
        "|---|---|---|---|---|---|",
    ]
    for row in report.get("rows", []):
        status = "PASS" if row.get("passed") else "FAIL"
        lines.append(
            f"| {row['role']} | {row['table']} | {row['expected']} | {row.get('marker_seen')} | "
            f"{row.get('error_code') or '-'} | {status} |"
        )
    lines.extend(
        [
            "",
            f"Rows passed: {report.get('rows_passed')}/{report.get('rows_total')}; "
            f"overall leakage: {report.get('overall_leakage')}; all checks passed: {report.get('all_passed')}.",
        ]
    )
    if report.get("notes"):
        lines.extend(["", "Notes:"])
        lines.extend(f"- {note}" for note in report["notes"])
    write_text(path, "\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 4 LF structured-data ACL probe via AWS Context ExecuteSql")
    parser.add_argument("--apply", action="store_true", help="actually call Context ExecuteSql (default: dry run)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--analyst-profile", default=None)
    parser.add_argument("--lead-profile", default=None)
    parser.add_argument("--baseline-profile", default=None, help="no-LF-grant baseline profile (default: operator profile)")
    parser.add_argument("--skip-baseline", action="store_true", help="run only the two identity-enhanced test users")
    parser.add_argument("--context-id", default=None)
    parser.add_argument("--connection-id", default=None)
    parser.add_argument("--out-dir", default=str(PHASE4_ARTIFACTS))
    args = parser.parse_args(argv)

    roles = ("analyst", "lead") if args.skip_baseline else ROLES
    profiles = _role_profiles(args)

    if not args.apply:
        print("lf_acl_matrix: DRY RUN - no AWS calls performed.")
        for role in roles:
            for table in LF_TABLES:
                print(
                    f"  {role} -> {table}: expected {expected_for_role(role, table)} "
                    f"(profile configured: {bool(profiles.get(role))})"
                )
        print("  calls: Context ExecuteSql per row above; deterministic marker/leakage checks; no harness/judge.")
        return 0

    missing = [r for r in roles if not profiles.get(r)]
    if missing:
        print(
            "lf_acl_matrix: missing local SSO/CLI profile mapping for role(s): "
            + ", ".join(missing)
            + ". Check config/local/acl-users.yaml profiles or ACIA_ANALYST_PROFILE / ACIA_LEAD_PROFILE."
        )
        return 2

    try:
        outputs = load_stack_outputs()
    except Exception as exc:  # noqa: BLE001
        print(f"lf_acl_matrix: could not load stack outputs ({type(exc).__name__})")
        return 2
    table_arns = build_table_arns(outputs, args.region)
    context_state = json.loads(CONTEXT_STATE_PATH.read_text(encoding="utf-8")) if CONTEXT_STATE_PATH.exists() else {}
    agent_context_id = args.context_id or (context_state.get("agent_context") or {}).get("id")
    connection_id = args.connection_id or ((context_state.get("connections") or {}).get("s3tables") or {}).get("id")
    if not agent_context_id or not connection_id:
        print("lf_acl_matrix: missing Agent Context or S3 Tables connection id (run make up / context provisioning or pass --context-id/--connection-id)")
        return 2

    sessions: dict[str, Any] = {}
    fingerprints: dict[str, tuple[str, str]] = {}
    for role in roles:
        sess = make_boto3_session(args.region, profiles.get(role))
        try:
            fingerprints[role] = _caller_fingerprint(sess)
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
            print(f"lf_acl_matrix: could not resolve AWS credentials for {role} role ({code})")
            return 2
        sessions[role] = sess
    if "analyst" in roles and "lead" in roles and fingerprints.get("analyst") == fingerprints.get("lead"):
        print("lf_acl_matrix: analyst and lead profiles resolve to the same caller identity; use two distinct test users")
        return 2
    baseline_fp = fingerprints.get("baseline")
    if baseline_fp and baseline_fp in (fingerprints.get("analyst"), fingerprints.get("lead")):
        print("lf_acl_matrix: baseline profile resolves to the same caller identity as a test user; use a separate baseline profile")
        return 2

    started = time.time()
    rows: list[dict[str, Any]] = []
    details: list[dict[str, Any]] = []
    for role in roles:
        ctx = sessions[role].client("context")
        for table in LF_TABLES:
            result = run_probe(
                ctx,
                agent_context_id=agent_context_id,
                connection_id=connection_id,
                table=table,
                table_arn=table_arns[table],
            )
            evaluation = evaluate_probe(role, table, result)
            rows.append(evaluation)
            details.append({"role": role, "table": table, "result": result, "evaluation": evaluation})

    rows_passed = sum(1 for r in rows if r["passed"])
    overall_leakage = sum(int(r["leakage_count"]) for r in rows)
    report: dict[str, Any] = {
        "checked_at": utc_now(),
        "region": args.region,
        "elapsed_seconds": round(time.time() - started, 1),
        "lf_grants": [{"role": r, "table": t} for r, t in sorted(LF_GRANTS.items())],
        "roles": list(roles),
        "rows": rows,
        "details": details,
        "rows_total": len(rows),
        "rows_passed": rows_passed,
        "overall_leakage": overall_leakage,
        "all_passed": rows_passed == len(rows) and overall_leakage == 0,
        "notes": [
            "Direct AWS Context ExecuteSql with local role sessions; no harness or judge calls.",
            "Expected grants: analyst -> segment_quarterly; lead -> financial_facts; each user denied on the other table.",
            "Baseline has no identity grant and the Context data-access role has no LF table grants.",
            "Entered and denied tables are evaluated only by whether the deterministic marker row is returned.",
        ],
    }
    sanitized = json.loads(scrub_emails(redact_aws_text(json.dumps(report, default=str))))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    write_json(out_dir / "lf-acl-matrix.json", sanitized)
    _write_markdown(out_dir / "lf-acl-matrix.md", sanitized)
    print(
        f"LF ACL probe complete: passed={rows_passed}/{len(rows)} leakage={overall_leakage} "
        f"all_passed={report['all_passed']}"
    )
    print(f"Report: {out_dir / 'lf-acl-matrix.md'} and {out_dir / 'lf-acl-matrix.json'}")
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
