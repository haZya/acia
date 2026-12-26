#!/usr/bin/env python3
"""Deploy the ACIA AgentCore CLI project (gateways, targets, harnesses, policies).

Dry run by default; `--apply` runs `agentcore deploy` (CloudFormation deploy of
gateways and harnesses, paid AWS services) and writes the gitignored local
assistant/agentcore/aws-targets.json for the current account/region.

Transaction Search auto-enable and CLI dependency management are disabled only for
the deploy subprocess (global CLI config restored afterward) so tracing stays under
scripts/toggle_tracing.py control and project-pinned CDK versions are used as-is.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agentcore_state import (
    AGENTCORE_STATE_PATH,
    ASSISTANT_DIR,
    AGENTCORE_ARTIFACTS,
    PROJECT_NAME,
    STACK_NAME,
    TARGET_NAME,
    ensure_agentcore_target_file,
    fetch_agentcore_state,
    resolve_acia_inputs,
)
from common import (
    PROJECT_ROOT,
    make_boto3_session,
    mark_deployment_active,
    redact_aws_text,
    resolve_aws_profile,
    utc_now,
    write_json,
)


def _tracing_snapshot(session) -> dict[str, Any]:
    xray = session.client("xray")
    logs = session.client("logs")
    dest = xray.get_trace_segment_destination()
    policies = logs.describe_resource_policies().get("resourcePolicies", [])
    return {
        "at": utc_now(),
        "destination": dest.get("Destination"),
        "status": dest.get("Status"),
        "logs_resource_policies": sorted(p.get("policyName", "") for p in policies),
    }


def _run_agentcore(
    args: list[str], *, cwd: Path, env: dict[str, str], timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    exe = shutil.which("agentcore")
    if not exe:
        raise RuntimeError("agentcore CLI not found in PATH for this Node version; install @aws/agentcore (>= 1.8.0)")
    if os.name == "nt" and exe.lower().endswith(".ps1"):
        # Prefer the .cmd shim when available so subprocess works without PowerShell.
        cmd_shim = exe[:-4] + ".cmd"
        if Path(cmd_shim).exists():
            exe = cmd_shim
    cmd = [exe, *args]
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            cmd, returncode=124, stdout=exc.stdout or "",
            stderr=f"agentcore command timed out after {timeout}s\n{exc.stderr or ''}",
        )


def _global_config_path() -> Path:
    return Path.home() / ".agentcore" / "config.json"


@contextmanager
def _scoped_agentcore_config(updates: dict[str, Any]) -> Iterator[None]:
    """Temporarily merge keys into the global CLI config and restore exact prior bytes on exit."""
    path = _global_config_path()
    original = path.read_bytes() if path.exists() else None
    current: dict[str, Any] = {}
    if original is not None:
        try:
            data = json.loads(original.decode("utf-8-sig"))
            if isinstance(data, dict):
                current = data
        except ValueError:
            current = {}
    merged = {**current, **updates}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.acia-tmp")
    try:
        tmp.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
        yield
    finally:
        tmp.unlink(missing_ok=True)
        if original is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(original)


def _ensure_agentcore_cdk_deps(env: dict[str, str]) -> None:
    """Install local CDK dependencies if missing (required when dependency management is off)."""
    cdk_dir = ASSISTANT_DIR / "agentcore" / "cdk"
    if (cdk_dir / "node_modules").is_dir():
        return
    npm_exe = shutil.which("npm")
    if not npm_exe:
        raise RuntimeError("npm executable not found in PATH; install Node.js >= 20.12")
    print("assistant/agentcore/cdk/node_modules missing; running npm ci...")
    try:
        proc = subprocess.run(
            [npm_exe, "ci"],
            cwd=str(cdk_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("npm ci in assistant/agentcore/cdk timed out after 600s") from exc
    if proc.returncode != 0:
        tail = "\n".join(((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines()[-30:])
        print(redact_aws_text(tail), file=sys.stderr)
        raise RuntimeError(f"npm ci in assistant/agentcore/cdk failed with exit code {proc.returncode}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deploy the ACIA AgentCore project")
    parser.add_argument("--apply", action="store_true", help="actually deploy (default: dry run)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--target", default="default")
    parser.add_argument("--timeout-seconds", type=int, default=2400)
    parser.add_argument("--skip-policies", action="store_true", help="do not provision Gateway policy engine policies after deploy")
    args = parser.parse_args(argv)

    stack_name = f"AgentCore-{PROJECT_NAME}-{args.target}" if args.target != TARGET_NAME else STACK_NAME
    if not args.apply:
        print("DRY RUN: AgentCore deploy sequence (no AWS calls):")
        print("  1. resolve local inputs from artifacts/stack-outputs.json + artifacts/context-state.json")
        print(f"  2. write gitignored assistant/agentcore/aws-targets.json for the current account/region (target={args.target})")
        print("  3. temporarily set transactionSearch=false and disableDependencyManagement=true for the deploy call (global config restored after)")
        print(f"  4. agentcore deploy --yes --target {args.target} --region {args.region} (stack {stack_name})")
        print("  5. refresh artifacts/agentcore-state.json and record tracing pre/post")
        if not args.skip_policies:
            print("  6. policy_provision.py --apply (render assistant/policies/*.cedar with deployed gateway ARN; create/update policies)")
        print("Re-run with --apply after explicit approval.")
        return 0

    started = time.time()
    resolved_profile = resolve_aws_profile(args.profile)
    if resolved_profile:
        os.environ["AWS_PROFILE"] = resolved_profile
    os.environ["AWS_REGION"] = args.region
    os.environ["AWS_DEFAULT_REGION"] = args.region
    session = make_boto3_session(args.region, args.profile)
    inputs = resolve_acia_inputs(PROJECT_ROOT)

    target = ensure_agentcore_target_file(session=session, region=args.region, target_name=args.target)
    print(f"Local deployment target written (target={target['name']} region={target['region']} account redacted).")

    env = os.environ.copy()
    if resolved_profile:
        env["AWS_PROFILE"] = resolved_profile
    env["AWS_REGION"] = args.region
    env["AWS_DEFAULT_REGION"] = args.region
    env["ACIA_KB_ID"] = inputs["kb_id"]
    env["ACIA_AGENT_CONTEXT_ID"] = inputs["agent_context_id"]
    if inputs.get("agent_context_arn"):
        env["ACIA_AGENT_CONTEXT_ARN"] = inputs["agent_context_arn"]
    env["ACIA_SNAPSHOT_ID"] = inputs["snapshot_id"]
    env["ACIA_AS_OF_DATE"] = inputs["as_of_date"]

    # Prevent `agentcore deploy` from enabling account-wide Transaction Search or
    # rewriting project-pinned CDK deps; restore global CLI config right after.
    _ensure_agentcore_cdk_deps(env)
    pre_tracing = _tracing_snapshot(session)
    report: dict[str, Any] = {
        "started_at": utc_now(),
        "region": args.region,
        "target": args.target,
        "stack_name": stack_name,
        "tracing_pre": pre_tracing,
    }
    print(f"Running agentcore deploy (stack {stack_name})...")
    with _scoped_agentcore_config({"transactionSearch": False, "disableDependencyManagement": True}):
        proc = _run_agentcore(
            ["deploy", "--yes", "--target", args.target, "--region", args.region, "--json"],
            cwd=ASSISTANT_DIR,
            env=env,
            timeout=args.timeout_seconds,
        )
    tail = "\n".join((((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines())[-40:])
    report["deploy_exit_code"] = proc.returncode
    report["deploy_output_tail"] = redact_aws_text(tail)[-4000:]
    if proc.returncode != 0:
        print(redact_aws_text(tail))
        write_json(AGENTCORE_ARTIFACTS / "agentcore_deploy_report.json", report)
        raise RuntimeError(f"agentcore deploy failed with exit code {proc.returncode}")

    if not args.skip_policies:
        print("Provisioning Gateway policy engine policies...")
        from policy_provision import main as policy_main

        pol_argv = ["--apply", "--region", args.region]
        if args.profile:
            pol_argv += ["--profile", args.profile]
        policy_rc = policy_main(pol_argv)
        report["policies_exit_code"] = policy_rc
        if policy_rc != 0:
            write_json(AGENTCORE_ARTIFACTS / "agentcore_deploy_report.json", report)
            raise RuntimeError("policy_provision failed (see artifacts/identity/policy_provision.json)")

    state = fetch_agentcore_state(session, region=args.region, stack_name=stack_name, target_name=args.target)
    existing = json.loads(AGENTCORE_STATE_PATH.read_text(encoding="utf-8")) if AGENTCORE_STATE_PATH.exists() else {}
    if existing.get("tools"):
        state["tools"] = existing["tools"]
    write_json(AGENTCORE_STATE_PATH, state)
    report["gateways"] = {k: {"status": v.get("status"), "targets": v.get("targets")} for k, v in state["gateways"].items()}
    report["harnesses"] = {
        k: {
            "status": v.get("status"),
            "version": v.get("version"),
            "allowed_tools": v.get("allowed_tools"),
            "memory": v.get("memory"),
            "runtime_id_present": bool(v.get("runtime_id")),
        }
        for k, v in state["harnesses"].items()
    }
    report["policy_engines"] = {
        k: {"status": v.get("status"), "policies": sorted((v.get("policies") or {}).keys())}
        for k, v in (state.get("policy_engines") or {}).items()
    }
    report["tracing_post"] = _tracing_snapshot(session)
    report["completed_at"] = utc_now()
    report["elapsed_seconds"] = round(time.time() - started, 1)
    report["ok"] = True
    write_json(AGENTCORE_ARTIFACTS / "agentcore_deploy_report.json", report)
    mark_deployment_active(PROJECT_ROOT, region=args.region, agentcore=True)
    print(f"AgentCore deploy completed in {report['elapsed_seconds']}s.")
    print(f"Gateways: {sorted(state['gateways'])}; harnesses: {sorted(state['harnesses'])}")
    print(f"State: {AGENTCORE_STATE_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
