#!/usr/bin/env python3
"""Run AgentCore Evaluations (batch) on saved harness sessions with golden-set ground truth.

Dry run by default; `--apply` creates a CloudWatch results log group, starts
AgentCore batch evaluation jobs (paid judge model + orchestration tasks), and
polls them to completion.

Reads raw runs from artifacts/eval/<run_id>/ and writes:
  artifacts/eval/<run_id>/scores/agentcore_scores.json
  artifacts/eval/<run_id>/scores/agentcore/<arm>_job.json
  artifacts/eval/<run_id>/scores/agentcore/<arm>_result_events.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from botocore.config import Config
from botocore.exceptions import ClientError

from agentcore_state import load_agentcore_state
from common import (
    PROJECT_ROOT,
    load_config,
    make_boto3_session,
    redact_aws_text,
    utc_now,
    write_json,
)
from context_smoke import load_golden_set
from score_runs import load_raw_runs

GOLDEN_SET_PATH = PROJECT_ROOT / "evals" / "golden_set.yaml"
EVAL_ROOT = PROJECT_ROOT / "artifacts" / "eval"
DEFAULT_EVALUATORS = [
    "Builtin.Correctness",
    "Builtin.GoalSuccessRate",
    "Builtin.Faithfulness",
    "Builtin.Helpfulness",
]
TERMINAL_STATUSES = {"COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED", "STOPPED"}
ARMS_CFG = load_config("arms")


def _safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", text)[:24]


def _log_group_for_run(run_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]", "-", run_id)[:60]
    return f"/acia/eval-{safe}"


def resolve_harness_runtime(control, state: dict[str, Any], harness_arn: str | None, harness_name: str) -> dict[str, Any]:
    harnesses = state.get("harnesses") or {}
    entry = harnesses.get(harness_name)
    harness_id = entry.get("id") if isinstance(entry, dict) else None
    if not harness_id and harness_arn:
        # Fallback: list harnesses and match by ARN.
        token = None
        while True:
            kwargs: dict[str, Any] = {"maxResults": 100}
            if token:
                kwargs["nextToken"] = token
            resp = control.list_harnesses(**kwargs)
            for item in resp.get("harnesses", []) or []:
                if item.get("arn") == harness_arn:
                    harness_id = item.get("harnessId")
                    break
            if harness_id:
                break
            token = resp.get("nextToken")
            if not token:
                break
    if not harness_id:
        raise RuntimeError(f"could not resolve harness id for {harness_name} ({'arn present' if harness_arn else 'no arn'})")
    detail = control.get_harness(harnessId=harness_id).get("harness", {})
    runtime = ((detail.get("environment") or {}).get("agentCoreRuntimeEnvironment") or {})
    runtime_id = runtime.get("agentRuntimeId")
    runtime_name = runtime.get("agentRuntimeName")
    if not runtime_id or not runtime_name:
        raise RuntimeError(f"harness {harness_name} has no AgentCore runtime environment yet")
    return {
        "harness_id": harness_id,
        "runtime_id": runtime_id,
        "runtime_name": runtime_name,
        "log_group": f"/aws/bedrock-agentcore/runtimes/{runtime_id}-DEFAULT",
        "service_name": f"{runtime_name}.DEFAULT",
    }


def _write_json_safe(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    tmp.replace(path)


def _find_existing_job(agentcore, prefix: str) -> dict[str, Any] | None:
    """Find the newest batch evaluation job whose name starts with prefix (for safe re-runs)."""
    token = None
    matches: list[dict[str, Any]] = []
    while True:
        kwargs: dict[str, Any] = {"maxResults": 100}
        if token:
            kwargs["nextToken"] = token
        resp = agentcore.list_batch_evaluations(**kwargs)
        items = resp.get("batchEvaluations") or []
        matches.extend(
            j for j in items
            if str(j.get("batchEvaluationName") or "").startswith(prefix)
            and j.get("status") in ("COMPLETED", "COMPLETED_WITH_ERRORS")
        )
        token = resp.get("nextToken")
        if not token:
            break
    if not matches:
        return None
    matches.sort(key=lambda j: str(j.get("createdAt") or ""), reverse=True)
    return matches[0]


def _ground_truth_entry(session: dict[str, Any], cq: dict[str, Any]) -> dict[str, Any]:
    expected = str(cq.get("expected_response") or "").strip()
    assertions = [{"text": str(a)} for a in (cq.get("assertions") or []) if str(a).strip()]
    inline: dict[str, Any] = {}
    if assertions:
        inline["assertions"] = assertions
    if expected:
        inline["turns"] = [
            {
                "input": {"prompt": str(cq.get("question") or "")},
                "expectedResponse": {"text": expected},
            }
        ]
    entry: dict[str, Any] = {
        "sessionId": session["session_id"],
        "testScenarioId": str(cq["id"]),
        "metadata": {
            "arm": str(session["arm"]),
            "cq_id": str(cq["id"]),
            "category": str(cq.get("category") or ""),
            "repeat": str(session.get("repeat") or 1),
        },
    }
    if inline:
        entry["groundTruth"] = {"inline": inline}
    return entry


def _read_log_events(logs, log_group: str, log_stream: str, *, timeout_seconds: int = 120) -> list[dict[str, Any]]:
    deadline = time.monotonic() + timeout_seconds
    events: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        try:
            kwargs: dict[str, Any] = {"logGroupName": log_group, "startFromHead": True, "limit": 10000}
            if token:
                kwargs["nextToken"] = token
            resp = logs.get_log_events(**kwargs, logStreamName=log_stream)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "ResourceNotFoundException" and time.monotonic() < deadline:
                time.sleep(5)
                continue
            if code == "ResourceNotFoundException":
                return events
            raise
        batch = resp.get("events", []) or []
        new_token = resp.get("nextForwardToken")
        if not batch:
            if events:
                return events
            if time.monotonic() >= deadline:
                return events
            time.sleep(5)
            continue
        events.extend(batch)
        if new_token == token:
            return events
        token = new_token


def parse_result_events(events: list[dict[str, Any]], session_to_meta: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Parse CloudWatch OpenTelemetry evaluation result events into per-session evaluator scores."""
    grouped: dict[str, dict[str, list[dict[str, Any]]]] = {}
    unparsed = 0
    for event in events:
        message = event.get("message")
        if not message:
            continue
        try:
            payload = json.loads(message)
        except ValueError:
            unparsed += 1
            continue
        if not isinstance(payload, dict):
            continue
        attrs = payload.get("attributes")
        if not isinstance(attrs, dict):
            continue
        evaluator_id = attrs.get("gen_ai.evaluation.name")
        error_msg = attrs.get("error.message") or attrs.get("gen_ai.evaluation.error")
        error_type = attrs.get("error.type")
        if not evaluator_id and not (payload.get("name") == "gen_ai.evaluation.result" and (error_msg or error_type)):
            continue
        session_id = attrs.get("session.id")
        if not session_id:
            continue
        entry = {
            "evaluatorId": evaluator_id,
            "level": attrs.get("aws.bedrock_agentcore.evaluation_level"),
            "sessionId": session_id,
            "traceId": payload.get("traceId"),
            "spanId": payload.get("spanId"),
            "toolName": attrs.get("gen_ai.tool.name"),
            "score": attrs.get("gen_ai.evaluation.score.value"),
            "label": attrs.get("gen_ai.evaluation.score.label"),
            "explanation": attrs.get("gen_ai.evaluation.explanation"),
            "error": error_msg,
            "errorType": error_type,
        }
        eid = evaluator_id or "unknown"
        grouped.setdefault(session_id, {}).setdefault(eid, []).append(entry)

    results_by_session: dict[str, Any] = {}
    for session_id, by_eval in grouped.items():
        meta = session_to_meta.get(session_id, {})
        evaluators: dict[str, Any] = {}
        for eid, entries in by_eval.items():
            values = []
            labels = []
            explanations = []
            errors = []
            for e in entries:
                score = e.get("score")
                if isinstance(score, (int, float)) and not isinstance(score, bool):
                    values.append(float(score))
                if e.get("label"):
                    labels.append(str(e["label"]))
                if e.get("explanation"):
                    explanations.append(str(e["explanation"]))
                if e.get("error"):
                    errors.append(str(e["error"]))
            evaluators[eid] = {
                "value": round(sum(values) / len(values), 4) if values else None,
                "label": labels[-1] if labels else None,
                "explanation": explanations[-1] if explanations else None,
                "error": errors[-1] if errors else None,
                "event_count": len(entries),
            }
        results_by_session[session_id] = {
            "cq_id": meta.get("cq_id"),
            "repeat": meta.get("repeat", 1),
            "evaluators": evaluators,
        }
    return {"results_by_session": results_by_session, "unparsed_events": unparsed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run AgentCore batch evaluations on saved ACIA harness sessions")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--arms", default="all")
    parser.add_argument("--cqs", default=None, help="optional comma-separated CQ ids to restrict sessions in new jobs")
    parser.add_argument("--evaluators", default=",".join(DEFAULT_EVALUATORS))
    parser.add_argument("--include-tool-evaluators", action="store_true")
    parser.add_argument("--apply", action="store_true", help="start paid AgentCore evaluation jobs (default: dry run)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--result-log-group", default=None)
    parser.add_argument("--pre-wait-seconds", type=int, default=0, help="wait for trace ingestion before starting jobs")
    parser.add_argument("--reuse-existing", action="store_true", help="reuse an existing job for this run/arm instead of starting a duplicate")
    parser.add_argument("--timeout-seconds", type=int, default=1800)
    parser.add_argument("--poll-seconds", type=int, default=15)
    args = parser.parse_args(argv)

    run_dir = EVAL_ROOT / args.run_id
    if not run_dir.exists():
        print(f"Run directory not found: {run_dir}", file=sys.stderr)
        return 2
    golden = load_golden_set(GOLDEN_SET_PATH)
    by_id = {str(q["id"]): q for q in golden}
    raw_runs = load_raw_runs(run_dir)
    if not raw_runs:
        print(f"No raw run files found under {run_dir}", file=sys.stderr)
        return 2

    evaluators = [e.strip() for e in args.evaluators.split(",") if e.strip()]
    if args.include_tool_evaluators:
        for extra in ("Builtin.ToolSelectionAccuracy", "Builtin.ToolParameterAccuracy"):
            if extra not in evaluators:
                evaluators.append(extra)
    if len(evaluators) > 10:
        print("At most 10 evaluators per batch evaluation job.", file=sys.stderr)
        return 2

    available_arms = sorted({str(r["arm"]) for r in raw_runs})
    if args.arms == "all":
        arms = available_arms
    else:
        arms = [a.strip() for a in args.arms.split(",") if a.strip()]
        unknown = [a for a in arms if a not in available_arms]
        if unknown:
            print(f"Arms not present in run: {unknown}", file=sys.stderr)
            return 2

    cq_filter = {c.strip() for c in (args.cqs or "").split(",") if c.strip()}
    sessions_by_arm: dict[str, list[dict[str, Any]]] = {arm: [] for arm in arms}
    skipped_by_arm: dict[str, int] = {arm: 0 for arm in arms}
    for rec in raw_runs:
        arm = str(rec.get("arm"))
        if arm not in sessions_by_arm:
            continue
        if cq_filter and str(rec.get("cq_id")) not in cq_filter:
            continue
        if not rec.get("completed") or not str(rec.get("text") or "").strip() or not rec.get("session_id"):
            skipped_by_arm[arm] += 1
            continue
        cq = by_id.get(str(rec.get("cq_id")))
        if not cq:
            continue
        sessions_by_arm[arm].append(
            {
                "arm": arm,
                "session_id": rec["session_id"],
                "cq_id": str(rec["cq_id"]),
                "repeat": int(rec.get("repeat") or 1),
                "harness_name": ARMS_CFG["arms"][arm]["harness"],
                "harness_arn": rec.get("harness_arn"),
                "question": rec.get("question"),
                "cq": cq,
            }
        )

    result_log_group = args.result_log_group or _log_group_for_run(args.run_id)
    plan = {
        arm: {
            "sessions": len(sessions),
            "skipped_failed_or_empty": skipped_by_arm[arm],
            "cqs": sorted({s["cq_id"] for s in sessions}),
            "ground_truth_entries": len(sessions),
        }
        for arm, sessions in sessions_by_arm.items()
    }
    if not args.apply:
        print("DRY RUN: AgentCore batch evaluation plan (no AWS calls):")
        print(f"  run_id={args.run_id} region={args.region} evaluators={evaluators}")
        print(f"  result log group: {result_log_group}")
        for arm, info in plan.items():
            print(
                f"  arm={arm}: sessions={info['sessions']} skipped={info['skipped_failed_or_empty']} "
                f"cqs={len(info['cqs'])}"
            )
        print("Re-run with --apply after explicit approval.")
        return 0

    state = load_agentcore_state()
    session = make_boto3_session(args.region, args.profile)
    agentcore = session.client(
        "bedrock-agentcore",
        config=Config(read_timeout=120, connect_timeout=10, retries={"max_attempts": 2}),
    )
    control = session.client("bedrock-agentcore-control", config=Config(read_timeout=60, connect_timeout=10))
    logs = session.client("logs")

    # Create/tag our results log group so teardown can delete only PoC-owned groups.
    try:
        logs.create_log_group(
            logGroupName=result_log_group,
            tags={"project": "corp-intel-poc", "env": "poc"},
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code != "ResourceAlreadyExistsException":
            raise
    try:
        logs.put_retention_policy(logGroupName=result_log_group, retentionInDays=14)
    except ClientError:
        pass

    if args.pre_wait_seconds > 0:
        print(f"Waiting {args.pre_wait_seconds}s for trace ingestion before starting batch evaluations...")
        time.sleep(args.pre_wait_seconds)

    scores_dir = run_dir / "scores"
    raw_dir = scores_dir / "agentcore"
    raw_dir.mkdir(parents=True, exist_ok=True)
    existing_combined: dict[str, Any] = {}
    if (scores_dir / "agentcore_scores.json").exists():
        try:
            existing_combined = json.loads((scores_dir / "agentcore_scores.json").read_text(encoding="utf-8"))
        except ValueError:
            existing_combined = {}
    combined: dict[str, Any] = {
        "run_id": args.run_id,
        "generated_at": utc_now(),
        "evaluators": evaluators,
        "result_log_group": result_log_group,
        "arms": {
            arm: data
            for arm, data in (existing_combined.get("arms") or {}).items()
            if arm not in sessions_by_arm
        },
    }

    for arm, sessions in sessions_by_arm.items():
        if not sessions:
            print(f"{arm}: no completed sessions to evaluate; skipping")
            prior_arm = existing_combined.get("arms", {}).get(arm)
            combined["arms"][arm] = prior_arm or {"status": "no_sessions", "skipped": skipped_by_arm[arm]}
            continue
        harness_name = ARMS_CFG["arms"][arm]["harness"]
        runtime = resolve_harness_runtime(control, state, sessions[0].get("harness_arn"), harness_name)
        session_ids = [s["session_id"] for s in sessions]
        session_to_meta = {
            s["session_id"]: {"cq_id": s["cq_id"], "repeat": s["repeat"], "category": s["cq"].get("category")}
            for s in sessions
        }
        gt_entries = [_ground_truth_entry(s, s["cq"]) for s in sessions]
        job_prefix = f"acia_{_safe_name(args.run_id)}_{_safe_name(arm)}_"
        job_name = f"{job_prefix}{uuid.uuid4().hex[:4]}"[:48]
        stream_name = f"acia_{_safe_name(args.run_id)}_{_safe_name(arm)}"[:80]
        started = time.time()
        existing_job = _find_existing_job(agentcore, job_prefix) if args.reuse_existing else None
        if existing_job:
            job_id = existing_job["batchEvaluationId"]
            job_name = str(existing_job.get("batchEvaluationName") or job_name)
            status = existing_job.get("status")
            print(f"{arm}: reusing existing batch evaluation '{job_name}' ({status})")
        else:
            request = {
                "batchEvaluationName": job_name,
                "description": f"ACIA {arm} evaluation for run {args.run_id}",
                "evaluators": [{"evaluatorId": eid} for eid in evaluators],
                "dataSourceConfig": {
                    "cloudWatchLogs": {
                        "serviceNames": [runtime["service_name"]],
                        "logGroupNames": [runtime["log_group"]],
                        "filterConfig": {"sessionIds": session_ids},
                    }
                },
                "evaluationMetadata": {"sessionMetadata": gt_entries},
                "outputConfig": {
                    "cloudWatchConfig": {
                        "logGroupName": result_log_group,
                        "logStreamName": stream_name,
                        "metricsNamespace": "ACIA/Evaluations",
                        "resultDestination": "DEDICATED_LOG_GROUP",
                    }
                },
                "clientToken": str(uuid.uuid4()),
            }
            print(f"{arm}: starting batch evaluation '{job_name}' with {len(sessions)} sessions...")
            try:
                resp = agentcore.start_batch_evaluation(**request)
            except Exception as exc:  # noqa: BLE001
                print(f"{arm}: start_batch_evaluation failed: {redact_aws_text(str(exc))[:500]}", file=sys.stderr)
                combined["arms"][arm] = {"status": "start_failed", "error": redact_aws_text(str(exc))[:800], "skipped": skipped_by_arm[arm]}
                continue
            job_id = resp["batchEvaluationId"]
            status = resp.get("status")
        job_record: dict[str, Any] = {
            "arm": arm,
            "job_id": job_id,
            "job_name": job_name,
            "status": status,
            "started_at": utc_now(),
            "runtime_log_group": runtime["log_group"],
            "service_name": runtime["service_name"],
            "session_count": len(sessions),
            "skipped": skipped_by_arm[arm],
            "ground_truth_count": len(gt_entries),
            "reused_existing": bool(existing_job),
        }
        final_resp: dict[str, Any] = {}
        deadline = time.monotonic() + args.timeout_seconds
        while True:
            final_resp = agentcore.get_batch_evaluation(batchEvaluationId=job_id)
            status = final_resp.get("status")
            print(f"  {arm}: status={status}")
            if status in TERMINAL_STATUSES:
                break
            if time.monotonic() >= deadline:
                print(f"  {arm}: timed out waiting for job {job_id}", file=sys.stderr)
                break
            time.sleep(args.poll_seconds)
        job_record["final_status"] = status
        job_record["elapsed_seconds"] = round(time.time() - started, 1)
        job_record["evaluation_results"] = final_resp.get("evaluationResults")
        job_record["error_details"] = final_resp.get("errorDetails")
        output_cfg = final_resp.get("outputConfig") or {}
        cw_cfg = output_cfg.get("cloudWatchConfig") or {}
        log_group = cw_cfg.get("logGroupName") or result_log_group
        log_stream = cw_cfg.get("logStreamName") or stream_name
        job_record["result_log_group"] = log_group
        job_record["result_log_stream"] = log_stream
        _write_json_safe(raw_dir / f"{arm}_job.json", {"request_metadata": job_record, "final_response": final_resp})

        events = _read_log_events(logs, log_group, log_stream, timeout_seconds=120) if status in ("COMPLETED", "COMPLETED_WITH_ERRORS") else []
        _write_json_safe(raw_dir / f"{arm}_result_events.json", events)
        parsed = parse_result_events(events, session_to_meta)
        job_record["result_events_count"] = len(events)
        job_record["parsed_sessions"] = len(parsed["results_by_session"])
        job_record["unparsed_events"] = parsed["unparsed_events"]
        prior_arm = existing_combined.get("arms", {}).get(arm) or {}
        prior_sessions = dict(prior_arm.get("results_by_session") or {})
        prior_jobs = list(prior_arm.get("jobs") or [])
        if prior_arm.get("job"):
            prior_jobs.append(prior_arm["job"])
        merged_sessions = {**prior_sessions, **parsed["results_by_session"]}
        combined["arms"][arm] = {
            "job": job_record,
            "jobs": prior_jobs + [job_record],
            "results_by_session": merged_sessions,
        }
        print(
            f"  {arm}: job {job_id} {status}; sessions_scored={len(parsed['results_by_session'])} "
            f"events={len(events)}"
        )

    combined["generated_at"] = utc_now()
    write_json(scores_dir / "agentcore_scores.json", combined)
    print(f"Wrote {scores_dir / 'agentcore_scores.json'}")
    failed_arms = _failed_arms(sessions_by_arm, combined["arms"])
    if failed_arms:
        print(f"AgentCore evaluation failed or did not complete for arms: {', '.join(sorted(failed_arms))}", file=sys.stderr)
        return 1
    return 0


def _failed_arms(attempted: dict[str, Any], arms_summary: dict[str, Any]) -> list[str]:
    failed = []
    for arm in attempted:
        arm_result = arms_summary.get(arm) or {}
        job = arm_result.get("job") or {}
        if arm_result.get("status") == "start_failed" or not job or job.get("final_status") not in (
            "COMPLETED", "COMPLETED_WITH_ERRORS"
        ):
            failed.append(arm)
    return failed


if __name__ == "__main__":
    raise SystemExit(main())
