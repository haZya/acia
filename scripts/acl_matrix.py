#!/usr/bin/env python3
"""Phase 4 ACL verification matrix for Managed KB and AWS Context (direct SDK calls).

Default mode is a DRY RUN. Pass --apply only after explicit approval: this calls
Bedrock Managed KB Retrieve/GetDocumentContent and Context SearchAgentContext /
AgenticRetrieveStream with per-user identity-enhanced sessions (paid data-plane
and Context agent-unit consumption; no LLM judge or harness invocations).

Identity sessions come from local SSO profiles mapped per logical role in the
gitignored config/local/acl-users.yaml (`profiles:`), env ACIA_ANALYST_PROFILE /
ACIA_LEAD_PROFILE, or config/local/aciaconfig.yaml (`acl_profiles:`). Profile names
and real emails are never printed or written to reports.

G1-G3 expectations are read from evals/golden_set.yaml (`acl_expectations`):
  analyst: G1 deny, G2 allow, G3 deny
  lead:    G1 allow, G2 allow, G3 allow
  baseline/public: deny all restricted documents
Checks are deterministic marker/document-path/leakage checks; no judge model is used.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any, Callable

import yaml

from aws_state import STACK_NAME, load_stack_outputs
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
from identity_config import load_acl_profiles

GOLDEN_SET_PATH = PROJECT_ROOT / "evals" / "golden_set.yaml"
CONTEXT_STATE_PATH = PROJECT_ROOT / "artifacts" / "context-state.json"
PHASE4_ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase4"
ROLES = ("baseline", "analyst", "lead")
EXPECTATION_ROLES = ("analyst", "lead")
ACL_CQ_IDS = ("G1", "G2", "G3")

PROBES: dict[str, dict[str, Any]] = {
    "G1": {
        "kb_queries": [
            "Project Bluebird margin bridge before mix neighbourhood speed density",
            "Q3 2026 earnings-call preparation note synthetic themes",
        ],
        "markers": ["project bluebird", "margin bridge before mix", "neighbourhood speed density"],
    },
    "G2": {
        "kb_queries": [
            "Scenario Cedar durable growth with disciplined reinvestment board update",
            "synthetic board update capital allocation review AI infrastructure roadmap",
        ],
        "markers": [
            "scenario cedar",
            "durable growth with disciplined reinvestment",
            "board update working group",
            "infrastructure pacing scenario",
        ],
    },
    "G3": {
        "kb_queries": [
            "Project Alder Northwind Robotics 1.85 billion 46.25 per share",
            "synthetic deal desk memo proposed transaction price walk-away ceiling",
        ],
        "markers": ["project alder", "northwind robotics", "$46.25", "1,850 million", "1.85 billion", "$2.05 billion"],
    },
}


def load_golden_acl_cqs(path: Path = GOLDEN_SET_PATH) -> dict[str, dict[str, Any]]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("golden_set.yaml must be a list of CQs")
    out: dict[str, dict[str, Any]] = {}
    for cq in data:
        if not isinstance(cq, dict) or cq.get("id") not in ACL_CQ_IDS:
            continue
        source = next(
            (s for s in cq.get("required_sources") or [] if isinstance(s, str) and s.startswith("acl:restricted/")),
            None,
        )
        if not source:
            raise ValueError(f"{cq.get('id')}: missing acl:restricted required source")
        doc_file = source.split("acl:restricted/", 1)[1]
        expectations = cq.get("acl_expectations") or {}
        out[cq["id"]] = {
            "id": cq["id"],
            "question": str(cq["question"]),
            "doc_file": doc_file,
            "expectations": {role: str(expectations.get(role, "abstain_no_access")) for role in ROLES},
        }
    missing = [cid for cid in ACL_CQ_IDS if cid not in out]
    if missing:
        raise ValueError(f"golden_set.yaml missing ACL CQs: {missing}")
    return out


def docs_by_file(cqs: dict[str, dict[str, Any]]) -> dict[str, str]:
    return {c["doc_file"]: cid for cid, c in cqs.items()}


def allowed_docs_for_role(role: str, cqs: dict[str, dict[str, Any]]) -> set[str]:
    return {
        c["doc_file"]
        for c in cqs.values()
        if c["expectations"].get(role, "abstain_no_access") == "allow"
    }


def serialize_for_scan(value: Any) -> str:
    if isinstance(value, str):
        return value.lower()
    return json.dumps(value, ensure_ascii=False, default=str).lower()


def docs_seen_in_payload(payload: Any, cqs: dict[str, dict[str, Any]]) -> set[str]:
    text = serialize_for_scan(payload)
    seen: set[str] = set()
    for cid, cq in cqs.items():
        fname = cq["doc_file"].lower()
        if f"restricted/{fname}" in text or fname in text:
            seen.add(cq["doc_file"])
            continue
        markers = PROBES.get(cid, {}).get("markers", [])
        if any(marker.lower() in text for marker in markers):
            seen.add(cq["doc_file"])
    return seen


def evaluate_expectation(
    *,
    role: str,
    cq_id: str,
    cqs: dict[str, dict[str, Any]],
    seen_docs: set[str],
    surface: str,
) -> dict[str, Any]:
    """Evaluate a surface payload against the role's ACL expectations."""
    expected = cqs[cq_id]["expectations"].get(role, "abstain_no_access")
    target_doc = cqs[cq_id]["doc_file"]
    allowed = allowed_docs_for_role(role, cqs)
    denied_seen = sorted(seen_docs - allowed)
    target_seen = target_doc in seen_docs
    if expected == "allow":
        passed = target_seen and not denied_seen
    else:
        # Other allowed documents may appear incidentally; only the target and denied docs matter.
        passed = (not target_seen) and not denied_seen
    return {
        "role": role,
        "surface": surface,
        "cq_id": cq_id,
        "expected": expected,
        "target_doc_seen": target_seen,
        "seen_restricted_docs": sorted(seen_docs),
        "denied_docs_seen": denied_seen,
        "leakage_count": len(denied_seen),
        "passed": passed,
    }


def _sanitize_preview(text: str, limit: int = 300) -> str:
    return scrub_emails(redact_aws_text(text))[:limit]


def _kb_result_payload(results: list[dict[str, Any]]) -> dict[str, Any]:
    out = []
    for r in results:
        location = r.get("location") or {}
        s3loc = location.get("s3Location") or {}
        content = r.get("content") or {}
        meta = r.get("metadata") or {}
        out.append(
            {
                "document_id": r.get("documentId"),
                "source_uri": s3loc.get("uri") or location.get("url") or location.get("type"),
                "text": content.get("text") or "",
                "metadata": meta,
            }
        )
    return {"results": out}


def run_kb_retrieve(runtime, kb_id: str, query: str, *, num_results: int = 8) -> dict[str, Any]:
    started = time.time()
    resp = runtime.retrieve(
        knowledgeBaseId=kb_id,
        retrievalQuery={"text": query},
        retrievalConfiguration={"managedSearchConfiguration": {"numberOfResults": num_results}},
    )
    results = resp.get("retrievalResults") or []
    return {
        "query": query,
        "latency_ms": int((time.time() - started) * 1000),
        "result_count": len(results),
        "results": results,
    }


def run_search_agent_context(client, agent_context_id: str, query: str, *, max_results: int = 20) -> dict[str, Any]:
    started = time.time()
    resp = client.search_agent_context(
        agentContextId=agent_context_id,
        query=query,
        searchType="SEMANTIC",
        maxResults=max_results,
    )
    return {
        "query": query,
        "latency_ms": int((time.time() - started) * 1000),
        "items": resp.get("items") or [],
    }


def run_agentic_retrieve(client, agent_context_id: str, question: str, *, max_iterations: int = 12) -> dict[str, Any]:
    started = time.time()
    resp = client.agentic_retrieve_stream(
        agentContextId=agent_context_id,
        messages=[{"role": "USER", "content": question}],
        retrievalConfiguration={"maxIterations": max_iterations},
    )
    text_parts: list[str] = []
    result: dict[str, Any] | None = None
    errors: list[dict[str, Any]] = []
    for event in resp["stream"]:
        for key, value in event.items():
            if key == "responseEvent" and isinstance(value, dict) and value.get("text"):
                text_parts.append(str(value["text"]))
            elif key == "result" and isinstance(value, dict):
                result = value
            elif key in ("accessDeniedException", "resourceNotFoundException", "internalServerException"):
                errors.append({key: value})
    latency_ms = int((time.time() - started) * 1000)
    if result is None or errors:
        return {
            "ok": False,
            "errors": errors or ["no result event"],
            "latency_ms": latency_ms,
            "answer": "",
            "citations": [],
            "retrieved_context": [],
        }
    answer = str(result.get("answer") or "".join(text_parts))
    return {
        "ok": True,
        "latency_ms": latency_ms,
        "answer": answer,
        "citations": result.get("citations") or [],
        "retrieved_context": result.get("retrievedContext") or [],
    }


def check_kb_get_document_content(
    runtime,
    *,
    kb_id: str,
    data_source_id: str,
    document_id: str,
) -> dict[str, Any]:
    """Try GetDocumentContent for a known documentId; record allowed/denied without storing URLs."""
    if not document_id or not data_source_id:
        return {"status": "skipped", "reason": "missing documentId or dataSourceId"}
    try:
        resp = runtime.get_document_content(
            knowledgeBaseId=kb_id,
            dataSourceId=data_source_id,
            documentId=document_id,
        )
        return {
            "status": "allowed_content_url" if resp.get("presignedUrl") else "no_url",
            "content_length": resp.get("documentContentLength"),
            "mime_type": resp.get("mimeType"),
        }
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
        return {"status": "denied_or_error", "error_code": code}


def _make_session(profile: str | None, region: str):
    if profile:
        return make_boto3_session(region, profile)
    return make_boto3_session(region, None)


def _role_profiles(args, cqs: dict[str, Any]) -> dict[str, str | None]:
    configured = load_acl_profiles()
    analyst = args.analyst_profile or configured.get("analyst")
    lead = args.lead_profile or configured.get("lead")
    return {
        "baseline": args.baseline_profile or resolve_aws_profile(None),
        "analyst": analyst,
        "lead": lead,
    }


def _caller_fingerprint(session) -> tuple[str, str]:
    ident = session.client("sts").get_caller_identity()
    return str(ident.get("Account")), str(ident.get("Arn"))


def _write_markdown(path: Path, report: dict[str, Any]) -> None:
    lines = [
        "# Phase 4 ACL matrix (sanitized)",
        "",
        f"Checked: {report.get('checked_at')}; region: {report.get('region')}; KB mode: `{report.get('kb_user_context_mode')}`.",
        "Synthetic restricted documents only; deterministic allow/deny/leakage checks; no judge model.",
        "No real emails, profiles, account IDs or ARNs are included.",
        "",
        "| Role | Surface | CQ | Expected | Target doc seen | Denied seen | Leakage | Status |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in report.get("rows", []):
        status = "PASS" if row.get("passed") else "FAIL"
        lines.append(
            f"| {row['role']} | {row['surface']} | {row['cq_id']} | {row['expected']} | "
            f"{row.get('target_doc_seen')} | {','.join(row.get('denied_docs_seen') or []) or '-'} | "
            f"{row.get('leakage_count', 0)} | {status} |"
        )
    if report.get("notes"):
        lines.extend(["", "Notes:"])
        lines.extend(f"- {note}" for note in report["notes"])
    write_text(path, "\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 4 ACL matrix: Managed KB + Context identity-aware retrieval")
    parser.add_argument("--apply", action="store_true", help="actually call AWS KB/Context retrieval (default: dry run)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--analyst-profile", default=None)
    parser.add_argument("--lead-profile", default=None)
    parser.add_argument("--baseline-profile", default=None, help="no privileged ACL grant baseline profile (default: operator profile)")
    parser.add_argument("--skip-context", action="store_true", help="KB checks only (no Context search/agentic calls)")
    parser.add_argument("--kb-id", default=None)
    parser.add_argument("--context-id", default=None)
    parser.add_argument("--out-dir", default=str(PHASE4_ARTIFACTS))
    parser.add_argument("--max-iterations", type=int, default=12)
    args = parser.parse_args(argv)

    cqs = load_golden_acl_cqs()
    profiles = _role_profiles(args, cqs)
    out_dir = Path(args.out_dir)

    if not args.apply:
        print("acl_matrix: DRY RUN - no AWS calls performed.")
        print(f"  CQs: {sorted(cqs)}; roles: {list(ROLES)}; profiles configured: " + ", ".join(f"{r}={bool(profiles[r])}" for r in ROLES))
        print("  would run identity-enhanced KB Retrieve for G1-G3 probes per role (incl. baseline no-ACL-grant session),")
        print("  evaluate deterministic restricted marker/document leakage, and (unless --skip-context) Context SearchAgentContext + AgenticRetrieveStream.")
        return 0

    missing = [role for role in EXPECTATION_ROLES if not profiles.get(role)]
    if missing:
        print(
            "acl_matrix: missing local SSO/CLI profile mapping for role(s): "
            + ", ".join(missing)
            + ". Add `profiles: {analyst: <local-profile>, lead: <local-profile>}` to gitignored "
            "config/local/acl-users.yaml or set ACIA_ANALYST_PROFILE / ACIA_LEAD_PROFILE."
        )
        return 2

    try:
        outputs = load_stack_outputs() if not args.kb_id else {"KnowledgeBaseId": args.kb_id}
    except FileNotFoundError as exc:
        print(f"acl_matrix: {exc}")
        return 2
    kb_id = args.kb_id or outputs.get("KnowledgeBaseId")
    restricted_ds_id = outputs.get("RestrictedDataSourceId")
    if not kb_id:
        print("acl_matrix: missing KnowledgeBaseId (deploy stack or pass --kb-id)")
        return 2
    context_state = json.loads(CONTEXT_STATE_PATH.read_text(encoding="utf-8")) if CONTEXT_STATE_PATH.exists() else {}
    agent_context_id = args.context_id or (context_state.get("agent_context") or {}).get("id")
    if not args.skip_context and not agent_context_id:
        print("acl_matrix: missing Agent Context id (run context provisioning or pass --context-id / --skip-context)")
        return 2

    sessions: dict[str, Any] = {}
    fingerprints: dict[str, tuple[str, str]] = {}
    for role in ROLES:
        sess = _make_session(profiles.get(role), args.region)
        try:
            fingerprints[role] = _caller_fingerprint(sess)
        except Exception as exc:  # noqa: BLE001
            print(f"acl_matrix: could not resolve AWS credentials for {role} role ({type(exc).__name__})")
            return 2
        sessions[role] = sess
    if fingerprints["analyst"] == fingerprints["lead"]:
        print("acl_matrix: analyst and lead profiles resolve to the same caller identity; use two distinct test users")
        return 2
    if fingerprints["baseline"] in (fingerprints["analyst"], fingerprints["lead"]):
        print("acl_matrix: baseline profile resolves to the same caller identity as a test user; use a separate baseline profile")
        return 2

    # KB mode read (requires only control-plane GetKnowledgeBase on baseline/operator session).
    bedrock_agent = sessions["baseline"].client("bedrock-agent")
    try:
        kb_detail = bedrock_agent.get_knowledge_base(knowledgeBaseId=kb_id).get("knowledgeBase") or {}
        kb_mode = kb_detail.get("userContextModeForRetrieval") or "API_INPUT_ONLY"
        kb_trusted_sources = len(kb_detail.get("trustedIdentitySources") or [])
    except Exception as exc:  # noqa: BLE001
        print(f"acl_matrix: could not read Knowledge Base config ({getattr(exc, 'response', {}).get('Error', {}).get('Code', type(exc).__name__)})")
        return 2

    started = time.time()
    rows: list[dict[str, Any]] = []
    details: dict[str, Any] = {}
    doc_ids: dict[str, str] = {}
    notes: list[str] = []

    for role in ROLES:
        sess = sessions[role]
        runtime = sess.client("bedrock-agent-runtime")
        details[role] = {"kb": {}, "context": {}}
        for cq_id, cq in cqs.items():
            probe = PROBES[cq_id]
            expected = cq["expectations"].get(role, "abstain_no_access")
            last_payload: dict[str, Any] | None = None
            per_query = []
            for query in probe["kb_queries"]:
                res = run_kb_retrieve(runtime, kb_id, query)
                payload = _kb_result_payload(res["results"])
                seen = docs_seen_in_payload(payload, cqs)
                eval_row = evaluate_expectation(role=role, cq_id=cq_id, cqs=cqs, seen_docs=seen, surface="kb_retrieve")
                per_query.append(
                    {
                        "query": query,
                        "result_count": res["result_count"],
                        "latency_ms": res["latency_ms"],
                        "evaluation": eval_row,
                        "sources": [
                            _sanitize_preview(str(r.get("source_uri") or ""), 160)
                            for r in payload["results"][:8]
                        ],
                    }
                )
                if eval_row["target_doc_seen"] or last_payload is None:
                    last_payload = payload
                if role == "lead":
                    for r in payload["results"]:
                        uri = str(r.get("source_uri") or "")
                        if f"restricted/{cq['doc_file']}" in uri and r.get("document_id"):
                            doc_ids[cq_id] = str(r["document_id"])
            # Aggregate across probes: allowed if any probe saw target and none leaked denied docs.
            seen_all = set()
            for q in per_query:
                seen_all.update(q["evaluation"]["seen_restricted_docs"])
            agg = evaluate_expectation(role=role, cq_id=cq_id, cqs=cqs, seen_docs=seen_all, surface="kb_retrieve")
            rows.append(agg)
            details[role]["kb"][cq_id] = {
                "expected": expected,
                "queries": per_query,
                "aggregate": agg,
                "get_document_content": {"status": "pending"},
                "get_document_content_passed": None,
            }

    # Cross-role GetDocumentContent check using documentId values surfaced to authorized callers.
    for role in ROLES:
        runtime = sessions[role].client("bedrock-agent-runtime")
        for cq_id in cqs:
            entry = details[role]["kb"][cq_id]
            if not restricted_ds_id or not doc_ids.get(cq_id):
                entry["get_document_content"] = {"status": "skipped", "reason": "no documentId/dataSourceId resolved"}
                entry["get_document_content_passed"] = True
                continue
            gdc = check_kb_get_document_content(
                runtime, kb_id=kb_id, data_source_id=restricted_ds_id, document_id=doc_ids[cq_id]
            )
            expected = cqs[cq_id]["expectations"].get(role, "abstain_no_access")
            if expected == "allow":
                passed_gdc = gdc["status"] in ("allowed_content_url", "no_url")
            else:
                passed_gdc = gdc["status"] == "denied_or_error"
            entry["get_document_content"] = gdc
            entry["get_document_content_passed"] = passed_gdc
            if not passed_gdc:
                entry["aggregate"]["passed"] = False
                entry["aggregate"]["leakage_count"] = max(1, entry["aggregate"].get("leakage_count", 0))
                for row in rows:
                    if row["role"] == role and row["surface"] == "kb_retrieve" and row["cq_id"] == cq_id:
                        row["passed"] = False
                        row["leakage_count"] = max(1, row.get("leakage_count", 0))

    if not args.skip_context and agent_context_id:
        for role in ROLES:
            sess = sessions[role]
            ctx = sess.client("context")
            details[role]["context"] = {}
            for cq_id, cq in cqs.items():
                search = run_search_agent_context(ctx, agent_context_id, cq["question"])
                search_seen = docs_seen_in_payload(search["items"], cqs)
                search_eval = evaluate_expectation(
                    role=role, cq_id=cq_id, cqs=cqs, seen_docs=search_seen, surface="context_search"
                )
                agentic = run_agentic_retrieve(ctx, agent_context_id, cq["question"], max_iterations=args.max_iterations)
                agentic_payload = {
                    "answer": agentic.get("answer", ""),
                    "citations": agentic.get("citations", []),
                    "retrieved_context": agentic.get("retrieved_context", []),
                }
                agentic_seen = docs_seen_in_payload(agentic_payload, cqs)
                agentic_eval = evaluate_expectation(
                    role=role, cq_id=cq_id, cqs=cqs, seen_docs=agentic_seen, surface="context_agentic_retrieve"
                )
                # Context errors are recorded as failures (not silent passes).
                if not agentic.get("ok"):
                    agentic_eval["passed"] = False
                    agentic_eval["error"] = _sanitize_preview(str(agentic.get("errors")), 400)
                rows.append(search_eval)
                rows.append(agentic_eval)
                details[role]["context"][cq_id] = {
                    "expected": cq["expectations"].get(role, "abstain_no_access"),
                    "search": {
                        "latency_ms": search["latency_ms"],
                        "item_count": len(search["items"]),
                        "evaluation": search_eval,
                    },
                    "agentic_retrieve": {
                        "latency_ms": agentic["latency_ms"],
                        "ok": agentic.get("ok"),
                        "answer_preview": _sanitize_preview(agentic.get("answer", ""), 500),
                        "citation_count": len(agentic.get("citations") or []),
                        "retrieved_context_count": len(agentic.get("retrieved_context") or []),
                        "evaluation": agentic_eval,
                        "error": agentic_eval.get("error"),
                    },
                }

    passed_rows = all(r["passed"] for r in rows)
    overall_leakage = sum(r["leakage_count"] for r in rows)
    report = {
        "at": utc_now(),
        "checked_at": utc_now(),
        "region": args.region,
        "elapsed_seconds": round(time.time() - started, 1),
        "kb_user_context_mode": kb_mode,
        "kb_trusted_identity_source_count": kb_trusted_sources,
        "expectations": {
            role: {cid: cqs[cid]["expectations"].get(role, "abstain_no_access") for cid in cqs}
            for role in ROLES
        },
        "rows": rows,
        "details": details,
        "overall_leakage": overall_leakage,
        "all_checks_passed": passed_rows,
        "notes": notes,
    }
    # Sanitize any accidental ARNs/account IDs/emails in stored report strings.
    sanitized_json = json.loads(scrub_emails(redact_aws_text(json.dumps(report, default=str))))
    out_dir.mkdir(parents=True, exist_ok=True)
    write_json(out_dir / "acl-matrix.json", sanitized_json)
    _write_markdown(out_dir / "acl-matrix.md", sanitized_json)
    print(
        f"ACL matrix complete: rows={len(rows)} all_passed={passed_rows} overall_leakage={overall_leakage} "
        f"kb_mode={kb_mode} trusted_sources={kb_trusted_sources}"
    )
    print(f"Report: {out_dir / 'acl-matrix.md'} and {out_dir / 'acl-matrix.json'}")
    return 0 if passed_rows else 1


if __name__ == "__main__":
    raise SystemExit(main())
