#!/usr/bin/env python3
"""Rebuild the ACIA stack from local snapshot, config and scripts.

Dry run by default; pass --apply (with explicit approval) to mutate AWS. Steps:
deploy the data stack -> export stack outputs -> apply KB identity settings ->
publish the snapshot -> sync the Managed KB -> provision Context -> deploy
AgentCore and gateway policies -> optionally deploy the hosted UI
(ENABLE_HOSTED_UI=true).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any

from aws_state import (
    STACK_NAME,
    cdk_env,
    fetch_and_save_stack_outputs,
    get_stack,
    require_outputs,
    run_cdk_cli,
)
from build_kb_docs import generate_global_acl
from common import (
    PROJECT_ROOT,
    load_acl_roles,
    load_config,
    make_boto3_session,
    resolve_aws_profile,
    sha256_bytes,
    utc_now,
    write_json,
)

ARTIFACTS_DIR = PROJECT_ROOT / "artifacts"
CDK_STACK_ID = "PocDataStack"


def run_cdk(action: str, region: str, profile: str | None, *, skip_kb_data_sources: bool = False) -> None:
    env = cdk_env(
        region,
        profile,
        {
            "ENABLE_HOSTED_UI": "false",  # PocDataStack only; PocWebStack is deployed by deploy_web.py
            "ACIA_SKIP_KB_DATA_SOURCES": "true" if skip_kb_data_sources else None,
        },
    )
    run_cdk_cli(action, CDK_STACK_ID, env=env, label=STACK_NAME)


def stack_status(session) -> str | None:
    stack = get_stack(session.client("cloudformation"), STACK_NAME)
    return stack.get("StackStatus") if stack else None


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
    """Generate global-acl.json in memory and upload it before data-source creation."""
    snapshot_id = str(cfg["snapshot_id"])
    kb_bucket = outputs["KbBucketName"]
    roles = load_acl_roles()
    restricted_prefix = cfg["kb"].get("restricted_prefix", "restricted/")
    global_acl = generate_global_acl(
        kb_bucket, cfg.get("synthetic_restricted_docs", []) or [], roles, restricted_prefix=restricted_prefix
    )
    body = (json.dumps(global_acl, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    s3 = make_boto3_session(region, profile).client("s3")
    s3.put_object(
        Bucket=kb_bucket,
        Key=f"{restricted_prefix}global-acl.json",
        Body=body,
        ContentType="application/json",
        Metadata={"sha256": sha256_bytes(body), "snapshot-id": snapshot_id},
    )
    print("Uploaded restricted/global-acl.json for KB data-source validation (emails not printed).")


def _import_script(name: str):
    scripts_dir = str(PROJECT_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    return __import__(name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deploy and populate the ACIA stack")
    parser.add_argument("--apply", action="store_true", help="actually mutate AWS (default: dry run)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--skip-deploy", action="store_true")
    parser.add_argument("--skip-publish", action="store_true")
    parser.add_argument("--skip-sync", action="store_true")
    parser.add_argument("--skip-context", action="store_true", help="skip AWS Context provisioning")
    parser.add_argument("--skip-identity", action="store_true", help="skip KB identity settings")
    parser.add_argument("--skip-agentcore", action="store_true", help="skip the AgentCore deploy (data/Context only)")
    args = parser.parse_args(argv)

    cfg = load_config("sources")
    hosted_flag = os.environ.get("ENABLE_HOSTED_UI", "false").strip().lower() in ("1", "true", "yes")
    if not args.apply:
        print("DRY RUN: ACIA up sequence (no AWS calls):")
        if not args.skip_deploy:
            print(f"  1. fresh stack: cdk deploy {STACK_NAME} base resources -> upload restricted/global-acl.json -> deploy Managed KB data sources")
            print("     existing stack: cdk deploy updates in place")
        print("  2. export stack outputs -> artifacts/stack-outputs.json")
        if not args.skip_identity:
            print("  2b. identity_provision.py --apply --stage kb-identity (KB identity-aware retrieval mode + trusted identity source, optional if IdC absent)")
        if not args.skip_publish:
            print("  3. publish_snapshot.py --apply (raw/curated/KB S3 uploads, Iceberg tables, DynamoDB events)")
        if not args.skip_sync:
            print("  4. sync_kb.py --apply (ingestion jobs for both data sources + Retrieve smoke tests)")
        if not args.skip_context:
            print("  5. context_provision.py --apply --stage all (ontology, connections, Agent Context, grounding, customization, instructions)")
        if not args.skip_agentcore:
            print("  6. agentcore_deploy.py --apply (AgentCore gateways, targets, harnesses, policies)")
        if hosted_flag:
            print("  7. deploy_web.py --apply (optional hosted public-corpus demo UI stack, ENABLE_HOSTED_UI=true)")
        print("Re-run with --apply after explicit approval; run `make down` when idle.")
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
            print("Fresh stack: initial deploy (base resources without KB data sources)...")
            run_cdk("deploy", args.region, resolved_profile, skip_kb_data_sources=True)
            pre_outputs = fetch_and_save_stack_outputs(session, STACK_NAME)
            if not pre_outputs.get("KbBucketName"):
                raise RuntimeError("pre-deploy stack outputs missing KbBucketName")
            upload_global_acl(cfg, pre_outputs, args.region, args.profile)
            print("Fresh stack: second deploy (Managed KB data sources)...")
            run_cdk("deploy", args.region, resolved_profile, skip_kb_data_sources=False)
            report["steps"]["cdk_deploy"] = "two-step ok"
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
            raise RuntimeError("sync_kb failed (see artifacts/data/kb_sync.json)")

    if not args.skip_context:
        print("Provisioning the AWS Context semantic layer...")
        provision = _import_script("context_provision")
        ctx_argv = ["--apply", "--stage", "all", "--region", args.region]
        if args.profile:
            ctx_argv += ["--profile", args.profile]
        rc = provision.main(ctx_argv)
        report["steps"]["context_provision"] = {"exit_code": rc}
        if rc != 0:
            raise RuntimeError("context_provision failed (see artifacts/context-state.json and artifacts/context/)")

    if not args.skip_agentcore:
        print("Deploying AgentCore project (gateways, targets, harnesses, policies)...")
        deploy = _import_script("agentcore_deploy")
        ac_argv = ["--apply", "--region", args.region]
        if args.profile:
            ac_argv += ["--profile", args.profile]
        rc = deploy.main(ac_argv)
        report["steps"]["agentcore_deploy"] = {"exit_code": rc}
        if rc != 0:
            raise RuntimeError("agentcore_deploy failed (see artifacts/agentcore/agentcore_deploy_report.json)")

    if hosted_flag:
        print("Deploying optional hosted React UI stack (PocWebStack, public-corpus demo mode)...")
        deploy_web = _import_script("deploy_web")
        web_argv = ["--apply", "--region", args.region]
        if args.profile:
            web_argv += ["--profile", args.profile]
        rc = deploy_web.main(web_argv)
        report["steps"]["deploy_web"] = {"exit_code": rc}
        if rc != 0:
            raise RuntimeError("deploy_web failed (see artifacts/web/web-deploy-report.json)")

    report["completed_at"] = utc_now()
    report["elapsed_seconds"] = round(time.time() - started, 1)
    report["ok"] = True
    write_json(ARTIFACTS_DIR / "up_report.json", report)
    print(f"Up completed in {report['elapsed_seconds']}s. Report: artifacts/up_report.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
