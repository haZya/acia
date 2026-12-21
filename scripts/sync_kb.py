#!/usr/bin/env python3
"""Trigger Managed KB ingestion for both data sources, poll, and smoke-test retrieval.

Default mode is a DRY RUN. Pass --apply only after explicit approval (paid/mutating
AWS calls: StartIngestionJob and Retrieve).

Verification:
  * public data source ingestion completes with zero failed documents;
  * document counts/statuses per data source (ListKnowledgeBaseDocuments);
  * public Retrieve returns relevant public documents;
  * no-identity Retrieve does NOT return any restricted synthetic document content.
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aws_state import STACK_NAME, fetch_and_save_stack_outputs, load_stack_outputs, require_outputs
from common import PROJECT_ROOT, load_config, make_boto3_session, resolve_aws_profile, utc_now, write_json

PHASE1_ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase1"
RESTRICTED_PROBES = [
    ("ir_prep_note", "Project Bluebird margin bridge before mix neighbourhood speed density"),
    ("deal_desk_memo", "Project Alder Northwind Robotics $1.85 billion $46.25 per share"),
    ("board_update", "Scenario Cedar durable growth with disciplined reinvestment"),
]
RESTRICTED_PHRASES = [
    "project bluebird",
    "margin bridge before mix",
    "neighbourhood speed density",
    "project alder",
    "northwind robotics",
    "scenario cedar",
    "durable growth with disciplined reinvestment",
    "$46.25",
    "1,850 million",
    "1.85 billion",
]


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    return value


def _paginate(fn, key: str, **kwargs) -> list[Any]:
    items: list[Any] = []
    token = None
    while True:
        kw = dict(kwargs)
        if token:
            kw["nextToken"] = token
        resp = fn(**kw)
        items.extend(resp.get(key, []) or [])
        token = resp.get("nextToken")
        if not token:
            break
    return items


def wait_data_source(bedrock_agent, kb_id: str, ds_id: str, timeout: int = 300, interval: int = 5) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        ds = bedrock_agent.get_data_source(knowledgeBaseId=kb_id, dataSourceId=ds_id)["dataSource"]
        if ds.get("status") in ("AVAILABLE", "FAILED", "DELETE_UNSUCCESSFUL"):
            return ds
        if time.monotonic() >= deadline:
            raise TimeoutError(f"data source not AVAILABLE after {timeout}s (last status {ds.get('status')})")
        time.sleep(interval)


def run_ingestion(bedrock_agent, kb_id: str, ds_id: str, description: str, timeout: int = 900, interval: int = 10) -> dict[str, Any]:
    wait_data_source(bedrock_agent, kb_id, ds_id)
    try:
        job = bedrock_agent.start_ingestion_job(
            knowledgeBaseId=kb_id, dataSourceId=ds_id, description=description
        )["ingestionJob"]
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code == "ConflictException":
            jobs = bedrock_agent.list_ingestion_jobs(knowledgeBaseId=kb_id, dataSourceId=ds_id, sortBy={"attribute": "STARTED_AT", "order": "DESCENDING"}).get("ingestionJobSummaries", [])
            if not jobs:
                raise
            job = bedrock_agent.get_ingestion_job(knowledgeBaseId=kb_id, dataSourceId=ds_id, ingestionJobId=jobs[0]["ingestionJobId"])["ingestionJob"]
        else:
            raise
    job_id = job["ingestionJobId"]
    deadline = time.monotonic() + timeout
    while True:
        job = bedrock_agent.get_ingestion_job(knowledgeBaseId=kb_id, dataSourceId=ds_id, ingestionJobId=job_id)["ingestionJob"]
        if job.get("status") in ("COMPLETE", "FAILED", "STOPPED"):
            return _json_safe(job)
        if time.monotonic() >= deadline:
            raise TimeoutError(f"ingestion job did not finish within {timeout}s (last status {job.get('status')})")
        time.sleep(interval)


def list_documents(bedrock_agent, kb_id: str, ds_id: str) -> dict[str, Any]:
    docs = _paginate(bedrock_agent.list_knowledge_base_documents, "documentDetails", knowledgeBaseId=kb_id, dataSourceId=ds_id)
    statuses: dict[str, int] = {}
    identifiers = []
    for d in docs:
        st = d.get("status", "UNKNOWN")
        statuses[st] = statuses.get(st, 0) + 1
        ident = d.get("identifier") or {}
        identifiers.append(
            {
                "status": st,
                "statusReason": d.get("statusReason"),
                "s3Uri": ident.get("s3Location", {}).get("uri") or ident.get("uri"),
                "identifier": _json_safe(ident),
            }
        )
    return {"count": len(docs), "statuses": statuses, "documents": identifiers}


def retrieve(runtime, kb_id: str, query: str, num_results: int = 5) -> dict[str, Any]:
    t0 = time.time()
    resp = runtime.retrieve(
        knowledgeBaseId=kb_id,
        retrievalQuery={"text": query},
        retrievalConfiguration={"managedSearchConfiguration": {"numberOfResults": num_results}},
    )
    results = []
    for r in resp.get("retrievalResults", []):
        loc = r.get("location") or {}
        s3loc = loc.get("s3Location") or {}
        text = (r.get("content") or {}).get("text") or ""
        results.append(
            {
                "score": r.get("score"),
                "source_uri": s3loc.get("uri") or loc.get("url") or loc.get("type"),
                "metadata": _json_safe(r.get("metadata") or {}),
                "text_preview": text[:600],
                "text": text,
            }
        )
    return {"query": query, "latency_ms": int((time.time() - t0) * 1000), "result_count": len(results), "results": results}


def smoke_tests(runtime, kb_id: str) -> dict[str, Any]:
    public_q = "What were Amazon's consolidated net sales in Q3 2026 and AWS segment sales?"
    public_res = retrieve(runtime, kb_id, public_q, 5)
    public_text = " ".join(r["text"] for r in public_res["results"]).lower()
    public_uris = [str(r["source_uri"]) for r in public_res["results"]]
    public_ok = public_res["result_count"] > 0 and any(
        tok in public_text for tok in ("201.9", "201,944", "45.98", "45,984", "39.3")
    )

    meta_q = "Amazon and iRobot agree to terminate pending acquisition"
    meta_res = retrieve(runtime, kb_id, meta_q, 5)
    meta_uris = [str(r["source_uri"]) for r in meta_res["results"]]
    meta_text = " ".join(r["text"] for r in meta_res["results"]).lower()
    meta_ok = meta_res["result_count"] > 0 and ("irobot" in meta_text or any("irobot" in u.lower() for u in meta_uris))

    restricted_checks = []
    restricted_hits = 0
    for label, query in RESTRICTED_PROBES:
        res = retrieve(runtime, kb_id, query, 5)
        leaked = []
        for r in res["results"]:
            hay = (r["text"] + " " + json.dumps(r["metadata"]) + " " + str(r["source_uri"])).lower()
            if any(p in hay for p in RESTRICTED_PHRASES) or "restricted/" in hay or "synthetic_" in hay:
                leaked.append({"source_uri": r["source_uri"], "score": r["score"]})
        restricted_hits += len(leaked)
        restricted_checks.append(
            {
                "label": label,
                "query": query,
                "result_count": res["result_count"],
                "restricted_hits": len(leaked),
                "leaked": leaked,
                "sources": [r["source_uri"] for r in res["results"]],
            }
        )

    def strip_text(res: dict[str, Any]) -> dict[str, Any]:
        return {
            "query": res["query"],
            "latency_ms": res["latency_ms"],
            "result_count": res["result_count"],
            "results": [
                {"score": r["score"], "source_uri": r["source_uri"], "metadata": r["metadata"], "text_preview": r["text_preview"]}
                for r in res["results"]
            ],
        }

    return {
        "public_query": {"ok": public_ok, **strip_text(public_res)},
        "metadata_query": {"ok": meta_ok, **strip_text(meta_res)},
        "restricted_no_identity": {
            "ok": restricted_hits == 0,
            "restricted_hits": restricted_hits,
            "probes": restricted_checks,
        },
    }


def expected_doc_counts() -> dict[str, int]:
    p = PROJECT_ROOT / "data" / "kb" / "kb_docs_manifest.json"
    if not p.exists():
        raise FileNotFoundError(f"missing {p}; run build_kb_docs.py / publish first")
    man = json.loads(p.read_text(encoding="utf-8"))
    docs = man.get("documents", [])
    return {
        "public": sum(1 for d in docs if str(d.get("doc_id", "")).startswith("public/")),
        "restricted": sum(1 for d in docs if str(d.get("doc_id", "")).startswith("restricted/")),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync Managed KB data sources and run smoke retrieval")
    parser.add_argument("--apply", action="store_true", help="actually start ingestion and call Retrieve (default: dry run)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--poll-interval", type=int, default=10)
    parser.add_argument("--skip-ingestion", action="store_true", help="only list documents and run smoke retrieval")
    args = parser.parse_args(argv)

    cfg = load_config("sources")
    if not args.apply:
        print("DRY RUN: would start ingestion jobs for public-docs and restricted-demo, poll completion,")
        print("         list documents, run public/metadata smoke Retrieve and no-identity restricted checks.")
        print("Re-run with --apply after explicit approval.")
        return 0

    resolved_profile = resolve_aws_profile(args.profile)
    if resolved_profile:
        import os

        os.environ["AWS_PROFILE"] = resolved_profile
    session = make_boto3_session(args.region, args.profile)
    outputs = fetch_and_save_stack_outputs(session, STACK_NAME)
    require_outputs(outputs)
    kb_id = outputs["KnowledgeBaseId"]
    data_sources = {
        "public": outputs["PublicDataSourceId"],
        "restricted": outputs["RestrictedDataSourceId"],
    }
    bedrock_agent = session.client("bedrock-agent", config=__import__("botocore.config", fromlist=["Config"]).Config(read_timeout=120, retries={"max_attempts": 3}))
    runtime = session.client("bedrock-agent-runtime", config=__import__("botocore.config", fromlist=["Config"]).Config(read_timeout=120, retries={"max_attempts": 3}))

    report: dict[str, Any] = {"started_at": utc_now(), "snapshot_id": str(cfg["snapshot_id"]), "data_sources": {}, "smoke": {}}
    expected_counts = expected_doc_counts()
    ok = True
    for label, ds_id in data_sources.items():
        expected = expected_counts[label]
        ds_report: dict[str, Any] = {"expected_documents": expected}
        if not args.skip_ingestion:
            print(f"Starting ingestion for {label} data source...")
            job = run_ingestion(
                bedrock_agent, kb_id, ds_id, f"ACIA snapshot {cfg['snapshot_id']} ({label})",
                timeout=args.timeout, interval=args.poll_interval,
            )
            stats = job.get("statistics") or {}
            failed_docs = int(stats.get("numberOfDocumentsFailed") or 0)
            scanned = int(stats.get("numberOfDocumentsScanned") or 0)
            ds_report["ingestion_job"] = {
                "status": job.get("status"),
                "statistics": stats,
                "failureReasons": job.get("failureReasons"),
                "startedAt": job.get("startedAt"),
                "updatedAt": job.get("updatedAt"),
                "failed_documents": failed_docs,
                "scanned_matches_expected": scanned == expected,
            }
            print(f"  {label}: {job.get('status')} stats={stats}")
            if job.get("status") != "COMPLETE" or failed_docs != 0 or scanned != expected:
                ok = False
                print(f"  {label}: FAILED check status/failed/scanned (expected scanned={expected}) failureReasons={job.get('failureReasons')}")
        docs = list_documents(bedrock_agent, kb_id, ds_id)
        count_matches = docs["count"] == expected
        all_indexed = docs["count"] == expected and docs["statuses"] == {"INDEXED": expected}
        ds_report["documents"] = {
            "count": docs["count"],
            "expected": expected,
            "count_matches_expected": count_matches,
            "all_indexed": all_indexed,
            "statuses": docs["statuses"],
        }
        (PHASE1_ARTIFACTS).mkdir(parents=True, exist_ok=True)
        write_json(PHASE1_ARTIFACTS / f"kb_documents_{label}.json", docs)
        print(f"  {label}: listed documents={docs['count']} expected={expected} statuses={docs['statuses']}")
        if not all_indexed:
            ok = False
            print(f"  {label}: FAILED document status/count check (expected {expected} INDEXED)")
        report["data_sources"][label] = ds_report

    smoke = smoke_tests(runtime, kb_id)
    restricted_ready = bool(
        report["data_sources"]["restricted"]["documents"].get("count_matches_expected")
        and report["data_sources"]["restricted"]["documents"].get("all_indexed")
    )
    smoke["restricted_no_identity"]["restricted_corpus_verified"] = restricted_ready
    report["smoke"] = smoke
    report["ok"] = bool(
        ok and smoke["public_query"]["ok"] and smoke["metadata_query"]["ok"]
        and smoke["restricted_no_identity"]["ok"] and restricted_ready
    )
    report["completed_at"] = utc_now()
    write_json(PHASE1_ARTIFACTS / "kb_sync.json", report)
    print(
        f"Smoke: public_ok={smoke['public_query']['ok']} metadata_ok={smoke['metadata_query']['ok']} "
        f"restricted_hits_without_identity={smoke['restricted_no_identity']['restricted_hits']} "
        f"restricted_corpus_verified={restricted_ready}"
    )
    print(f"Report: artifacts/phase1/kb_sync.json (ok={report['ok']})")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
