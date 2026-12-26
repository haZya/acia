#!/usr/bin/env python3
"""Run the ACIA Context On/Off harness evaluation.

Dry run by default; `--apply` invokes the deployed AgentCore harness for each
selected arm/CQ (paid model + tool calls).

Raw runs, transcripts and summaries are written under untracked
artifacts/eval/<run_id>/; committed reports are produced separately by
scripts/score_runs.py and scripts/report.py from sanitized fields.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import yaml
from botocore.config import Config
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)

from agentcore_state import load_agentcore_state
from common import (
    PROJECT_ROOT,
    load_config,
    make_boto3_session,
    redact_aws_text,
    sha256_file,
    utc_now,
    write_json,
)
from context_smoke import load_golden_set, select_cqs

GOLDEN_SET_PATH = PROJECT_ROOT / "evals" / "golden_set.yaml"
GOLDEN_META_PATH = PROJECT_ROOT / "evals" / "golden_set_meta.yaml"
EVAL_ROOT = PROJECT_ROOT / "artifacts" / "eval"

ARM_ALIASES = {
    "a": "model",
    "model": "model",
    "model-only": "model",
    "model_only": "model",
    "b": "kb",
    "kb": "kb",
    "kb-only": "kb",
    "kb_only": "kb",
    "c": "context",
    "context": "context",
    "context-on": "context",
    "context_on": "context",
}

RETRYABLE_CODES = {
    "ThrottlingException",
    "TooManyRequestsException",
    "ServiceUnavailableException",
    "InternalServerException",
    "RequestTimeout",
    "RequestTimeoutException",
    "ModelStreamErrorException",
    "ServiceQuotaExceededException",
}
RETRYABLE_EXCEPTIONS = (
    ReadTimeoutError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ConnectionClosedError,
    TimeoutError,
    ConnectionError,
)
TIMEOUT_STOP_REASONS = {"timeout_exceeded", "max_iterations_exceeded"}


def parse_arms(spec: str, arms_cfg: dict[str, Any]) -> list[str]:
    spec = (spec or "all").strip()
    available = list(arms_cfg["arms"].keys())
    if spec == "all":
        return available
    out: list[str] = []
    for raw in spec.split(","):
        token = raw.strip().lower()
        if not token:
            continue
        key = ARM_ALIASES.get(token, token)
        if key not in arms_cfg["arms"]:
            raise KeyError(f"unknown arm '{raw}'; available: {available}")
        if key not in out:
            out.append(key)
    if not out:
        raise ValueError("no arms selected")
    return out


def _golden_meta() -> dict[str, Any]:
    if GOLDEN_META_PATH.exists():
        data = yaml.safe_load(GOLDEN_META_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    return {}


def _manifest_hash() -> str | None:
    path = PROJECT_ROOT / "artifacts" / "data" / "manifest_hash.txt"
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    manifest = PROJECT_ROOT / "data" / "manifests" / "snapshot_2026-12-19.json"
    return sha256_file(manifest) if manifest.exists() else None


def _prompt_hash(rel_path: str) -> str | None:
    path = PROJECT_ROOT / rel_path
    return sha256_file(path) if path.exists() else None


def run_path(run_dir: Path, arm: str, cq_id: str, repeat: int) -> Path:
    suffix = "" if repeat <= 1 else f"__r{repeat}"
    return run_dir / arm / f"{cq_id}{suffix}.json"


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, RETRYABLE_EXCEPTIONS):
        return True
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        return code in RETRYABLE_CODES
    return False


def _error_record(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, ClientError):
        err = exc.response.get("Error", {})
        return {
            "type": "ClientError",
            "code": err.get("Code"),
            "message": redact_aws_text(err.get("Message") or "")[:800],
        }
    return {"type": type(exc).__name__, "message": redact_aws_text(str(exc))[:800]}


def _stream_error_retryable(parsed: dict[str, Any]) -> bool:
    for err in parsed.get("runtime_errors") or []:
        detail = str(err.get("detail") or "").lower()
        if any(token in detail for token in ("serviceunavailable", "throttl", "unable to process your request", "too many requests")):
            return True
    return False


def _tool_result_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if "text" in item and isinstance(item["text"], str):
                    parts.append(item["text"])
                elif "json" in item:
                    parts.append(json.dumps(item["json"], ensure_ascii=False))
                elif "content" in item:
                    parts.append(_tool_result_text(item["content"]))
        return "".join(parts)
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        if "content" in content:
            return _tool_result_text(content["content"])
        return json.dumps(content, ensure_ascii=False)
    return str(content)


def parse_harness_stream(
    stream, *, full_tool_results: bool = False, max_tool_result_chars: int = 250_000
) -> dict[str, Any]:
    """Parse an InvokeHarness stream.

    Default mode returns compact ``tool_results`` previews for evaluation runs;
    full_tool_results=True aggregates results per tool call and retains full
    ``content`` (capped at max_tool_result_chars) for citation extraction.
    """
    event_counts: dict[str, int] = {}
    text_parts: list[str] = []
    stop_reasons: list[str] = []
    metadata_events: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    tool_results: list[dict[str, Any]] = []
    results_by_index: dict[int, dict[str, Any]] = {}
    runtime_errors: list[dict[str, Any]] = []
    by_block: dict[int, dict[str, Any]] = {}
    reasoning_chars = 0

    def ensure_result(idx: int | None, tool_use_id: str | None = None) -> dict[str, Any]:
        key = idx if isinstance(idx, int) else -1
        entry = results_by_index.get(key)
        if entry is None:
            entry = {
                "toolUseId": tool_use_id,
                "contentBlockIndex": idx,
                "status": None,
                "content_parts": [],
                "tool_name": None,
            }
            results_by_index[key] = entry
            tool_results.append(entry)
        elif tool_use_id and not entry.get("toolUseId"):
            entry["toolUseId"] = tool_use_id
        return entry

    for event in stream:
        if not isinstance(event, dict):
            continue
        for key, value in event.items():
            event_counts[key] = event_counts.get(key, 0) + 1
            if key == "contentBlockStart":
                block = value or {}
                idx = block.get("contentBlockIndex")
                start = block.get("start") or {}
                if isinstance(start, dict) and "toolUse" in start:
                    tu = start.get("toolUse") or {}
                    call = {
                        "name": tu.get("name"),
                        "toolUseId": tu.get("toolUseId"),
                        "serverName": tu.get("serverName"),
                        "contentBlockIndex": idx,
                        "input_parts": [],
                    }
                    tool_calls.append(call)
                    if isinstance(idx, int):
                        by_block[idx] = call
                elif isinstance(start, dict) and "toolResult" in start:
                    tr = start.get("toolResult") or {}
                    if full_tool_results:
                        entry = ensure_result(idx if isinstance(idx, int) else None, tr.get("toolUseId"))
                        entry["status"] = tr.get("status")
                        text = _tool_result_text(tr.get("content"))
                        if text:
                            entry["content_parts"].append(text)
                    else:
                        tool_results.append(
                            {
                                "toolUseId": tr.get("toolUseId"),
                                "contentBlockIndex": idx,
                                "status": tr.get("status"),
                                "content_preview": redact_aws_text(str(tr.get("content") or ""))[:2000],
                            }
                        )
            elif key == "contentBlockDelta":
                block = value or {}
                idx = block.get("contentBlockIndex")
                delta = block.get("delta") or {}
                if isinstance(delta, dict):
                    if delta.get("text"):
                        text_parts.append(str(delta["text"]))
                    if "toolUse" in delta and isinstance(idx, int) and idx in by_block:
                        tu_delta = delta.get("toolUse") or {}
                        by_block[idx]["input_parts"].append(str(tu_delta.get("input") or ""))
                    if "toolResult" in delta:
                        if full_tool_results:
                            entry = ensure_result(idx if isinstance(idx, int) else None)
                            text = _tool_result_text(delta.get("toolResult"))
                            if text:
                                entry["content_parts"].append(text)
                        else:
                            tr_delta = delta.get("toolResult")
                            text = ""
                            if isinstance(tr_delta, list):
                                for item in tr_delta:
                                    if isinstance(item, dict):
                                        text += str(item.get("text") or item.get("content") or "")
                            elif isinstance(tr_delta, dict):
                                text = str(tr_delta.get("text") or tr_delta.get("content") or "")
                            if text:
                                tool_results.append(
                                    {
                                        "contentBlockIndex": idx,
                                        "content_preview": redact_aws_text(text)[:4000],
                                        "content_chars": len(text),
                                    }
                                )
                    if delta.get("reasoningContent"):
                        rc = delta["reasoningContent"]
                        if isinstance(rc, dict):
                            reasoning_chars += len(str(rc.get("text") or rc.get("redactedContent") or ""))
                        else:
                            reasoning_chars += len(str(rc))
            elif key == "messageStop":
                stop_reasons.append((value or {}).get("stopReason"))
            elif key == "metadata":
                metadata_events.append(value or {})
            elif key in ("runtimeClientError", "internalServerException", "validationException"):
                runtime_errors.append({"kind": key, "detail": redact_aws_text(str(value))[:800]})
            elif key == "hookEvent":
                continue

    # Finalize tool calls.
    for call in tool_calls:
        raw_input = "".join(call.pop("input_parts", []))
        try:
            call["input"] = json.loads(raw_input) if raw_input.strip() else {}
            call["input_parse_error"] = None
        except (ValueError, TypeError):
            call["input"] = None
            call["input_raw"] = raw_input[:20000]
            call["input_parse_error"] = "invalid JSON"
        call["input_chars"] = len(raw_input)

    finalized_results = tool_results
    if full_tool_results:
        calls_by_id = {c.get("toolUseId"): c for c in tool_calls if c.get("toolUseId")}
        finalized_results = []
        for entry in tool_results:
            content = "".join(entry.pop("content_parts", []))
            call = calls_by_id.get(entry.get("toolUseId"))
            entry["tool_name"] = call.get("name") if call else None
            entry["content"] = content[:max_tool_result_chars]
            entry["content_chars"] = len(content)
            entry["content_preview"] = redact_aws_text(content)[:2000]
            finalized_results.append(entry)

    usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_write_input_tokens": 0,
    }
    harness_latency_ms = 0
    for event in metadata_events:
        u = (event or {}).get("usage") or {}
        usage["input_tokens"] += int(u.get("inputTokens") or 0)
        usage["output_tokens"] += int(u.get("outputTokens") or 0)
        usage["total_tokens"] += int(u.get("totalTokens") or 0)
        usage["cache_read_input_tokens"] += int(u.get("cacheReadInputTokens") or 0)
        usage["cache_write_input_tokens"] += int(u.get("cacheWriteInputTokens") or 0)
        metrics = (event or {}).get("metrics") or {}
        harness_latency_ms += int(metrics.get("latencyMs") or 0)

    final_text = "".join(text_parts)
    fatal_stop = any(s in TIMEOUT_STOP_REASONS for s in stop_reasons)
    completed = bool(final_text.strip()) and not runtime_errors and not fatal_stop
    return {
        "text": final_text,
        "stop_reasons": stop_reasons,
        "event_counts": event_counts,
        "tool_calls": tool_calls,
        "tool_results": finalized_results,
        "metadata_events": metadata_events,
        "usage": usage,
        "harness_latency_ms": harness_latency_ms,
        "reasoning_chars": reasoning_chars,
        "runtime_errors": runtime_errors,
        "completed": completed,
        "timed_out": fatal_stop,
    }


def _parse_stream(stream) -> dict[str, Any]:
    return parse_harness_stream(stream, full_tool_results=False)


def invoke_harness(
    *,
    session,
    harness_arn: str,
    question: str,
    model_override: str | None,
    max_attempts: int,
    backoff_seconds: float,
    full_tool_results: bool = False,
) -> dict[str, Any]:
    max_attempts = max(1, int(max_attempts))
    client = session.client(
        "bedrock-agentcore",
        config=Config(read_timeout=420, connect_timeout=10, retries={"max_attempts": 1}),
    )
    attempts: list[dict[str, Any]] = []
    session_id = str(uuid.uuid4())
    last_error: BaseException | None = None
    for attempt in range(1, max_attempts + 1):
        attempt_started = utc_now()
        t0 = time.time()
        kwargs: dict[str, Any] = {
            "harnessArn": harness_arn,
            "runtimeSessionId": session_id,
            "messages": [{"role": "user", "content": [{"text": question}]}],
        }
        if model_override:
            kwargs["model"] = {"bedrockModelConfig": {"modelId": model_override}}
        try:
            resp = client.invoke_harness(**kwargs)
            parsed = parse_harness_stream(resp["stream"], full_tool_results=full_tool_results)
            latency_ms = int((time.time() - t0) * 1000)
            if _stream_error_retryable(parsed) and attempt < max_attempts:
                attempts.append(
                    {
                        "attempt": attempt,
                        "started_at": attempt_started,
                        "latency_ms": latency_ms,
                        "ok": False,
                        "error": {
                            "type": "RuntimeStreamError",
                            "message": str((parsed.get("runtime_errors") or [{}])[0])[:500],
                        },
                        "retryable": True,
                    }
                )
                time.sleep(backoff_seconds * (2 ** (attempt - 1)))
                continue
            attempts.append(
                {
                    "attempt": attempt,
                    "started_at": attempt_started,
                    "latency_ms": latency_ms,
                    "ok": parsed["completed"],
                    "error": None,
                }
            )
            parsed.update(
                {
                    "session_id": session_id,
                    "latency_ms": latency_ms,
                    "attempts": attempts,
                    "ok": parsed["completed"],
                    "error": None if parsed["completed"] else _stop_error(parsed),
                }
            )
            return parsed
        except Exception as exc:  # noqa: BLE001 - record every attempt explicitly
            last_error = exc
            latency_ms = int((time.time() - t0) * 1000)
            err = _error_record(exc)
            retryable = _is_retryable(exc)
            attempts.append(
                {
                    "attempt": attempt,
                    "started_at": attempt_started,
                    "latency_ms": latency_ms,
                    "ok": False,
                    "error": err,
                    "retryable": retryable,
                }
            )
            if not retryable or attempt >= max_attempts:
                break
            time.sleep(backoff_seconds * (2 ** (attempt - 1)))
    return {
        "session_id": session_id,
        "text": "",
        "stop_reasons": [],
        "event_counts": {},
        "tool_calls": [],
        "tool_results": [],
        "metadata_events": [],
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_write_input_tokens": 0,
        },
        "harness_latency_ms": 0,
        "reasoning_chars": 0,
        "runtime_errors": [],
        "completed": False,
        "timed_out": False,
        "latency_ms": sum(a.get("latency_ms", 0) for a in attempts),
        "attempts": attempts,
        "ok": False,
        "error": _error_record(last_error) if last_error else "unknown error",
    }


def invoke_once(
    *,
    session,
    harness_arn: str,
    question: str,
    model_override: str | None,
    max_attempts: int,
    backoff_seconds: float,
) -> dict[str, Any]:
    return invoke_harness(
        session=session,
        harness_arn=harness_arn,
        question=question,
        model_override=model_override,
        max_attempts=max_attempts,
        backoff_seconds=backoff_seconds,
        full_tool_results=False,
    )


def _stop_error(parsed: dict[str, Any]) -> dict[str, Any]:
    if parsed.get("runtime_errors"):
        return {"type": "RuntimeError", "message": str(parsed["runtime_errors"][0])[:500]}
    if parsed.get("timed_out"):
        return {"type": "Timeout", "message": f"stop reasons: {parsed.get('stop_reasons')}"}
    return {"type": "NoFinalText", "message": f"stop reasons: {parsed.get('stop_reasons')}"}


def run_one(
    *,
    region: str,
    profile: str | None,
    run_id: str,
    run_dir: Path,
    arm_key: str,
    arm_cfg: dict[str, Any],
    harness: dict[str, Any],
    cq: dict[str, Any],
    repeat: int,
    model_override: str | None,
    max_attempts: int,
    backoff_seconds: float,
    default_model: str,
) -> dict[str, Any]:
    session = make_boto3_session(region, profile)
    result = invoke_once(
        session=session,
        harness_arn=harness["arn"],
        question=str(cq["question"]),
        model_override=model_override,
        max_attempts=max_attempts,
        backoff_seconds=backoff_seconds,
    )
    record: dict[str, Any] = {
        "run_id": run_id,
        "arm": arm_key,
        "arm_label": arm_cfg.get("label"),
        "harness": arm_cfg.get("harness"),
        "harness_arn": harness["arn"],
        "harness_version": harness.get("version"),
        "cq_id": cq["id"],
        "category": cq.get("category"),
        "core": bool(cq.get("core")),
        "acl_identity": cq.get("acl_identity", "public"),
        "repeat": repeat,
        "model_id": model_override or default_model,
        "question": cq["question"],
        **result,
    }
    write_json(run_path(run_dir, arm_key, str(cq["id"]), repeat), record)
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the ACIA harness evaluation")
    parser.add_argument("--apply", action="store_true", help="actually invoke harnesses (default: dry run)")
    parser.add_argument("--dry-run", action="store_true", help="print the plan and make no AWS calls")
    parser.add_argument("--arms", default="all", help="all or comma list: model, kb, context (aliases A/B/C)")
    parser.add_argument("--cqs", default="core", help="core | all | comma-separated CQ ids")
    parser.add_argument("--model", default=None, help="override model id for every invocation")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--label", default=None, help="optional run label, e.g. smoke|pilot|full")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--backoff-seconds", type=float, default=2.0)
    parser.add_argument("--concurrency", type=int, default=1)
    args = parser.parse_args(argv)

    golden = load_golden_set(GOLDEN_SET_PATH)
    arms_cfg = load_config("arms")
    models_cfg = load_config("models")
    default_model = str(models_cfg.get("default_model") or "global.amazon.ergo-1.0")
    arms = parse_arms(args.arms, arms_cfg)
    cqs = select_cqs(golden, args.cqs)
    repeat = max(1, int(args.repeat))
    run_id = args.run_id or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    run_dir = EVAL_ROOT / run_id

    if not args.apply or args.dry_run:
        print("DRY RUN: ACIA harness evaluation plan (no AWS calls):")
        print(f"  run_id={run_id} label={args.label or '-'} region={args.region}")
        print(f"  arms={arms} ({len(arms)}) cqs={len(cqs)} repeats={repeat} invocations={len(arms) * len(cqs) * repeat}")
        print(f"  model={args.model or default_model} (override={'yes' if args.model else 'no'})")
        print(f"  raw outputs: {run_dir}/<arm>/<cq_id>.json")
        print(f"  CQs: {', '.join(str(q['id']) for q in cqs)}")
        print("Re-run with --apply after explicit approval.")
        return 0

    if run_dir.exists() and any(run_dir.rglob("*.json")):
        print(f"Run directory already contains results: {run_dir}; choose a new --run-id.", file=sys.stderr)
        return 2

    state = load_agentcore_state()
    harnesses = state.get("harnesses", {})
    missing = []
    for arm in arms:
        harness_name = arms_cfg["arms"][arm]["harness"]
        if harness_name not in harnesses:
            missing.append(f"{arm}->{harness_name}")
    if missing:
        print(
            "Missing deployed harness state for: "
            + ", ".join(missing)
            + ". Run scripts/agentcore_deploy.py --apply and scripts/agentcore_state.py --refresh first.",
            file=sys.stderr,
        )
        return 2

    run_dir.mkdir(parents=True, exist_ok=True)
    meta = _golden_meta()
    metadata = {
        "run_id": run_id,
        "label": args.label,
        "started_at": utc_now(),
        "region": args.region,
        "arms": arms,
        "cqs": [q["id"] for q in cqs],
        "cqs_spec": args.cqs,
        "repeat": repeat,
        "model_default": default_model,
        "model_override": args.model,
        "snapshot_id": meta.get("snapshot_id"),
        "golden_set_version": meta.get("golden_set_version"),
        "golden_set_sha256": sha256_file(GOLDEN_SET_PATH),
        "snapshot_manifest_hash": _manifest_hash(),
        "arms_config_sha256": sha256_file(PROJECT_ROOT / "config" / "arms.yaml"),
        "prompt_sha256": {
            arm: _prompt_hash(str(arms_cfg["arms"][arm].get("prompt_file")))
            for arm in arms
        },
        "pricing_sha256": sha256_file(PROJECT_ROOT / "config" / "pricing.yaml"),
        "harnesses": {
            arm: {
                "logical": arms_cfg["arms"][arm]["harness"],
                "arn": harnesses[arms_cfg["arms"][arm]["harness"]].get("arn"),
                "id": harnesses[arms_cfg["arms"][arm]["harness"]].get("id"),
                "version": harnesses[arms_cfg["arms"][arm]["harness"]].get("version"),
                "allowed_tools": harnesses[arms_cfg["arms"][arm]["harness"]].get("allowed_tools"),
            }
            for arm in arms
        },
        "agentcore_state_fetched_at": state.get("fetched_at"),
    }
    write_json(run_dir / "run_metadata.json", metadata)

    jobs = []
    for arm in arms:
        harness_name = arms_cfg["arms"][arm]["harness"]
        for cq in cqs:
            for rep in range(1, repeat + 1):
                jobs.append((arm, arms_cfg["arms"][arm], harnesses[harness_name], cq, rep))
    print(
        f"Starting run {run_id}: arms={arms} cqs={len(cqs)} repeats={repeat} invocations={len(jobs)} "
        f"model={args.model or default_model}"
    )

    started = time.time()
    records: list[dict[str, Any]] = []
    if args.concurrency <= 1:
        for idx, (arm, arm_cfg, harness, cq, rep) in enumerate(jobs, start=1):
            rec = run_one(
                region=args.region,
                profile=args.profile,
                run_id=run_id,
                run_dir=run_dir,
                arm_key=arm,
                arm_cfg=arm_cfg,
                harness=harness,
                cq=cq,
                repeat=rep,
                model_override=args.model,
                max_attempts=args.max_attempts,
                backoff_seconds=args.backoff_seconds,
                default_model=default_model,
            )
            records.append(rec)
            print(
                f"[{idx}/{len(jobs)}] {arm} {cq['id']} r{rep}: ok={rec['ok']} completed={rec['completed']} "
                f"latency_ms={rec['latency_ms']} tools={len(rec['tool_calls'])} "
                f"tokens={rec['usage']['input_tokens']}/{rec['usage']['output_tokens']} "
                f"stop={rec['stop_reasons'][-1] if rec['stop_reasons'] else None}"
            )
    else:
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            futures = {
                pool.submit(
                    run_one,
                    region=args.region,
                    profile=args.profile,
                    run_id=run_id,
                    run_dir=run_dir,
                    arm_key=arm,
                    arm_cfg=arm_cfg,
                    harness=harness,
                    cq=cq,
                    repeat=rep,
                    model_override=args.model,
                    max_attempts=args.max_attempts,
                    backoff_seconds=args.backoff_seconds,
                    default_model=default_model,
                ): (arm, cq["id"], rep)
                for (arm, arm_cfg, harness, cq, rep) in jobs
            }
            done = 0
            for future in as_completed(futures):
                done += 1
                arm, cq_id, rep = futures[future]
                try:
                    rec = future.result()
                except Exception as exc:  # noqa: BLE001
                    print(f"[{done}/{len(jobs)}] {arm} {cq_id} r{rep}: worker error {type(exc).__name__}", file=sys.stderr)
                    continue
                records.append(rec)
                print(
                    f"[{done}/{len(jobs)}] {arm} {cq_id} r{rep}: ok={rec['ok']} latency_ms={rec['latency_ms']} "
                    f"tools={len(rec['tool_calls'])}"
                )

    metadata["completed_at"] = utc_now()
    metadata["elapsed_seconds"] = round(time.time() - started, 1)
    metadata["runs_total"] = len(records)
    metadata["runs_ok"] = sum(1 for r in records if r.get("ok"))
    metadata["runs_completed"] = sum(1 for r in records if r.get("completed"))
    write_json(run_dir / "run_metadata.json", metadata)
    print(
        f"Run {run_id} finished in {metadata['elapsed_seconds']}s: "
        f"ok={metadata['runs_ok']}/{metadata['runs_total']} completed={metadata['runs_completed']}/{metadata['runs_total']}"
    )
    print(f"Raw runs: {run_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
