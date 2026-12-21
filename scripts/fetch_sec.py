#!/usr/bin/env python3
"""Fetch the frozen SEC snapshot (metadata + selected filing documents).

Usage:
    python scripts/fetch_sec.py --metadata-only   # submissions, companyfacts, 8-K indexes
    python scripts/fetch_sec.py                   # fetch planned SEC documents + manifest

Uses the SEC contact email from ACIA_SEC_CONTACT_EMAIL or gitignored config/local/
(never logged or committed). Rate limited below the SEC 10 req/s fair-access cap.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from common import (
    PROJECT_ROOT,
    PoliteHttpClient,
    load_config,
    sec_user_agent,
    sha256_file,
    utc_now,
    write_json,
)
from manifest import (
    finalize_manifest,
    load_or_new_manifest,
    make_entry,
    prune_to_plan,
    upsert_artifact,
)
from plan_snapshot import (
    PLAN_PATH,
    RAW_SEC_DIR,
    build_plan,
    load_submissions,
    select_earnings_8k,
)

SEC_DIR = RAW_SEC_DIR
DOCS_DIR = SEC_DIR / "docs"
INDEX_DIR = SEC_DIR / "index"


def _client(cfg: dict[str, Any]) -> PoliteHttpClient:
    sec_cfg = cfg["sec"]
    return PoliteHttpClient(
        user_agent=sec_user_agent(),
        max_per_second=float(sec_cfg.get("max_requests_per_second", 8)),
        retry_attempts=int(sec_cfg.get("retry_attempts", 3)),
        backoff_seconds=float(sec_cfg.get("backoff_seconds", 1.5)),
        accept="application/json, text/html;q=0.9, */*;q=0.8",
    )


def _fetch_cached(
    client: PoliteHttpClient,
    url: str,
    path: Path,
    *,
    force: bool = False,
    allow_status: tuple[int, ...] = (200,),
) -> tuple[bytes, int, str, str, bool]:
    """Return (bytes, status, content_type, retrieved_at, from_cache)."""
    if path.exists() and not force:
        data = path.read_bytes()
        return data, 200, _guess_content_type(path), utc_now(), True
    res = client.get(url, allow_status=allow_status)
    if res.status_code != 200:
        raise RuntimeError(f"SEC request failed ({res.status_code}) for {url}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(res.content)
    return res.content, res.status_code, res.content_type, res.retrieved_at, False


def _guess_content_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".json":
        return "application/json"
    if suffix in (".htm", ".html"):
        return "text/html"
    return "application/octet-stream"


def _rel(path: Path) -> str:
    return str(path.relative_to(PROJECT_ROOT)).replace("\\", "/")


def fetch_metadata(cfg: dict[str, Any], client: PoliteHttpClient, manifest: dict[str, Any], *, force: bool = False) -> list[dict[str, Any]]:
    sec_cfg = cfg["sec"]
    snapshot_id = str(cfg["snapshot_id"])
    as_of = str(cfg["as_of_date"])
    entries: list[dict[str, Any]] = []

    # 1) submissions.json
    p = SEC_DIR / "submissions.json"
    data, status, ctype, retrieved_at, _ = _fetch_cached(client, sec_cfg["submissions_url"], p, force=force)
    entry = make_entry(
        artifact_id="sec:metadata:submissions",
        source_system="SEC",
        url=sec_cfg["submissions_url"],
        retrieved_at=retrieved_at,
        http_status=status,
        content_type=ctype,
        data=data,
        local_path=_rel(p),
        scope_tags=["metadata:submissions", f"snapshot:{snapshot_id}"],
        notes="SEC submissions JSON (filings index source).",
    )
    upsert_artifact(manifest, entry)
    entries.append(entry)

    # 2) companyfacts.json
    p = SEC_DIR / "companyfacts.json"
    data, status, ctype, retrieved_at, _ = _fetch_cached(client, sec_cfg["companyfacts_url"], p, force=force)
    entry = make_entry(
        artifact_id="sec:metadata:companyfacts",
        source_system="SEC",
        url=sec_cfg["companyfacts_url"],
        retrieved_at=retrieved_at,
        http_status=status,
        content_type=ctype,
        data=data,
        local_path=_rel(p),
        scope_tags=["metadata:companyfacts", f"snapshot:{snapshot_id}"],
        notes="SEC XBRL company facts JSON (financial_facts source).",
    )
    upsert_artifact(manifest, entry)
    entries.append(entry)

    # 3) filing index.json for latest 8-K earnings candidates (needed to resolve Ex. 99.1)
    submissions = json.loads((SEC_DIR / "submissions.json").read_text(encoding="utf-8"))
    from plan_snapshot import recent_rows

    rows = recent_rows(submissions)
    earnings = select_earnings_8k(
        rows, as_of, int(sec_cfg["forms"]["earnings_8k_ex99_1"]["latest_count"])
    )
    archive_base = sec_cfg["archives_base"].rstrip("/")
    for r in sorted(earnings, key=lambda x: x["filingDate"]):
        acc = r["accessionNumber"]
        url = f"{archive_base}/{acc.replace('-', '')}/index.json"
        p = INDEX_DIR / f"{acc}.json"
        data, status, ctype, retrieved_at, _ = _fetch_cached(client, url, p, force=force)
        entry = make_entry(
            artifact_id=f"sec:filing-index:{acc}",
            source_system="SEC",
            url=url,
            retrieved_at=retrieved_at,
            http_status=status,
            content_type=ctype,
            data=data,
            local_path=_rel(p),
            scope_tags=["metadata:filing-index", f"accession:{acc}"],
            notes="Filing folder index.json used to locate Ex. 99.1.",
        )
        upsert_artifact(manifest, entry)
        entries.append(entry)
    return entries


def fetch_documents(
    cfg: dict[str, Any],
    client: PoliteHttpClient,
    manifest: dict[str, Any],
    plan: dict[str, Any],
    *,
    force: bool = False,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for doc in plan["sec_documents"]:
        acc = doc["accession_number"]
        filename = doc["filename"]
        url = doc["url"]
        local = DOCS_DIR / acc / filename
        data, status, ctype, retrieved_at, from_cache = _fetch_cached(client, url, local, force=force)
        if len(data) < 100:
            raise RuntimeError(f"downloaded SEC document looks empty: {url}")
        entry = make_entry(
            artifact_id=doc["artifact_id"],
            source_system="SEC",
            url=url,
            retrieved_at=retrieved_at,
            http_status=status,
            content_type=ctype,
            data=data,
            local_path=_rel(local),
            scope_tags=list(doc.get("scope_tags") or []),
            notes=doc.get("notes", "") + (" (cached)" if from_cache else ""),
            extra={
                "form": doc["form"],
                "accession_number": acc,
                "filing_date": doc["filing_date"],
                "report_date": doc.get("report_date"),
                "filename": filename,
                "kb_doc_id": doc.get("kb_doc_id"),
                "title": doc.get("title"),
                "exhibit": doc.get("exhibit"),
                "snapshot_id": str(cfg["snapshot_id"]),
            },
        )
        upsert_artifact(manifest, entry)
        entries.append(entry)
    return entries


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch SEC snapshot metadata and planned documents")
    parser.add_argument("--metadata-only", action="store_true", help="only fetch submissions/companyfacts/8-K indexes")
    parser.add_argument("--plan", default=str(PLAN_PATH))
    parser.add_argument("--force", action="store_true", help="re-download even if cached")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    cfg = load_config("sources")
    client = _client(cfg)
    manifest = load_or_new_manifest(cfg)

    meta_entries = fetch_metadata(cfg, client, manifest, force=args.force)
    if not args.quiet:
        print(f"SEC metadata artifacts: {len(meta_entries)}")

    if args.metadata_only:
        manifest = finalize_manifest(manifest, write_committed_copy=False)
        print(f"Metadata ready. Manifest updated ({manifest['artifact_count']} artifacts).")
        print("Next: python scripts/plan_snapshot.py")
        return 0

    plan_path = Path(args.plan)
    if not plan_path.exists():
        raise SystemExit(
            f"missing snapshot plan {plan_path}; run `python scripts/plan_snapshot.py` and review it first"
        )
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    if plan.get("snapshot_id") != str(cfg["snapshot_id"]) or plan.get("as_of_date") != str(cfg["as_of_date"]):
        raise SystemExit("snapshot plan does not match config/sources.yaml snapshot_id/as_of_date")

    # Ensure submissions are fresh in memory for consistency check.
    submissions = load_submissions(SEC_DIR / "submissions.json")
    expected_plan = build_plan(cfg, submissions, index_dir=INDEX_DIR)
    if expected_plan["plan_content_sha256"] != plan.get("plan_content_sha256"):
        print(
            "WARNING: snapshot plan differs from current deterministic selection; "
            "re-run plan_snapshot.py and review before continuing.",
        )
        raise SystemExit(2)

    docs = fetch_documents(cfg, client, manifest, plan, force=args.force)
    prune_to_plan(manifest, plan)
    manifest = finalize_manifest(manifest, write_committed_copy=False)
    print(f"SEC documents fetched: {len(docs)}")
    print(f"Manifest artifacts: {manifest['artifact_count']} (hash {manifest['manifest_hash'][:16]}...)")
    print(f"Wrote {manifest['manifest_file']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
