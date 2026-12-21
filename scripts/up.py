#!/usr/bin/env python3
"""Rebuild the Phase 1 data stack from local snapshot/config/scripts.

Default mode is a DRY RUN. Pass --apply only after explicit approval.
Steps: CDK deploy PocDataStack -> export stack outputs -> publish snapshot (S3,
S3 Tables, DynamoDB, KB bucket) -> trigger KB ingestion + smoke retrieval.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from aws_state import STACK_NAME, STACK_OUTPUTS_PATH, fetch_and_save_stack_outputs, require_outputs
from common import PROJECT_ROOT, load_config, make_boto3_session, resolve_aws_profile, utc_now, write_json

PHASE1_ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase1"
INFRA_DIR = PROJECT_ROOT / "infra"


def _cdk_env(region: str, profile: str | None) -> dict[str, str]:
    env = os.environ.copy()
    if profile:
        env["AWS_PROFILE"] = profile
    env["AWS_REGION"] = region
    env["AWS_DEFAULT_REGION"] = region
    env["CDK_DEFAULT_REGION"] = region
    env["ACIA_PHASE"] = "1"
    env.pop("CDK_DEFAULT_ACCOUNT", None)
    return env


def run_cdk(action: str, region: str, profile: str | None) -> None:
    cdk_bin = INFRA_DIR / "node_modules" / "aws-cdk" / "bin" / "cdk"
    node = shutil.which("node")
    if not node:
        raise RuntimeError("node executable not found in PATH")
    if not cdk_bin.exists():
        raise RuntimeError(f"CDK CLI not found at {cdk_bin}; run `npm ci` in acia/infra")
    if action == "deploy":
        cmd = [node, str(cdk_bin), "deploy", STACK_NAME, "--require-approval", "never", "--output", "cdk.out"]
    elif action == "destroy":
        cmd = [node, str(cdk_bin), "destroy", STACK_NAME, "--force", "--output", "cdk.out"]
    else:
        raise ValueError(action)
    print(f"Running CDK {action} for {STACK_NAME}...")
    proc = subprocess.run(cmd, cwd=str(INFRA_DIR), env=_cdk_env(region, profile), capture_output=True, text=True)
    tail = "\n".join((proc.stdout + "\n" + proc.stderr).splitlines()[-25:])
    if proc.returncode != 0:
        print(tail)
        raise RuntimeError(f"cdk {action} failed with exit code {proc.returncode}")
    print(f"CDK {action} completed.")
    # Print a short tail without identifiers/ARNs (CDK output includes outputs with account IDs; keep it minimal).
    for line in tail.splitlines():
        if line.strip().startswith(("✅", "Outputs:", "Stack ARN")) or "deploy" in line.lower() and "finished" in line.lower():
            continue
    return None


def _import_script(name: str):
    scripts_dir = str(PROJECT_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    return __import__(name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deploy/publish/sync the Phase 1 data stack")
    parser.add_argument("--apply", action="store_true", help="actually mutate AWS (default: dry run)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--skip-deploy", action="store_true")
    parser.add_argument("--skip-publish", action="store_true")
    parser.add_argument("--skip-sync", action="store_true")
    args = parser.parse_args(argv)

    cfg = load_config("sources")
    if not args.apply:
        print("DRY RUN: Phase 1 up sequence (no AWS calls):")
        print(f"  1. cdk deploy {STACK_NAME} (S3 buckets, S3 Tables bucket+namespace, DynamoDB, Glue DB+connection, Managed KB+2 data sources, IAM roles)")
        print("  2. export stack outputs -> artifacts/stack-outputs.json")
        print("  3. publish_snapshot.py --apply (raw/curated/KB S3 uploads, Iceberg tables, DynamoDB events)")
        print("  4. sync_kb.py --apply (ingestion jobs for both data sources + Retrieve smoke tests)")
        print("Re-run with --apply after explicit approval. Budget cap: $50; run `make down` when idle.")
        return 0

    started = time.time()
    resolved_profile = resolve_aws_profile(args.profile)
    if resolved_profile:
        os.environ["AWS_PROFILE"] = resolved_profile
    os.environ["AWS_REGION"] = args.region
    os.environ["AWS_DEFAULT_REGION"] = args.region
    report: dict[str, Any] = {"started_at": utc_now(), "region": args.region, "steps": {}}

    if not args.skip_deploy:
        run_cdk("deploy", args.region, resolved_profile)
        report["steps"]["cdk_deploy"] = "ok"

    session = make_boto3_session(args.region, args.profile)
    outputs = fetch_and_save_stack_outputs(session, STACK_NAME)
    require_outputs(outputs)
    report["steps"]["stack_outputs"] = "exported"
    print(f"Stack outputs exported to artifacts/stack-outputs.json (stack status {report.get('stack_status', 'ok')}).")

    publish = _import_script("publish_snapshot")
    sync_kb = _import_script("sync_kb")

    if not args.skip_publish:
        pub_argv = ["--apply", "--region", args.region]
        if args.profile:
            pub_argv += ["--profile", args.profile]
        rc = publish.main(pub_argv)
        report["steps"]["publish"] = {"exit_code": rc}
        if rc != 0:
            raise RuntimeError("publish_snapshot failed")

    if not args.skip_sync:
        sync_argv = ["--apply", "--region", args.region]
        if args.profile:
            sync_argv += ["--profile", args.profile]
        rc = sync_kb.main(sync_argv)
        report["steps"]["sync_kb"] = {"exit_code": rc}
        if rc != 0:
            raise RuntimeError("sync_kb failed (see artifacts/phase1/kb_sync.json)")

    report["completed_at"] = utc_now()
    report["elapsed_seconds"] = round(time.time() - started, 1)
    report["ok"] = True
    PHASE1_ARTIFACTS.mkdir(parents=True, exist_ok=True)
    write_json(PHASE1_ARTIFACTS / "up_report.json", report)
    print(f"Phase 1 up completed in {report['elapsed_seconds']}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
