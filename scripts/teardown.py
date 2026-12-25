#!/usr/bin/env python3
"""Tear down the ACIA PoC stack cleanly (export-safe teardown + tracing post-state).

Default mode is a DRY RUN. Pass --apply only after explicit approval.
Order:
  1. Delete ACIA-owned AWS Context resources (Agent Context -> curation
     policies -> connections -> custom ontologies; async waits).
  2. Empty versioned raw + KB S3 buckets (all object versions/delete markers).
  3. Delete Iceberg tables in the S3 Tables namespace (created by PyIceberg, not CFN).
  4. cdk destroy PocDataStack and wait for DELETE_COMPLETE.
  5. Verify no corp-intel-poc-* S3/S3 Tables/DynamoDB/Glue/KB/IAM or ACIA-owned
     Context resources remain.
  6. Apply tracing post-state rule via toggle_tracing.py off --apply (no-op if pre-state XRay and already off).
Local snapshot/curated/KB/artifacts/context-state remain so `make up` can rebuild.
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

from botocore.config import Config

from aws_state import STACK_NAME, fetch_and_save_stack_outputs
from common import (
    PROJECT_ROOT,
    make_boto3_session,
    mark_deployment_torn_down,
    redact_aws_text,
    resolve_aws_profile,
    utc_now,
    write_deployment_status,
    write_json,
)
from context_provision import (
    S3TABLES_GLUE_CATALOG_NAME,
    STATE_PATH as CONTEXT_STATE_PATH,
    cleanup_context_resources,
    load_state as load_context_state,
    verify_context_clean,
)

PHASE1_ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase1"
PHASE3_ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase3"
PHASE4_ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase4"
PHASE5_ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase5"
INFRA_DIR = PROJECT_ROOT / "infra"
CDK_STACK_ID = "PocDataStack"
AGENTCORE_STACK_NAME = "AgentCore-CorpIntelAssistant-default"
AGENTCORE_STATE_PATH = PROJECT_ROOT / "artifacts" / "agentcore-state.json"
AGENTCORE_EVAL_LOG_PREFIX = "/acia/phase3/eval-"
WEB_STACK_NAME = "corp-intel-poc-web"
WEB_LOG_GROUP_PREFIX = "/aws/lambda/corp-intel-poc-web"


def _cdk_env(region: str, profile: str | None) -> dict[str, str]:
    env = os.environ.copy()
    if profile:
        env["AWS_PROFILE"] = profile
    env["AWS_REGION"] = region
    env["AWS_DEFAULT_REGION"] = region
    env["CDK_DEFAULT_REGION"] = region
    env["ACIA_PHASE"] = os.environ.get("ACIA_PHASE", "2")
    env["ENABLE_HOSTED_UI"] = "false"  # PocDataStack only; web stack is deleted directly
    env.pop("CDK_DEFAULT_ACCOUNT", None)
    env.pop("ACIA_SKIP_KB_DATA_SOURCES", None)
    return env


def run_cdk_destroy(region: str, profile: str | None) -> None:
    cdk_bin = INFRA_DIR / "node_modules" / "aws-cdk" / "bin" / "cdk"
    node = shutil.which("node")
    if not node:
        raise RuntimeError("node executable not found in PATH")
    if not cdk_bin.exists():
        raise RuntimeError(f"CDK CLI not found at {cdk_bin}; run `npm ci` in acia/infra")
    cmd = [node, str(cdk_bin), "destroy", CDK_STACK_ID, "--force", "--output", "cdk.out"]
    print(f"Running CDK destroy for {STACK_NAME}...")
    proc = subprocess.run(
        cmd, cwd=str(INFRA_DIR), env=_cdk_env(region, profile), capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        print(redact_aws_text("\n".join(((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines()[-25:])))
        raise RuntimeError(f"cdk destroy failed with exit code {proc.returncode}")
    print("CDK destroy command completed.")


def empty_bucket(s3, bucket: str) -> int:
    deleted = 0
    while True:
        resp = s3.list_object_versions(Bucket=bucket, MaxKeys=1000)
        objects = []
        for v in resp.get("Versions", []) or []:
            objects.append({"Key": v["Key"], "VersionId": v["VersionId"]})
        for d in resp.get("DeleteMarkers", []) or []:
            objects.append({"Key": d["Key"], "VersionId": d["VersionId"]})
        if not objects:
            break
        for i in range(0, len(objects), 1000):
            chunk = objects[i:i + 1000]
            r = s3.delete_objects(Bucket=bucket, Delete={"Objects": chunk, "Quiet": True})
            if r.get("Errors"):
                raise RuntimeError(f"failed to delete {len(r['Errors'])} objects from bucket")
            # Quiet mode omits successful deletions from the response; count the chunk we sent.
            deleted += len(chunk)
        if not resp.get("IsTruncated"):
            # loop again to catch any newly listed versions/markers
            continue
    return deleted


def empty_bucket_plain(s3, bucket: str) -> int:
    """Delete all objects from an unversioned bucket (web bucket)."""
    deleted = 0
    try:
        paginator = s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket):
            objects = [{"Key": obj["Key"]} for obj in (page.get("Contents") or []) if obj.get("Key")]
            if not objects:
                continue
            for i in range(0, len(objects), 1000):
                chunk = objects[i:i + 1000]
                resp = s3.delete_objects(Bucket=bucket, Delete={"Objects": chunk, "Quiet": True})
                if resp.get("Errors"):
                    raise RuntimeError(f"failed to delete {len(resp['Errors'])} objects from web bucket")
                deleted += len(chunk)
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code in ("NoSuchBucket", "404"):
            return deleted
        raise
    return deleted


def cleanup_web_stack(session, *, timeout: int = 1200) -> dict[str, Any]:
    """Delete the optional Phase 5 hosted UI stack, empty its bucket and remove its log groups."""
    cfn = session.client("cloudformation")
    s3 = session.client("s3")
    logs = session.client("logs")
    action = "not-found"
    status = "DELETE_COMPLETE"
    bucket = None
    deleted_objects = 0
    try:
        stacks = cfn.describe_stacks(StackName=WEB_STACK_NAME).get("Stacks", [])
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code == "ValidationError" or "does not exist" in str(exc):
            stacks = []
        else:
            raise
    if stacks:
        outputs = {o["OutputKey"]: o["OutputValue"] for o in stacks[0].get("Outputs", []) if "OutputKey" in o}
        bucket = outputs.get("WebBucketName")
        current = stacks[0].get("StackStatus", "")
        if current == "DELETE_COMPLETE":
            action = "already-deleted"
        else:
            deadline = time.monotonic() + timeout
            while str(current).endswith("_IN_PROGRESS"):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"web stack still {current} before delete")
                time.sleep(10)
                current = cfn.describe_stacks(StackName=WEB_STACK_NAME)["Stacks"][0].get("StackStatus", "")
            if bucket:
                try:
                    deleted_objects = empty_bucket_plain(s3, bucket)
                except Exception as exc:  # noqa: BLE001
                    code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
                    if code not in ("NoSuchBucket", "404"):
                        raise
            cfn.delete_stack(StackName=WEB_STACK_NAME)
            action = "delete-requested"
            deadline = time.monotonic() + timeout
            while True:
                try:
                    st = cfn.describe_stacks(StackName=WEB_STACK_NAME).get("Stacks", [])
                except Exception as exc:  # noqa: BLE001
                    code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
                    if code == "ValidationError" or "does not exist" in str(exc):
                        status = "DELETE_COMPLETE"
                        break
                    raise
                if not st or st[0].get("StackStatus") == "DELETE_COMPLETE":
                    status = "DELETE_COMPLETE"
                    break
                if st[0].get("StackStatus") == "DELETE_FAILED":
                    status = "DELETE_FAILED"
                    raise RuntimeError(f"web stack deletion failed: {st[0].get('StackStatusReason', '')}")
                if time.monotonic() >= deadline:
                    status = "DELETE_TIMEOUT"
                    break
                time.sleep(10)
    # Remove our Lambda log group (including any created earlier by a prior run).
    log_names: list[str] = []
    try:
        resp = logs.describe_log_groups(logGroupNamePrefix=WEB_LOG_GROUP_PREFIX)
        log_names = [str(g.get("logGroupName")) for g in resp.get("logGroups", []) if g.get("logGroupName")]
        if resp.get("nextToken"):
            token = resp["nextToken"]
            while token:
                resp = logs.describe_log_groups(logGroupNamePrefix=WEB_LOG_GROUP_PREFIX, nextToken=token)
                log_names.extend(str(g.get("logGroupName")) for g in resp.get("logGroups", []) if g.get("logGroupName"))
                token = resp.get("nextToken")
    except Exception:  # noqa: BLE001
        log_names = []
    log_cleanup = _delete_log_groups(logs, log_names)
    return {
        "stack_name": WEB_STACK_NAME,
        "action": action,
        "status": status,
        "deleted_objects": deleted_objects,
        "log_groups_deleted": log_cleanup["deleted"],
        "log_group_errors": log_cleanup["errors"],
        "ok": status == "DELETE_COMPLETE" and not log_cleanup["errors"],
    }


def delete_s3tables_tables(s3tables, table_bucket_arn: str, namespace: str = "corp_intel") -> int:
    deleted = 0
    token = None
    while True:
        kw: dict[str, Any] = {"tableBucketARN": table_bucket_arn, "namespace": namespace}
        if token:
            kw["continuationToken"] = token
        try:
            resp = s3tables.list_tables(**kw)
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
            if code in ("NotFoundException", "ResourceNotFoundException"):
                return deleted
            raise
        for t in resp.get("tables", []) or []:
            name = t.get("name")
            if not name:
                continue
            try:
                s3tables.delete_table(tableBucketARN=table_bucket_arn, namespace=namespace, name=name)
                deleted += 1
            except Exception as exc:  # noqa: BLE001
                code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
                if code not in ("NotFoundException", "ResourceNotFoundException"):
                    raise
        token = resp.get("continuationToken")
        if not token:
            break
    return deleted


def wait_stack_deleted(cfn, stack_name: str, timeout: int = 1200, interval: int = 10) -> str:
    deadline = time.monotonic() + timeout
    while True:
        try:
            stacks = cfn.describe_stacks(StackName=stack_name).get("Stacks", [])
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
            if code == "ValidationError" or "does not exist" in str(exc):
                return "DELETE_COMPLETE"
            raise
        if not stacks:
            return "DELETE_COMPLETE"
        status = stacks[0].get("StackStatus", "")
        if status == "DELETE_COMPLETE":
            return status
        if status == "DELETE_FAILED":
            reasons = stacks[0].get("StackStatusReason", "")
            raise RuntimeError(f"stack deletion failed: {reasons}")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"stack still {status} after {timeout}s")
        time.sleep(interval)


def _delete_log_groups(logs, names: list[str]) -> dict[str, Any]:
    deleted: list[str] = []
    errors: dict[str, str] = {}
    for name in sorted(set(n for n in names if n)):
        try:
            logs.delete_log_group(logGroupName=name)
            deleted.append(name)
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
            if code == "ResourceNotFoundException":
                continue
            errors[name] = str(code)
    return {"deleted": deleted, "errors": errors}


def collect_agentcore_log_groups(session, state: dict[str, Any] | None = None) -> list[str]:
    """Find PoC-owned AgentCore harness runtime log groups and evaluation result log groups."""
    names: list[str] = []
    if state:
        for harness in (state.get("harnesses") or {}).values():
            if isinstance(harness, dict) and harness.get("log_group"):
                names.append(str(harness["log_group"]))
    try:
        control = session.client("bedrock-agentcore-control", config=Config(read_timeout=30, connect_timeout=10))
        token = None
        while True:
            kw: dict[str, Any] = {"maxResults": 100}
            if token:
                kw["nextToken"] = token
            resp = control.list_harnesses(**kw)
            for item in resp.get("harnesses", []) or []:
                name = str(item.get("harnessName") or "")
                if not name.startswith("CorpIntelAssistant_"):
                    continue
                try:
                    detail = control.get_harness(harnessId=item["harnessId"]).get("harness", {})
                    runtime_id = (((detail.get("environment") or {}).get("agentCoreRuntimeEnvironment") or {}).get("agentRuntimeId"))
                    if runtime_id:
                        names.append(f"/aws/bedrock-agentcore/runtimes/{runtime_id}-DEFAULT")
                except Exception:  # noqa: BLE001 - best effort before stack deletion
                    pass
            token = resp.get("nextToken")
            if not token:
                break
    except Exception:  # noqa: BLE001 - access limitations should not block teardown
        pass
    try:
        logs = session.client("logs")
        resp = logs.describe_log_groups(logGroupNamePrefix=AGENTCORE_EVAL_LOG_PREFIX)
        for group in resp.get("logGroups", []) or []:
            names.append(str(group.get("logGroupName")))
    except Exception:  # noqa: BLE001
        pass
    return sorted(set(names))


def cleanup_agentcore(session, *, stack_name: str = AGENTCORE_STACK_NAME, timeout: int = 900) -> dict[str, Any]:
    """Delete the AgentCore CDK stack and PoC-owned harness/eval log groups."""
    state: dict[str, Any] = {}
    if AGENTCORE_STATE_PATH.exists():
        try:
            state = json.loads(AGENTCORE_STATE_PATH.read_text(encoding="utf-8"))
        except ValueError:
            state = {}
    log_groups = collect_agentcore_log_groups(session, state)
    cfn = session.client("cloudformation")
    action = "not-found"
    status = "DELETE_COMPLETE"
    try:
        stacks = cfn.describe_stacks(StackName=stack_name).get("Stacks", [])
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code == "ValidationError" or "does not exist" in str(exc):
            stacks = []
        else:
            raise
    if stacks:
        current = stacks[0].get("StackStatus", "")
        if current == "DELETE_COMPLETE":
            action = "already-deleted"
        else:
            cfn.delete_stack(StackName=stack_name)
            action = "delete-requested"
            deadline = time.monotonic() + timeout
            while True:
                try:
                    st = cfn.describe_stacks(StackName=stack_name).get("Stacks", [])
                except Exception as exc:  # noqa: BLE001
                    code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
                    if code == "ValidationError" or "does not exist" in str(exc):
                        status = "DELETE_COMPLETE"
                        break
                    raise
                if not st or st[0].get("StackStatus") == "DELETE_COMPLETE":
                    status = "DELETE_COMPLETE"
                    break
                if st[0].get("StackStatus") == "DELETE_FAILED":
                    status = "DELETE_FAILED"
                    raise RuntimeError(f"AgentCore stack deletion failed: {st[0].get('StackStatusReason', '')}")
                if time.monotonic() >= deadline:
                    status = "DELETE_TIMEOUT"
                    break
                time.sleep(10)
    logs = session.client("logs")
    log_cleanup = _delete_log_groups(logs, log_groups)
    return {
        "stack_name": stack_name,
        "action": action,
        "status": status,
        "ok": status == "DELETE_COMPLETE" and not log_cleanup["errors"],
        "log_groups_deleted": log_cleanup["deleted"],
        "log_group_errors": log_cleanup["errors"],
    }


def verify_clean(session, region: str) -> dict[str, Any]:
    prefix = "corp-intel-poc-"
    errors: dict[str, str] = {}

    def safe(label: str, fn, default):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
            errors[label] = str(code)
            return default

    s3 = session.client("s3")
    buckets = safe("s3", lambda: [b["Name"] for b in s3.list_buckets().get("Buckets", []) if b["Name"].startswith(prefix)], [])
    s3t = session.client("s3tables")
    table_buckets = safe("s3tables", lambda: [b.get("name") for b in s3t.list_table_buckets().get("tableBuckets", []) if str(b.get("name", "")).startswith(prefix)], [])
    ddb = session.client("dynamodb")
    tables = safe("dynamodb", lambda: [t for t in ddb.list_tables().get("TableNames", []) if t.startswith(prefix)], [])
    glue = session.client("glue")
    connections = safe("glue", lambda: [c["Name"] for c in glue.get_connections().get("ConnectionList", []) if c["Name"].startswith(prefix)], [])
    glue_databases = safe("glue", lambda: [d["Name"] for d in glue.get_databases().get("DatabaseList", []) if d["Name"] in ("corp_intel", f"{prefix}corp-intel-poc")], [])
    iam = session.client("iam")
    roles: list[str] = []

    def _roles() -> list[str]:
        out: list[str] = []
        for page in iam.get_paginator("list_roles").paginate():
            out.extend(r["RoleName"] for r in page.get("Roles", []) if r["RoleName"].startswith(prefix))
        return out

    roles = safe("iam", _roles, [])

    def _kbs() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        token = None
        while True:
            kw: dict[str, Any] = {"maxResults": 20}
            if token:
                kw["nextToken"] = token
            resp = session.client("bedrock-agent").list_knowledge_bases(**kw)
            out.extend(k for k in resp.get("knowledgeBaseSummaries", []) if str(k.get("name", "")).startswith(prefix))
            token = resp.get("nextToken")
            if not token:
                break
        return out

    kbs = safe("bedrock-agent", _kbs, [])
    control = session.client("bedrock-agentcore-control", config=Config(read_timeout=30, connect_timeout=10))
    agentcore_gateways = safe(
        "agentcore-control",
        lambda: [g.get("name") for g in control.list_gateways().get("items", []) if str(g.get("name", "")).startswith("CorpIntelAssistant-")],
        [],
    )
    agentcore_harnesses = safe(
        "agentcore-control",
        lambda: [h.get("harnessName") for h in control.list_harnesses().get("harnesses", []) if str(h.get("harnessName", "")).startswith("CorpIntelAssistant_")],
        [],
    )
    agentcore_policy_engines = safe(
        "agentcore-control",
        lambda: [e.get("name") for e in control.list_policy_engines().get("policyEngines", []) if str(e.get("name", "")).startswith("CorpIntelAssistant_")],
        [],
    )
    agentcore_stack_present = False
    try:
        st = cfn.describe_stacks(StackName=AGENTCORE_STACK_NAME).get("Stacks", [])
        agentcore_stack_present = bool(st and st[0].get("StackStatus") != "DELETE_COMPLETE")
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code != "ValidationError" and "does not exist" not in str(exc):
            errors["agentcore_stack"] = str(code)
    web_stack_present = False
    try:
        st = cfn.describe_stacks(StackName=WEB_STACK_NAME).get("Stacks", [])
        web_stack_present = bool(st and st[0].get("StackStatus") != "DELETE_COMPLETE")
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code != "ValidationError" and "does not exist" not in str(exc):
            errors["web_stack"] = str(code)
    lambda_client = session.client("lambda")

    def _web_functions() -> list[str]:
        out: list[str] = []
        paginator = lambda_client.get_paginator("list_functions")
        for page in paginator.paginate():
            for fn in page.get("Functions", []) or []:
                name = str(fn.get("FunctionName") or "")
                if name.startswith("corp-intel-poc-web"):
                    out.append(name)
        return out

    web_lambda_functions = safe("lambda", _web_functions, [])
    cloudfront_client = session.client("cloudfront")

    def _web_distributions() -> list[str]:
        out: list[str] = []
        resp = cloudfront_client.list_distributions()
        items = (resp.get("DistributionList") or {}).get("Items") or []
        for dist in items:
            comment = str(dist.get("Comment") or "")
            if "corp-intel-poc-web" in comment:
                out.append(str(dist.get("Id")))
        return out

    web_cloudfront_distributions = safe("cloudfront", _web_distributions, [])
    logs_client = session.client("logs")
    web_log_groups = safe(
        "logs",
        lambda: [g.get("logGroupName") for g in logs_client.describe_log_groups(logGroupNamePrefix=WEB_LOG_GROUP_PREFIX).get("logGroups", [])],
        [],
    )
    ctx_client = session.client("context", config=Config(read_timeout=120, connect_timeout=10, retries={"max_attempts": 2}))
    context_info = verify_context_clean(ctx_client)
    for k, v in (context_info.get("context_verification_errors") or {}).items():
        errors[k] = v
    return {
        "s3_buckets": buckets,
        "s3tables_buckets": table_buckets,
        "dynamodb_tables": tables,
        "glue_connections": connections,
        "glue_databases": glue_databases,
        "iam_roles": roles,
        "knowledge_bases": [k.get("name") for k in kbs],
        "agentcore_gateways": agentcore_gateways,
        "agentcore_harnesses": agentcore_harnesses,
        "agentcore_policy_engines": agentcore_policy_engines,
        "agentcore_stack_present": agentcore_stack_present,
        "web_stack_present": web_stack_present,
        "web_lambda_functions": web_lambda_functions,
        "web_cloudfront_distributions": web_cloudfront_distributions,
        "web_log_groups": web_log_groups,
        "context_agent_contexts": context_info.get("context_agent_contexts", []),
        "context_connections": context_info.get("context_connections", []),
        "context_ontologies": context_info.get("context_ontologies", []),
        "context_curation_policies": context_info.get("context_curation_policies", []),
        "verification_errors": errors,
        "clean": not any([
            buckets,
            table_buckets,
            tables,
            connections,
            glue_databases,
            roles,
            kbs,
            agentcore_gateways,
            agentcore_harnesses,
            agentcore_policy_engines,
            agentcore_stack_present,
            web_stack_present,
            web_lambda_functions,
            web_cloudfront_distributions,
            web_log_groups,
        ])
        and bool(context_info.get("context_clean")),
    }


def cleanup_s3tables_glue_catalog(session, state_path: Path = CONTEXT_STATE_PATH) -> dict[str, Any]:
    """Delete the s3tablescatalog federated catalog only if this PoC created it."""
    state = load_context_state(state_path)
    info = state.get("s3tables_glue_integration") or {}
    if not info.get("created_by_poc"):
        return {"action": "not-created-by-poc", "ok": True}
    glue = session.client("glue")
    try:
        glue.delete_catalog(CatalogId=S3TABLES_GLUE_CATALOG_NAME)
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
        if code in ("EntityNotFoundException", "ResourceNotFoundException"):
            return {"action": "already-absent", "ok": True}
        return {"action": "delete-failed", "code": code, "ok": False}
    deadline = time.monotonic() + 120
    while True:
        try:
            glue.get_catalog(CatalogId=S3TABLES_GLUE_CATALOG_NAME)
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
            if code in ("EntityNotFoundException", "ResourceNotFoundException"):
                return {"action": "deleted", "ok": True}
        if time.monotonic() >= deadline:
            return {"action": "delete-requested-not-verified", "ok": False}
        time.sleep(5)


def apply_glue_discovery_post_state(glue_client, pre_state_path: Path) -> dict[str, Any]:
    """Restore Glue Data Catalog auto-discovery to the recorded pre-state."""
    if not pre_state_path.exists():
        return {"action": "no-pre-state", "ok": True}
    pre = json.loads(pre_state_path.read_text(encoding="utf-8"))
    want = pre.get("mode")
    if want not in ("OPTED_IN", "OPTED_OUT"):
        return {"action": "invalid-pre-state", "ok": False}
    current = glue_client.get_catalog_discovery().get("Mode")
    if current == want:
        return {"action": "noop-already-at-pre-state", "mode": current, "ok": True}
    glue_client.put_catalog_discovery(Mode=want)
    deadline = time.monotonic() + 60
    while True:
        now_mode = glue_client.get_catalog_discovery().get("Mode")
        if now_mode == want:
            return {"action": "restored", "from": current, "to": now_mode, "ok": True}
        if time.monotonic() >= deadline:
            return {"action": "restore-not-verified", "from": current, "to": now_mode, "want": want, "ok": False}
        time.sleep(3)


def apply_tracing_post_state(region: str, profile: str | None) -> dict[str, Any]:
    env = os.environ.copy()
    if profile:
        env["AWS_PROFILE"] = profile
    env["AWS_REGION"] = region
    env["AWS_DEFAULT_REGION"] = region
    script = PROJECT_ROOT / "scripts" / "toggle_tracing.py"
    proc = subprocess.run(
        [sys.executable, str(script), "off", "--apply", "--region", region],
        cwd=str(PROJECT_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()[-800:]
    return {"exit_code": proc.returncode, "output": output}


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    except Exception:  # noqa: BLE001 - non-reconfigurable stream in tests/pipes
        pass
    parser = argparse.ArgumentParser(description="Tear down the Phase 1 data stack")
    parser.add_argument("--apply", action="store_true", help="actually delete/empty AWS resources (default: dry run)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--skip-verify", action="store_true")
    parser.add_argument("--skip-context", action="store_true", help="skip AWS Context resource cleanup (not recommended)")
    parser.add_argument("--skip-agentcore", action="store_true", help="skip AgentCore stack/harness/eval cleanup (not recommended)")
    parser.add_argument("--skip-web", action="store_true", help="skip optional hosted UI stack cleanup")
    parser.add_argument("--context-timeout", type=float, default=420.0, help="seconds to wait for Context deletes (ontology cooldown)")
    args = parser.parse_args(argv)

    if not args.apply:
        print("DRY RUN: ACIA teardown sequence (no AWS calls):")
        print("  0. delete Phase 4 Gateway policy policies, then delete AgentCore CDK stack (gateways/harnesses/policy engine) and PoC-owned harness runtime + evaluation log groups")
        print("  0b. if present, empty and delete the optional Phase 5 hosted UI stack (PocWebStack) and its Lambda log groups")
        print("  1. delete ACIA-owned Context resources (Agent Context, curation policy, connections, custom ontologies) and wait")
        print("  2. empty versioned raw and KB S3 buckets (all versions/delete markers)")
        print("  2b. Lake Formation cleanup (if configured): revoke demo grants, restore IAM catalog defaults, deregister S3 Tables location")
        print("  3. delete Iceberg tables in S3 Tables namespace corp_intel")
        print("  4. cdk destroy corp-intel-poc-data and wait for DELETE_COMPLETE")
        print("  5. delete PoC-created Glue s3tablescatalog federated catalog (if recorded)")
        print("  6. verify no corp-intel-poc-* resources remain (S3, S3 Tables, DynamoDB, Glue, IAM, KB, Context, AgentCore)")
        print("  7. apply Transaction Search and Glue catalog discovery post-state rules")
        print("Re-run with --apply after explicit approval. Local snapshot/curated/KB/artifacts/context-state are kept.")
        return 0

    started = time.time()
    resolved_profile = resolve_aws_profile(args.profile)
    if resolved_profile:
        os.environ["AWS_PROFILE"] = resolved_profile
    os.environ["AWS_REGION"] = args.region
    os.environ["AWS_DEFAULT_REGION"] = args.region
    session = make_boto3_session(args.region, args.profile)
    cfn = session.client("cloudformation")
    report: dict[str, Any] = {"started_at": utc_now(), "region": args.region, "steps": {}}

    # 0b. Optional hosted UI stack (independent of data/AgentCore stacks).
    if not args.skip_web:
        print("Deleting optional Phase 5 hosted UI stack (PocWebStack) if present...")
        web_cleanup = cleanup_web_stack(session)
        report["steps"]["web_cleanup"] = web_cleanup
        print(
            f"Hosted UI cleanup ok={web_cleanup.get('ok')} action={web_cleanup.get('action')} "
            f"status={web_cleanup.get('status')} deleted_objects={web_cleanup.get('deleted_objects')} "
            f"log_groups_deleted={len(web_cleanup.get('log_groups_deleted', []))}"
        )

    # 0. AgentCore stack + harness/eval log groups first (harnesses/gateways).
    if not args.skip_agentcore:
        print("Deleting Phase 4 Gateway policy policies before AgentCore stack teardown...")
        try:
            from policy_provision import main as policy_main

            pol_argv = ["--apply", "--delete", "--only-managed", "--region", args.region]
            if args.profile:
                pol_argv += ["--profile", args.profile]
            policy_rc = policy_main(pol_argv)
            report["steps"]["policy_cleanup"] = {"exit_code": policy_rc}
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
            report["steps"]["policy_cleanup"] = {"error": str(code), "ok": False}
            print(f"Policy cleanup warning: {code}")
        print("Deleting AgentCore stack and PoC-owned AgentCore log groups...")
        agentcore_cleanup = cleanup_agentcore(session)
        report["steps"]["agentcore_cleanup"] = agentcore_cleanup
        print(
            f"AgentCore cleanup ok={agentcore_cleanup.get('ok')} action={agentcore_cleanup.get('action')} "
            f"status={agentcore_cleanup.get('status')} log_groups_deleted={len(agentcore_cleanup.get('log_groups_deleted', []))}"
        )

    # 1. Context resources first: connections/ontology cannot be deleted while
    # the Agent Context still maps them.
    if not args.skip_context:
        from botocore.config import Config

        ctx_client = session.client(
            "context", config=Config(read_timeout=220, connect_timeout=10, retries={"max_attempts": 2})
        )
        print("Deleting ACIA-owned AWS Context resources (Agent Context, curation policy, connections, ontologies)...")
        context_cleanup = cleanup_context_resources(
            ctx_client,
            state_path=CONTEXT_STATE_PATH,
            timeout=args.context_timeout,
            log=lambda msg: print("  " + msg),
        )
        report["steps"]["context_cleanup"] = context_cleanup
        print(f"Context cleanup clean={context_cleanup.get('clean')} steps={len(context_cleanup.get('steps', {}))} errors={context_cleanup.get('errors')}")

    outputs: dict[str, str] = {}
    stack_exists = True
    try:
        stacks = cfn.describe_stacks(StackName=STACK_NAME).get("Stacks", [])
        if not stacks:
            stack_exists = False
        else:
            outputs = {o["OutputKey"]: o["OutputValue"] for o in stacks[0].get("Outputs", []) if "OutputKey" in o}
            report["stack_status_before"] = stacks[0].get("StackStatus")
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code == "ValidationError" or "does not exist" in str(exc):
            stack_exists = False
        else:
            raise

    s3 = session.client("s3")
    # Clean up the optional Phase 4 Lake Formation spike while the table bucket and
    # catalog still exist: revoke user grants, restore IAM catalog defaults and
    # deregister the S3 Tables location before S3 Tables objects and the stack go.
    from lf_provision import cleanup_lf

    lf_cleanup = cleanup_lf(
        session, args.region, outputs=outputs or None, log=lambda msg: print("  " + msg)
    )
    report["steps"]["lf_cleanup"] = lf_cleanup
    print(f"Lake Formation cleanup: action={lf_cleanup.get('action')} ok={lf_cleanup.get('ok')}")
    for key in ("RawBucketName", "KbBucketName"):
        bucket = outputs.get(key)
        if bucket:
            try:
                n = empty_bucket(s3, bucket)
                report["steps"][f"empty_{key}"] = {"deleted_objects": n}
                print(f"Emptied {key}: {n} object versions/delete markers deleted")
            except Exception as exc:  # noqa: BLE001
                code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
                if code in ("NoSuchBucket", "404", "NoSuchKey"):
                    print(f"{key} already absent")
                else:
                    raise

    table_bucket_arn = outputs.get("TableBucketArn")
    if table_bucket_arn:
        s3t = session.client("s3tables")
        n = delete_s3tables_tables(s3t, table_bucket_arn)
        report["steps"]["delete_iceberg_tables"] = {"deleted_tables": n}
        print(f"Deleted {n} Iceberg tables from S3 Tables namespace corp_intel")

    if stack_exists:
        # Wait for any in-progress rollback/update before destroying.
        wait_deadline = time.monotonic() + 1200
        while True:
            st = cfn.describe_stacks(StackName=STACK_NAME)["Stacks"][0].get("StackStatus", "")
            if not st.endswith("_IN_PROGRESS"):
                break
            if time.monotonic() >= wait_deadline:
                raise TimeoutError(f"stack still {st} before destroy")
            time.sleep(10)
        run_cdk_destroy(args.region, resolved_profile)
        status = wait_stack_deleted(cfn, STACK_NAME)
        report["steps"]["cdk_destroy"] = status
        print(f"Stack deletion status: {status}")
    else:
        report["steps"]["cdk_destroy"] = "stack-not-found"
        print("Stack not found; nothing to destroy.")

    # Delete the PoC-created Glue S3 Tables federated catalog after the stack is gone.
    s3tables_catalog_cleanup = cleanup_s3tables_glue_catalog(session, CONTEXT_STATE_PATH)
    report["steps"]["s3tables_glue_catalog_cleanup"] = s3tables_catalog_cleanup
    print(f"S3 Tables Glue catalog cleanup: {s3tables_catalog_cleanup}")

    # Wait briefly for asynchronous KB deletion to settle before verification.
    deadline = time.monotonic() + 300
    clean_info: dict[str, Any] = {}
    while True:
        clean_info = verify_clean(session, args.region) if not args.skip_verify else {"skipped": True}
        if args.skip_verify or clean_info.get("clean") or time.monotonic() >= deadline:
            break
        time.sleep(10)
    report["verification"] = clean_info
    if clean_info.get("verification_errors"):
        print(f"Verification API limitations (relied on CloudFormation DELETE_COMPLETE): {clean_info['verification_errors']}")
    print(f"Verification clean={clean_info.get('clean')} {({k: v for k, v in clean_info.items() if k not in ('clean', 'verification_errors') and v})}")

    tracing = apply_tracing_post_state(args.region, resolved_profile)
    report["steps"]["tracing_post_state"] = tracing
    tracing_tail = tracing["output"].splitlines()[-1] if tracing["output"] else str(tracing["exit_code"])
    print(f"Tracing post-state: {redact_aws_text(tracing_tail)}")

    glue_post = apply_glue_discovery_post_state(
        session.client("glue"),
        PROJECT_ROOT / "artifacts" / "phase2" / "glue-discovery-pre-state.json",
    )
    report["steps"]["glue_discovery_post_state"] = glue_post
    print(f"Glue catalog discovery post-state: {glue_post}")

    report["completed_at"] = utc_now()
    report["elapsed_seconds"] = round(time.time() - started, 1)
    report["ok"] = bool(
        clean_info.get("clean", True)
        and tracing["exit_code"] == 0
        and s3tables_catalog_cleanup.get("ok", True)
        and glue_post.get("ok", True)
        and lf_cleanup.get("ok", True)
        and (report["steps"].get("agentcore_cleanup", {}) or {}).get("ok", True)
        and (report["steps"].get("web_cleanup", {}) or {}).get("ok", True)
    )
    if report["ok"]:
        mark_deployment_torn_down(PROJECT_ROOT, region=args.region)
    else:
        # Never leave stale local state claiming the stack is still active.
        write_deployment_status(PROJECT_ROOT, deployed=False, region=args.region)
    PHASE1_ARTIFACTS.mkdir(parents=True, exist_ok=True)
    write_json(PHASE1_ARTIFACTS / "teardown_report.json", report)
    from context_provision import PHASE2_ARTIFACTS

    PHASE2_ARTIFACTS.mkdir(parents=True, exist_ok=True)
    write_json(PHASE2_ARTIFACTS / "teardown_report.json", report)
    PHASE3_ARTIFACTS.mkdir(parents=True, exist_ok=True)
    write_json(PHASE3_ARTIFACTS / "teardown_report.json", report)
    PHASE4_ARTIFACTS.mkdir(parents=True, exist_ok=True)
    write_json(PHASE4_ARTIFACTS / "teardown_report.json", report)
    PHASE5_ARTIFACTS.mkdir(parents=True, exist_ok=True)
    write_json(PHASE5_ARTIFACTS / "teardown_report.json", report)
    print(
        "Teardown report: artifacts/phase1/teardown_report.json, artifacts/phase2/teardown_report.json, "
        "artifacts/phase3/teardown_report.json, artifacts/phase4/teardown_report.json and "
        f"artifacts/phase5/teardown_report.json (ok={report['ok']})"
    )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
