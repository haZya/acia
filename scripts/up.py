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

from aws_state import STACK_NAME, STACK_OUTPUTS_PATH, fetch_and_save_stack_outputs, load_stack_outputs, require_outputs
from build_kb_docs import KB_DIR, build_kb_docs
from common import (
    PROJECT_ROOT,
    load_acl_roles,
    load_config,
    make_boto3_session,
    mark_deployment_active,
    redact_aws_text,
    resolve_aws_profile,
    sha256_file,
    utc_now,
    write_json,
)
from manifest import load_manifest
from plan_snapshot import PLAN_PATH

PHASE1_ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase1"
PHASE5_ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase5"
INFRA_DIR = PROJECT_ROOT / "infra"
CDK_STACK_ID = "PocDataStack"


def _cdk_env(region: str, profile: str | None, *, skip_kb_data_sources: bool = False) -> dict[str, str]:
    env = os.environ.copy()
    if profile:
        env["AWS_PROFILE"] = profile
    env["AWS_REGION"] = region
    env["AWS_DEFAULT_REGION"] = region
    env["CDK_DEFAULT_REGION"] = region
    env["ACIA_PHASE"] = os.environ.get("ACIA_PHASE", "5")
    env["ENABLE_HOSTED_UI"] = "false"  # PocDataStack only; optional PocWebStack is deployed by deploy_web.py
    env.pop("CDK_DEFAULT_ACCOUNT", None)
    if skip_kb_data_sources:
        env["ACIA_SKIP_KB_DATA_SOURCES"] = "true"
    else:
        env.pop("ACIA_SKIP_KB_DATA_SOURCES", None)
    return env


def run_cdk(action: str, region: str, profile: str | None, *, skip_kb_data_sources: bool = False) -> None:
    cdk_bin = INFRA_DIR / "node_modules" / "aws-cdk" / "bin" / "cdk"
    node = shutil.which("node")
    if not node:
        raise RuntimeError("node executable not found in PATH")
    if not cdk_bin.exists():
        raise RuntimeError(f"CDK CLI not found at {cdk_bin}; run `npm ci` in acia/infra")
    if action == "deploy":
        cmd = [node, str(cdk_bin), "deploy", CDK_STACK_ID, "--require-approval", "never", "--output", "cdk.out"]
    elif action == "destroy":
        cmd = [node, str(cdk_bin), "destroy", CDK_STACK_ID, "--force", "--output", "cdk.out"]
    else:
        raise ValueError(action)
    print(f"Running CDK {action} for {STACK_NAME}...")
    proc = subprocess.run(
        cmd, cwd=str(INFRA_DIR), env=_cdk_env(region, profile, skip_kb_data_sources=skip_kb_data_sources),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    tail = "\n".join(combined.splitlines()[-25:])
    if proc.returncode != 0:
        print(redact_aws_text(tail))
        raise RuntimeError(f"cdk {action} failed with exit code {proc.returncode}")
    print(f"CDK {action} completed.")


def stack_status(session) -> str | None:
    cfn = session.client("cloudformation")
    try:
        stacks = cfn.describe_stacks(StackName=STACK_NAME).get("Stacks", [])
        return stacks[0].get("StackStatus") if stacks else None
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code == "ValidationError" or "does not exist" in str(exc):
            return None
        raise


def wait_for_stable_stack(session, timeout: int = 1200, interval: int = 15) -> str | None:
    deadline = time.monotonic() + timeout
    while True:
        status = stack_status(session)
        if status is None or not status.endswith("_IN_PROGRESS"):
            return status
        if time.monotonic() >= deadline:
            raise TimeoutError(f"stack {STACK_NAME} still {status} after {timeout}s")
        time.sleep(interval)


def upload_global_acl(cfg: dict, outputs: dict[str, str], region: str, profile: str | None) -> None:
    """Generate KB docs/ACL with the real bucket and upload global-acl.json before data-source creation."""
    snapshot_id = str(cfg["snapshot_id"])
    manifest = load_manifest(snapshot_id)
    if not manifest:
        raise RuntimeError("missing snapshot manifest; run `make snapshot` first")
    plan = json.loads(Path(PLAN_PATH).read_text(encoding="utf-8"))
    roles = load_acl_roles()
    build_kb_docs(cfg, manifest, plan, roles, kb_bucket=outputs["KbBucketName"], out_dir=KB_DIR)
    acl_path = KB_DIR / "restricted" / "global-acl.json"
    digest = sha256_file(acl_path)
    s3 = make_boto3_session(region, profile).client("s3")
    s3.put_object(
        Bucket=outputs["KbBucketName"],
        Key="restricted/global-acl.json",
        Body=acl_path.read_bytes(),
        ContentType="application/json",
        Metadata={"sha256": digest, "snapshot-id": snapshot_id},
    )
    print("Uploaded restricted/global-acl.json for KB data-source validation (emails not printed).")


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
    parser.add_argument("--skip-context", action="store_true", help="skip Phase 2 Context provisioning")
    parser.add_argument("--skip-identity", action="store_true", help="skip Phase 4 KB identity settings")
    parser.add_argument("--skip-agentcore", action="store_true", help="skip the AgentCore deploy (data stack only)")
    parser.add_argument("--with-agentcore", action="store_true", help="legacy flag; AgentCore deploy is now on by default")
    args = parser.parse_args(argv)

    cfg = load_config("sources")
    hosted_flag = os.environ.get("ENABLE_HOSTED_UI", "false").strip().lower() in ("1", "true", "yes")
    if not args.apply:
        print("DRY RUN: ACIA up sequence (no AWS calls):")
        print(f"  1. fresh stack: cdk deploy {STACK_NAME} base resources -> upload restricted/global-acl.json -> deploy Managed KB data sources")
        print("     existing stack: cdk deploy updates in place")
        print("  2. export stack outputs -> artifacts/stack-outputs.json")
        if not args.skip_identity:
            print("  2b. identity_provision.py --apply --stage kb-identity (KB identity-aware retrieval mode + trusted identity source, optional if IdC absent)")
        print("  3. publish_snapshot.py --apply (raw/curated/KB S3 uploads, Iceberg tables, DynamoDB events)")
        print("  4. sync_kb.py --apply (ingestion jobs for both data sources + Retrieve smoke tests)")
        print("  5. context_provision.py --apply --stage all (Phase 2: ontology, connections, Agent Context, grounding, customization, instructions)")
        if not args.skip_agentcore:
            print("  6. agentcore_deploy.py --apply (Phase 3/4: AgentCore gateways, targets, harnesses, policies)")
        if hosted_flag:
            print("  7. deploy_web.py --apply (optional hosted public-corpus demo UI stack ENABLE_HOSTED_UI=true)")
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
        session = make_boto3_session(args.region, args.profile)
        status = wait_for_stable_stack(session)
        if status in ("ROLLBACK_COMPLETE", "CREATE_FAILED", "DELETE_FAILED"):
            raise RuntimeError(f"stack {STACK_NAME} is in {status}; run teardown/destroy before rebuilding")
        if status is None:
            # Fresh stack: the restricted KB data source validates that global-acl.json exists at creation.
            print("Fresh stack: phase 1 deploy (base resources without KB data sources)...")
            run_cdk("deploy", args.region, resolved_profile, skip_kb_data_sources=True)
            pre_outputs = fetch_and_save_stack_outputs(session, STACK_NAME)
            if not pre_outputs.get("KbBucketName"):
                raise RuntimeError("pre-deploy stack outputs missing KbBucketName")
            upload_global_acl(cfg, pre_outputs, args.region, args.profile)
            print("Fresh stack: phase 2 deploy (Managed KB data sources)...")
            run_cdk("deploy", args.region, resolved_profile, skip_kb_data_sources=False)
            report["steps"]["cdk_deploy"] = "two-phase ok"
        else:
            # Always use live stack outputs (never a possibly stale local file).
            existing = fetch_and_save_stack_outputs(session, STACK_NAME)
            if not existing.get("PublicDataSourceId"):
                if not existing.get("KbBucketName"):
                    raise RuntimeError("existing stack outputs missing KbBucketName")
                upload_global_acl(cfg, existing, args.region, args.profile)
            run_cdk("deploy", args.region, resolved_profile, skip_kb_data_sources=False)
            report["steps"]["cdk_deploy"] = "ok"

    session = make_boto3_session(args.region, args.profile)
    outputs = fetch_and_save_stack_outputs(session, STACK_NAME)
    require_outputs(outputs)
    report["steps"]["stack_outputs"] = "exported"
    print("Stack outputs exported to artifacts/stack-outputs.json.")

    if not args.skip_identity:
        identity = _import_script("identity_provision")
        id_argv = ["--apply", "--region", args.region, "--stage", "kb-identity", "--optional"]
        if args.profile:
            id_argv += ["--profile", args.profile]
        rc = identity.main(id_argv)
        report["steps"]["identity_provision"] = {"exit_code": rc}
        if rc != 0:
            raise RuntimeError("identity_provision failed (see artifacts/identity-state.json)")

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

    if not args.skip_context:
        print("Provisioning Phase 2 AWS Context semantic layer...")
        provision = _import_script("context_provision")
        ctx_argv = ["--apply", "--stage", "all", "--region", args.region]
        if args.profile:
            ctx_argv += ["--profile", args.profile]
        rc = provision.main(ctx_argv)
        report["steps"]["context_provision"] = {"exit_code": rc}
        if rc != 0:
            raise RuntimeError("context_provision failed (see artifacts/context-state.json and artifacts/phase2/)")

    if not args.skip_agentcore:
        print("Deploying AgentCore project (gateways, targets, harnesses, policies)...")
        deploy = _import_script("agentcore_deploy")
        ac_argv = ["--apply", "--region", args.region]
        if args.profile:
            ac_argv += ["--profile", args.profile]
        rc = deploy.main(ac_argv)
        report["steps"]["agentcore_deploy"] = {"exit_code": rc}
        if rc != 0:
            raise RuntimeError("agentcore_deploy failed (see artifacts/phase3/agentcore_deploy_report.json)")
        mark_deployment_active(PROJECT_ROOT, region=args.region, agentcore=True)

    if hosted_flag:
        print("Deploying optional hosted React UI stack (PocWebStack, public-corpus demo mode)...")
        deploy_web = _import_script("deploy_web")
        web_argv = ["--apply", "--region", args.region]
        if args.profile:
            web_argv += ["--profile", args.profile]
        rc = deploy_web.main(web_argv)
        report["steps"]["deploy_web"] = {"exit_code": rc}
        if rc != 0:
            raise RuntimeError("deploy_web failed (see artifacts/phase5/web-deploy-report.json)")

    report["completed_at"] = utc_now()
    report["elapsed_seconds"] = round(time.time() - started, 1)
    report["ok"] = True
    PHASE1_ARTIFACTS.mkdir(parents=True, exist_ok=True)
    write_json(PHASE1_ARTIFACTS / "up_report.json", report)
    PHASE5_ARTIFACTS.mkdir(parents=True, exist_ok=True)
    write_json(PHASE5_ARTIFACTS / "up_report.json", report)
    print(f"Up completed in {report['elapsed_seconds']}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
