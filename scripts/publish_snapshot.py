#!/usr/bin/env python3
"""Publish the frozen snapshot to S3 raw/KB buckets, S3 Tables (Iceberg) and DynamoDB.

Default mode is a DRY RUN. Pass --apply only after explicit approval (mutating/paid
AWS calls: S3 writes, S3 Tables writes, DynamoDB writes).

Steps with --apply:
  1. Read stack outputs (artifacts/stack-outputs.json) from CloudFormation.
  2. Rebuild KB docs + global ACL with the real KB bucket name and validate (fail on error).
  3. Upload raw snapshot, curated backups and manifest to the raw bucket (idempotent by sha256).
  4. Create/overwrite Iceberg tables corp_intel.financial_facts, filings_index, segment_quarterly.
  5. Batch-load DynamoDB corporate_events and remove stale keys.
  6. Upload curated KB docs, sidecars and global-acl.json to the KB bucket.
  7. Verify row counts and object counts; write artifacts/phase1/publish_report.json.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from aws_state import STACK_NAME, fetch_and_save_stack_outputs, load_stack_outputs, require_outputs
from build_kb_docs import build_kb_docs
from common import (
    PROJECT_ROOT,
    load_acl_roles,
    load_config,
    make_boto3_session,
    resolve_aws_profile,
    sha256_file,
    utc_now,
    write_json,
)
from manifest import load_manifest
from plan_snapshot import PLAN_PATH
from validate_data import validate_all

RAW_DIR = PROJECT_ROOT / "data" / "raw"
CURATED_DIR = PROJECT_ROOT / "data" / "curated"
KB_DIR = PROJECT_ROOT / "data" / "kb"
SYNTHETIC_DIR = PROJECT_ROOT / "data" / "synthetic" / "restricted"
MANIFESTS_DIR = PROJECT_ROOT / "data" / "manifests"
PHASE1_ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase1"

TABLES = ("financial_facts", "filings_index", "segment_quarterly")


def _content_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".md":
        return "text/markdown; charset=utf-8"
    if suffix == ".json":
        return "application/json"
    if suffix == ".parquet":
        return "application/vnd.apache.parquet"
    if suffix in (".html", ".htm"):
        return "text/html; charset=utf-8"
    if suffix == ".txt":
        return "text/plain; charset=utf-8"
    return "application/octet-stream"


def _raw_key(snapshot_id: str, rel_path: str) -> str:
    rel = rel_path.replace("\\", "/")
    if rel.startswith("data/raw/"):
        rel = rel[len("data/raw/"):]
    elif rel.startswith("data/synthetic/restricted/"):
        rel = "synthetic/restricted/" + rel[len("data/synthetic/restricted/"):]
    elif rel.startswith("data/curated/"):
        rel = "curated/" + rel[len("data/curated/"):]
    return f"raw/{snapshot_id}/{rel}"


def _upload_if_changed(s3, bucket: str, key: str, path: Path, *, snapshot_id: str) -> str:
    """Upload a local file if missing/different; return 'uploaded' or 'skipped'."""
    digest = sha256_file(path)
    try:
        head = s3.head_object(Bucket=bucket, Key=key)
        if (head.get("Metadata") or {}).get("sha256") == digest:
            return "skipped"
    except Exception as exc:  # noqa: BLE001 - NoSuchKey/404 -> upload
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code not in ("404", "NoSuchKey", "NotFound"):
            raise
    data = path.read_bytes()
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=data,
        ContentType=_content_type(path),
        Metadata={"sha256": digest, "snapshot-id": snapshot_id},
    )
    head = s3.head_object(Bucket=bucket, Key=key)
    if (head.get("Metadata") or {}).get("sha256") != digest:
        raise RuntimeError(f"checksum verification failed after upload for key ending {key[-40:]}")
    return "uploaded"


def _plan_raw_uploads(snapshot_id: str, manifest: dict[str, Any]) -> list[tuple[str, Path]]:
    uploads: list[tuple[str, Path]] = []
    seen_keys: set[str] = set()

    def add(key: str, path: Path) -> None:
        if key not in seen_keys and path.exists():
            seen_keys.add(key)
            uploads.append((key, path))

    for a in manifest.get("artifacts", []):
        p = PROJECT_ROOT / a["local_path"]
        add(_raw_key(snapshot_id, a["local_path"]), p)
    add(f"raw/{snapshot_id}/manifest.json", PROJECT_ROOT / "data" / "snapshot" / snapshot_id / "manifest.json")
    add(f"raw/{snapshot_id}/manifest_public.json", MANIFESTS_DIR / f"snapshot_{snapshot_id}.json")
    for name in (
        "financial_facts.parquet",
        "filings_index.parquet",
        "segment_quarterly.parquet",
        "corporate_events.json",
        "segment_reconciliation.json",
        "concept_discovery_report.json",
        "concept_discovery_report.md",
    ):
        add(f"raw/{snapshot_id}/curated/{name}", CURATED_DIR / name)
    for p in sorted(SYNTHETIC_DIR.glob("*.md")):
        add(f"raw/{snapshot_id}/synthetic/restricted/{p.name}", p)
    return uploads


def _list_keys(s3, bucket: str, prefix: str) -> list[str]:
    keys: list[str] = []
    token = None
    while True:
        kw: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": 1000}
        if token:
            kw["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kw)
        keys.extend(o["Key"] for o in (resp.get("Contents") or []))
        if not resp.get("IsTruncated"):
            break
        token = resp.get("NextContinuationToken")
    return keys


def _prune_kb_bucket(s3, bucket: str, planned_keys: list[str]) -> dict[str, int]:
    """Delete stale public/ and restricted/ objects and verify remote keys equal the plan."""
    planned = set(planned_keys)
    remote = set(_list_keys(s3, bucket, "public/")) | set(_list_keys(s3, bucket, "restricted/"))
    stale = sorted(remote - planned)
    deleted = 0
    for i in range(0, len(stale), 1000):
        chunk = stale[i:i + 1000]
        resp = s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": True})
        if resp.get("Errors"):
            raise RuntimeError(f"failed to delete {len(resp['Errors'])} stale KB objects")
        # Quiet mode omits successful deletions from the response; count the chunk we sent.
        deleted += len(chunk)
    remote_after = set(_list_keys(s3, bucket, "public/")) | set(_list_keys(s3, bucket, "restricted/"))
    if remote_after != planned:
        missing = sorted(planned - remote_after)
        extra = sorted(remote_after - planned)
        raise RuntimeError(f"KB bucket key set mismatch after upload/prune: missing={missing[:3]} extra={extra[:3]}")
    return {"stale_deleted": deleted, "remote_objects": len(remote_after)}


def _plan_kb_uploads(kb_dir: Path) -> list[tuple[str, Path]]:
    uploads: list[tuple[str, Path]] = []
    for prefix in ("public", "restricted"):
        root = kb_dir / prefix
        if not root.exists():
            continue
        for p in sorted(root.rglob("*")):
            if p.is_file():
                key = str(p.relative_to(kb_dir)).replace("\\", "/")
                uploads.append((key, p))
    return uploads


def _load_iceberg_catalog(outputs: dict[str, str], region: str):
    from pyiceberg.catalog import load_catalog

    return load_catalog(
        "s3tables",
        **{
            "type": "rest",
            "warehouse": outputs["TableBucketArn"],
            "uri": f"https://s3tables.{region}.amazonaws.com/iceberg",
            "rest.sigv4-enabled": "true",
            "rest.signing-name": "s3tables",
            "rest.signing-region": region,
        },
    )


def load_iceberg_tables(outputs: dict[str, str], region: str, curated_dir: Path) -> dict[str, int]:
    catalog = _load_iceberg_catalog(outputs, region)
    namespaces = catalog.list_namespaces()
    if ("corp_intel",) not in namespaces:
        raise RuntimeError(f"namespace corp_intel not found in S3 Tables catalog (found {namespaces})")
    counts: dict[str, int] = {}
    for name in TABLES:
        arrow_table = pq.read_table(curated_dir / f"{name}.parquet")
        identifier = ("corp_intel", name)
        table = catalog.create_table_if_not_exists(identifier, schema=arrow_table.schema)
        table.overwrite(arrow_table)
        table.refresh()
        actual = table.scan().to_arrow().num_rows
        if actual != arrow_table.num_rows:
            raise RuntimeError(f"row count mismatch after load for {name}: expected {arrow_table.num_rows}, got {actual}")
        counts[name] = actual
    return counts


def load_dynamodb_events(session, table_name: str, events: list[dict[str, Any]]) -> dict[str, Any]:
    dynamodb = session.resource("dynamodb")
    table = dynamodb.Table(table_name)

    def to_item(event: dict[str, Any]) -> dict[str, Any]:
        # boto3 resource Table serializes native Python values automatically; omit None attributes.
        return {key: value for key, value in event.items() if value is not None}

    # existing keys
    existing: set[tuple[str, str]] = set()
    scan_kwargs: dict[str, Any] = {"ProjectionExpression": "event_category, event_sk"}
    while True:
        resp = table.scan(**scan_kwargs)
        for it in resp.get("Items", []):
            existing.add((str(it["event_category"]), str(it["event_sk"])))
        if "LastEvaluatedKey" not in resp:
            break
        scan_kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    new_keys = {(e["event_category"], e["event_sk"]) for e in events}
    stale = sorted(existing - new_keys)
    with table.batch_writer(overwrite_by_pkeys=["event_category", "event_sk"]) as batch:
        for e in events:
            batch.put_item(Item=to_item(e))
    if stale:
        with table.batch_writer(overwrite_by_pkeys=["event_category", "event_sk"]) as batch:
            for cat, sk in stale:
                batch.delete_item(Key={"event_category": cat, "event_sk": sk})

    # verify
    total = 0
    by_cat: dict[str, int] = {}
    scan_kwargs = {}
    while True:
        resp = table.scan(**scan_kwargs)
        for it in resp.get("Items", []):
            total += 1
            cat = str(it["event_category"])
            by_cat[cat] = by_cat.get(cat, 0) + 1
        if "LastEvaluatedKey" not in resp:
            break
        scan_kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    if total != len(events):
        raise RuntimeError(f"DynamoDB row count mismatch: expected {len(events)}, got {total}")
    return {"count": total, "by_category": dict(sorted(by_cat.items())), "stale_deleted": len(stale)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Publish frozen snapshot to S3, S3 Tables and DynamoDB")
    parser.add_argument("--apply", action="store_true", help="actually write to AWS (default: dry run)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--skip-raw", action="store_true")
    parser.add_argument("--skip-tables", action="store_true")
    parser.add_argument("--skip-dynamodb", action="store_true")
    parser.add_argument("--skip-kb", action="store_true")
    parser.add_argument("--plan", default=str(PLAN_PATH))
    args = parser.parse_args(argv)

    cfg = load_config("sources")
    snapshot_id = str(cfg["snapshot_id"])
    manifest = load_manifest(snapshot_id)
    if not manifest:
        raise SystemExit("missing snapshot manifest")
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    roles = load_acl_roles()
    events = json.loads((CURATED_DIR / "corporate_events.json").read_text(encoding="utf-8"))
    table_rows = {name: pq.read_table(CURATED_DIR / f"{name}.parquet").num_rows for name in TABLES}
    raw_uploads = _plan_raw_uploads(snapshot_id, manifest)
    kb_uploads = _plan_kb_uploads(KB_DIR)

    if not args.apply:
        print("DRY RUN: no AWS writes performed. Re-run with --apply after explicit approval.")
        print(f"  raw/curated uploads: {len(raw_uploads)} objects")
        print(f"  S3 Tables rows: {table_rows}")
        print(f"  DynamoDB corporate_events rows: {len(events)}")
        print(f"  KB uploads (docs+sidecars+ACL): {len(kb_uploads)} objects")
        return 0

    resolved_profile = resolve_aws_profile(args.profile)
    if resolved_profile:
        os.environ["AWS_PROFILE"] = resolved_profile
    os.environ["AWS_REGION"] = args.region
    os.environ["AWS_DEFAULT_REGION"] = args.region
    session = make_boto3_session(args.region, args.profile)
    outputs = fetch_and_save_stack_outputs(session, STACK_NAME)
    require_outputs(outputs)

    # Rebuild KB docs + ACL with the real KB bucket name, then validate.
    print("Rebuilding KB docs and global ACL with the deployed KB bucket name...")
    build_kb_docs(cfg, manifest, plan, roles, kb_bucket=outputs["KbBucketName"], out_dir=KB_DIR)
    validation = validate_all(
        cfg=cfg, manifest=manifest, plan=plan, curated_dir=CURATED_DIR, kb_dir=KB_DIR, roles=roles,
        require_real_acl_bucket=True,
    )
    if validation["status"] != "PASS":
        failed = [c["id"] for c in validation["failed_checks"]]
        raise SystemExit(f"pre-publish validation failed: {failed}")
    kb_uploads = _plan_kb_uploads(KB_DIR)

    report: dict[str, Any] = {
        "started_at": utc_now(),
        "snapshot_id": snapshot_id,
        "manifest_hash": manifest.get("manifest_hash"),
        "steps": {},
    }

    s3 = session.client("s3")

    if not args.skip_raw:
        counts = {"uploaded": 0, "skipped": 0}
        for key, path in raw_uploads:
            result = _upload_if_changed(s3, outputs["RawBucketName"], key, path, snapshot_id=snapshot_id)
            counts[result] += 1
        report["steps"]["raw_bucket"] = {"objects_planned": len(raw_uploads), **counts}
        print(f"Raw bucket: {counts['uploaded']} uploaded, {counts['skipped']} unchanged")

    if not args.skip_tables:
        counts = load_iceberg_tables(outputs, args.region, CURATED_DIR)
        report["steps"]["s3_tables"] = {"rows": counts}
        print(f"S3 Tables loaded: {counts}")

    if not args.skip_dynamodb:
        dd = load_dynamodb_events(session, outputs["DynamoDbTableName"], events)
        report["steps"]["dynamodb"] = dd
        print(f"DynamoDB loaded: {dd['count']} items (stale deleted: {dd['stale_deleted']})")

    if not args.skip_kb:
        counts = {"uploaded": 0, "skipped": 0}
        for key, path in kb_uploads:
            result = _upload_if_changed(s3, outputs["KbBucketName"], key, path, snapshot_id=snapshot_id)
            counts[result] += 1
        pruned = _prune_kb_bucket(s3, outputs["KbBucketName"], [k for k, _ in kb_uploads])
        report["steps"]["kb_bucket"] = {"objects_planned": len(kb_uploads), **counts, **pruned}
        print(
            f"KB bucket: {counts['uploaded']} uploaded, {counts['skipped']} unchanged, "
            f"{pruned['stale_deleted']} stale deleted, {pruned['remote_objects']} remote objects"
        )

    report["completed_at"] = utc_now()
    PHASE1_ARTIFACTS.mkdir(parents=True, exist_ok=True)
    write_json(PHASE1_ARTIFACTS / "publish_report.json", report)
    print("Publish complete. Report: artifacts/phase1/publish_report.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
