#!/usr/bin/env python3
"""Deploy the optional hosted React UI stack (PocWebStack) for manual demos.

Default mode is a DRY RUN. Pass --apply only after explicit approval:
this builds the SPA, bundles the Lambda API, deploys `PocWebStack`
(private S3 + CloudFront OAC + private Lambda Function URL via OAC),
uploads the SPA and invalidates CloudFront. `make down` removes it.

The hosted stack is intentionally a clearly labelled public-corpus demo:
no restricted documents, no per-user ACL claim, and LLM calls are paid.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from common import (
    PROJECT_ROOT,
    load_config,
    make_boto3_session,
    mark_deployment_active,
    redact_aws_text,
    resolve_aws_profile,
    utc_now,
    write_json,
)

INFRA_DIR = PROJECT_ROOT / "infra"
WEB_DIR = PROJECT_ROOT / "apps" / "web"
DIST_DIR = WEB_DIR / "dist"
BUNDLE_DIR = INFRA_DIR / ".web-api-build"
HANDLER_SRC = INFRA_DIR / "lambda" / "web_api" / "handler.py"
PHASE5_ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase5"
WEB_OUTPUTS_PATH = PROJECT_ROOT / "artifacts" / "web-outputs.json"
WEB_STACK_NAME = "corp-intel-poc-web"
WEB_STACK_ID = "PocWebStack"
AGENTCORE_STATE_PATH = PROJECT_ROOT / "artifacts" / "agentcore-state.json"

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
    ".woff2": "font/woff2",
    ".map": "application/json",
}


def _npm() -> str:
    npm = shutil.which("npm")
    if not npm:
        raise RuntimeError("npm not found in PATH; install Node.js >= 20.12")
    return npm


def build_react_app(*, skip_build: bool = False, install: bool = True) -> Path:
    dist_index = DIST_DIR / "index.html"
    if skip_build:
        if not dist_index.exists():
            raise RuntimeError("apps/web/dist/index.html is missing; build the UI first or omit --skip-build")
        return DIST_DIR
    npm = _npm()
    if install and not (WEB_DIR / "node_modules").exists():
        print("Installing web dependencies (npm ci)...")
        proc = subprocess.run([npm, "ci"], cwd=str(WEB_DIR))
        if proc.returncode != 0:
            raise RuntimeError("npm ci failed in apps/web")
    print("Building React UI (npm run build)...")
    proc = subprocess.run([npm, "run", "build"], cwd=str(WEB_DIR))
    if proc.returncode != 0:
        raise RuntimeError("npm run build failed in apps/web")
    if not dist_index.exists():
        raise RuntimeError("web build did not produce apps/web/dist/index.html")
    return DIST_DIR


def build_hosted_config(root: Path = PROJECT_ROOT) -> tuple[dict[str, Any], dict[str, str]]:
    """Build the bundled hosted_config.json payload and arm->ARN map."""
    import harness_service as svc

    root = Path(root)
    state_path = root / "artifacts" / "agentcore-state.json"
    if not state_path.exists():
        raise RuntimeError("artifacts/agentcore-state.json is missing; deploy the AgentCore stack first (make up)")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    marker = svc.read_deployment_status(root)
    if marker.get("deployed") is False:
        raise RuntimeError("local deployment marker says the stack is torn down; run make up before web-deploy")
    harnesses = state.get("harnesses") or {}
    arms_cfg = load_config("arms")
    arms: list[dict[str, Any]] = []
    harness_arns: dict[str, str] = {}
    missing: list[str] = []
    for key, cfg in (arms_cfg.get("arms") or {}).items():
        logical = str(cfg.get("harness") or "")
        detail = harnesses.get(logical) if isinstance(harnesses, dict) else None
        arn = (detail or {}).get("arn") if isinstance(detail, dict) else None
        if not arn:
            missing.append(f"{key}->{logical}")
        else:
            harness_arns[key] = str(arn)
        arms.append({"key": key, "label": cfg.get("label") or key, "harness": logical})
    if missing:
        raise RuntimeError("missing deployed harness ARNs for: " + ", ".join(missing) + "; deploy AgentCore first")
    models_info = svc.model_options()
    meta = svc._snapshot_meta(root)
    index = svc.build_doc_index(root)
    docs = {
        doc_id: {"url": item.get("url"), "title": item.get("title")}
        for doc_id, item in index["docs"].items()
        if isinstance(item, dict)
    }
    if not docs:
        raise RuntimeError("no snapshot document index found; run the local snapshot build so data/kb/kb_docs_manifest.json exists")
    config = {
        "snapshot_id": meta["snapshot_id"],
        "as_of_date": meta["as_of_date"],
        "default_model": models_info["default"],
        "default_arm": str(arms_cfg.get("default_arm") or "context"),
        "models": [{"id": m["id"], "routing": m.get("routing"), "default": bool(m.get("default"))} for m in models_info["options"]],
        "arms": arms,
        "demo_questions": svc.demo_questions(root),
        "tables": sorted(index["tables"]),
        "docs": docs,
    }
    return config, harness_arns


def copy_lambda_deps(bundle_dir: Path) -> list[str]:
    """Copy pure-Python Lambda runtime dependencies from the current interpreter."""
    copied: list[str] = []
    required = ("boto3", "botocore", "jmespath", "s3transfer", "dateutil", "urllib3")
    optional = ("six",)  # older python-dateutil releases import six; newer ones do not
    for mod_name in required + optional:
        spec = importlib.util.find_spec(mod_name)
        if spec is None:
            if mod_name in optional:
                continue
            raise RuntimeError(f"required Python package {mod_name!r} not found in the local environment")
        if spec.submodule_search_locations:
            src = Path(list(spec.submodule_search_locations)[0])
            dst = bundle_dir / mod_name
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests", "test"))
        elif spec.origin and Path(spec.origin).is_file():
            shutil.copy2(spec.origin, bundle_dir / Path(spec.origin).name)
        else:
            raise RuntimeError(f"cannot locate package files for {mod_name}")
        copied.append(mod_name)
    return copied


def prepare_bundle(bundle_dir: Path = BUNDLE_DIR, *, root: Path = PROJECT_ROOT, skip_deps: bool = False) -> dict[str, Any]:
    if bundle_dir.exists():
        shutil.rmtree(bundle_dir)
    bundle_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(HANDLER_SRC, bundle_dir / "handler.py")
    config, harness_arns = build_hosted_config(root)
    write_json(bundle_dir / "hosted_config.json", config)
    deps = [] if skip_deps else copy_lambda_deps(bundle_dir)
    return {"bundle_dir": str(bundle_dir), "deps": deps, "docs": len(config["docs"]), "arms": sorted(harness_arns), "harness_arns": harness_arns}


def _cdk_env(region: str, profile: str | None, *, bundle_dir: Path, harness_arns: dict[str, str]) -> dict[str, str]:
    env = os.environ.copy()
    if profile:
        env["AWS_PROFILE"] = profile
    env["AWS_REGION"] = region
    env["AWS_DEFAULT_REGION"] = region
    env["CDK_DEFAULT_REGION"] = region
    env.pop("CDK_DEFAULT_ACCOUNT", None)
    env["ACIA_PHASE"] = "5"
    env["ENABLE_HOSTED_UI"] = "true"
    env["ACIA_WEB_API_DIR"] = str(bundle_dir)
    env["ACIA_HARNESS_ARNS_JSON"] = json.dumps(harness_arns)
    return env


def run_cdk_deploy(region: str, profile: str | None, *, bundle_dir: Path, harness_arns: dict[str, str]) -> None:
    cdk_bin = INFRA_DIR / "node_modules" / "aws-cdk" / "bin" / "cdk"
    node = shutil.which("node")
    if not node:
        raise RuntimeError("node executable not found in PATH")
    if not cdk_bin.exists():
        raise RuntimeError(f"CDK CLI not found at {cdk_bin}; run `npm ci` in acia/infra")
    cmd = [node, str(cdk_bin), "deploy", WEB_STACK_ID, "--require-approval", "never", "--output", "cdk.out"]
    print(f"Running CDK deploy for {WEB_STACK_NAME} (PocWebStack)...")
    proc = subprocess.run(
        cmd,
        cwd=str(INFRA_DIR),
        env=_cdk_env(region, profile, bundle_dir=bundle_dir, harness_arns=harness_arns),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        tail = "\n".join((((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines())[-30:])
        print(redact_aws_text(tail), file=sys.stderr)
        raise RuntimeError(f"cdk deploy {WEB_STACK_ID} failed with exit code {proc.returncode}")
    print("CDK deploy completed.")


def fetch_web_outputs(session) -> dict[str, str]:
    cfn = session.client("cloudformation")
    stacks = cfn.describe_stacks(StackName=WEB_STACK_NAME).get("Stacks", [])
    if not stacks:
        raise RuntimeError(f"stack {WEB_STACK_NAME} not found")
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stacks[0].get("Outputs", []) if "OutputKey" in o}
    write_json(WEB_OUTPUTS_PATH, {"stack_name": WEB_STACK_NAME, "stack_status": stacks[0].get("StackStatus"), "fetched_at": utc_now(), "outputs": outputs})
    return outputs


def upload_dist(s3, bucket: str, dist_dir: Path = DIST_DIR) -> dict[str, Any]:
    uploaded = 0
    total_bytes = 0
    for path in sorted(dist_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(dist_dir).as_posix()
        if rel.endswith(".map"):
            continue
        ctype = CONTENT_TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        cache = "no-cache" if rel == "index.html" or rel.endswith(".html") else "public, max-age=31536000, immutable"
        if rel.startswith("assets/"):
            cache = "public, max-age=31536000, immutable"
        body = path.read_bytes()
        s3.put_object(Bucket=bucket, Key=rel, Body=body, ContentType=ctype, CacheControl=cache)
        uploaded += 1
        total_bytes += len(body)
    return {"objects_uploaded": uploaded, "bytes_uploaded": total_bytes}


def invalidate_distribution(cf, distribution_id: str) -> str | None:
    try:
        resp = cf.create_invalidation(
            DistributionId=distribution_id,
            InvalidationBatch={
                "Paths": {"Quantity": 1, "Items": ["/*"]},
                "CallerReference": f"acia-web-{int(time.time())}",
            },
        )
        return resp.get("Invalidation", {}).get("Id")
    except Exception:  # noqa: BLE001 - SPA still works; report in dry/local checks
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deploy the optional hosted React UI stack (PocWebStack)")
    parser.add_argument("--apply", action="store_true", help="actually build/deploy/upload AWS resources (default: dry run)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--skip-build", action="store_true", help="reuse existing apps/web/dist")
    parser.add_argument("--skip-deploy", action="store_true", help="skip CDK deploy; upload SPA to existing stack")
    parser.add_argument("--skip-deps", action="store_true", help="do not bundle boto3 (bundle/test only)")
    args = parser.parse_args(argv)

    if not args.apply:
        print("DRY RUN: optional hosted React UI deploy (no AWS calls):")
        print("  1. npm build below apps/web (reuse apps/web/dist with --skip-build)")
        print("  2. prepare Lambda bundle under infra/.web-api-build (handler.py, hosted_config.json, boto3/botocore) from artifacts/agentcore-state.json")
        print("  3. cdk deploy PocWebStack (private S3 + CloudFront OAC + private Lambda Function URL via OAC)")
        print("  4. upload apps/web/dist to the web bucket, create a CloudFront /* invalidation, export artifacts/web-outputs.json")
        print("  5. hosted mode is a clearly labelled public-corpus demo (no restricted docs, no per-user ACL claim)")
        print("Re-run with --apply after explicit approval. Tear down with `make down`.")
        return 0

    started = time.time()
    resolved_profile = resolve_aws_profile(args.profile)
    if resolved_profile:
        os.environ["AWS_PROFILE"] = resolved_profile
    os.environ["AWS_REGION"] = args.region
    os.environ["AWS_DEFAULT_REGION"] = args.region
    report: dict[str, Any] = {"started_at": utc_now(), "region": args.region, "steps": {}}

    dist_dir = build_react_app(skip_build=args.skip_build)
    report["steps"]["web_build"] = {"dist_dir": str(dist_dir)}

    session = make_boto3_session(args.region, args.profile)
    if args.skip_deploy:
        outputs = fetch_web_outputs(session)
        bundle_info = {"bundle_dir": str(BUNDLE_DIR), "arms": [], "harness_arns": {}}
    else:
        bundle_info = prepare_bundle(BUNDLE_DIR, skip_deps=args.skip_deps)
        report["steps"]["bundle"] = {k: v for k, v in bundle_info.items() if k != "harness_arns"}
        run_cdk_deploy(args.region, resolved_profile, bundle_dir=BUNDLE_DIR, harness_arns=bundle_info["harness_arns"])
        outputs = fetch_web_outputs(session)
    report["steps"]["stack_outputs"] = "exported"
    bucket = outputs.get("WebBucketName")
    distribution_id = outputs.get("DistributionId")
    if not bucket or not distribution_id:
        raise RuntimeError("PocWebStack outputs missing WebBucketName or DistributionId")
    s3 = session.client("s3")
    upload = upload_dist(s3, bucket, dist_dir)
    report["steps"]["upload"] = upload
    cf = session.client("cloudfront")
    invalidation_id = invalidate_distribution(cf, distribution_id)
    report["steps"]["invalidation"] = {"id": invalidation_id}
    mark_deployment_active(PROJECT_ROOT, hosted_ui=True, hosted_ui_stack=WEB_STACK_NAME, region=args.region)
    report["web_url"] = outputs.get("WebUrl")
    report["completed_at"] = utc_now()
    report["elapsed_seconds"] = round(time.time() - started, 1)
    report["ok"] = True
    PHASE5_ARTIFACTS.mkdir(parents=True, exist_ok=True)
    write_json(PHASE5_ARTIFACTS / "web-deploy-report.json", report)
    print(f"Hosted UI deployed: {outputs.get('WebUrl')} (uploaded {upload['objects_uploaded']} objects; invalidation {invalidation_id}).")
    print("Hosted mode is a public-corpus demo only (no restricted docs, no per-user ACL claim).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
