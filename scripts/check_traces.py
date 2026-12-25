#!/usr/bin/env python3
"""Verify CloudWatch harness traces exist for every session in an evaluation run.

Read-only: calls `agentcore traces harness list --json` for each deployed
harness and checks that every raw run's session id appears in the trace list.
Writes untracked evidence to artifacts/agentcore/trace_check_<run_id>.json.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from agentcore_state import AGENTCORE_ARTIFACTS, load_agentcore_state
from common import PROJECT_ROOT, load_config, redact_aws_text, resolve_aws_profile, utc_now, write_json
from score_runs import load_raw_runs

EVAL_ROOT = PROJECT_ROOT / "artifacts" / "eval"


def _agentcore_bin() -> str:
    exe = shutil.which("agentcore")
    if not exe:
        raise RuntimeError("agentcore CLI not found in PATH")
    if os.name == "nt" and exe.lower().endswith(".ps1"):
        cmd = exe[:-4] + ".cmd"
        if Path(cmd).exists():
            return cmd
    return exe


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify traces for all sessions in an eval run")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--since", default="6h")
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    args = parser.parse_args(argv)

    run_dir = EVAL_ROOT / args.run_id
    if not run_dir.exists():
        print(f"Run directory not found: {run_dir}", file=sys.stderr)
        return 2
    raw_runs = load_raw_runs(run_dir)
    if not raw_runs:
        print(f"No raw runs found in {run_dir}", file=sys.stderr)
        return 2
    arms_cfg = load_config("arms")
    state = load_agentcore_state()
    profile = resolve_aws_profile(args.profile)
    env = os.environ.copy()
    if profile:
        env["AWS_PROFILE"] = profile
    env["AWS_REGION"] = args.region
    env["AWS_DEFAULT_REGION"] = args.region
    exe = _agentcore_bin()

    sessions_by_arm: dict[str, dict[str, dict[str, Any]]] = {}
    for rec in raw_runs:
        arm = str(rec.get("arm"))
        sid = rec.get("session_id")
        if not sid:
            continue
        sessions_by_arm.setdefault(arm, {})[str(sid)] = {
            "cq_id": rec.get("cq_id"),
            "repeat": rec.get("repeat", 1),
            "completed": bool(rec.get("completed")),
        }

    report: dict[str, Any] = {"run_id": args.run_id, "checked_at": utc_now(), "region": args.region, "arms": {}}
    missing_any = False
    for arm, sessions in sorted(sessions_by_arm.items()):
        harness_name = str(arms_cfg["arms"][arm]["harness"])
        proc = subprocess.run(
            [
                exe,
                "traces",
                "harness",
                "list",
                "--name",
                harness_name,
                "--target",
                "default",
                "--since",
                args.since,
                "--limit",
                str(args.limit),
                "--json",
            ],
            cwd=str(PROJECT_ROOT / "assistant"),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            print(f"{arm}: traces list failed: {redact_aws_text((proc.stderr or proc.stdout or '')[-400:])}", file=sys.stderr)
            report["arms"][arm] = {"error": redact_aws_text((proc.stderr or proc.stdout or "")[-600:]), "sessions_total": len(sessions)}
            missing_any = True
            continue
        try:
            data = json.loads(proc.stdout or "{}")
        except ValueError:
            print(f"{arm}: could not parse traces JSON", file=sys.stderr)
            report["arms"][arm] = {"error": "unparseable traces JSON", "sessions_total": len(sessions)}
            missing_any = True
            continue
        trace_sessions = {str(t.get("sessionId")) for t in data.get("traces", []) or [] if t.get("sessionId")}
        trace_by_session: dict[str, list[dict[str, Any]]] = {}
        for t in data.get("traces", []) or []:
            sid = str(t.get("sessionId") or "")
            if sid:
                trace_by_session.setdefault(sid, []).append(
                    {"trace_id": t.get("traceId"), "span_count": t.get("spanCount")}
                )
        matched = [sid for sid in sessions if sid in trace_sessions]
        missing = [sid for sid in sessions if sid not in trace_sessions]
        if missing:
            missing_any = True
        per_cq = {
            f"{sessions[sid]['cq_id']}#r{sessions[sid]['repeat']}": {
                "session_in_traces": sid in trace_sessions,
                "traces": len(trace_by_session.get(sid, [])),
                "spans": sum(int(x.get("span_count") or 0) for x in trace_by_session.get(sid, [])),
            }
            for sid in sessions
        }
        report["arms"][arm] = {
            "harness": harness_name,
            "sessions_total": len(sessions),
            "sessions_in_traces": len(matched),
            "sessions_missing_traces": len(missing),
            "traces_listed": len(data.get("traces", []) or []),
            "per_cq": per_cq,
        }
        print(
            f"{arm}: sessions in traces {len(matched)}/{len(sessions)}; traces listed={len(data.get('traces', []) or [])}"
        )

    report["all_sessions_have_traces"] = not missing_any
    out = AGENTCORE_ARTIFACTS / f"trace_check_{args.run_id}.json"
    write_json(out, report)
    print(f"Trace check saved: {out} (all_sessions_have_traces={report['all_sessions_have_traces']})")
    return 0 if not missing_any else 1


if __name__ == "__main__":
    raise SystemExit(main())
