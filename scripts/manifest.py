"""Snapshot manifest helpers (SHA-256 provenance for every artifact)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from common import (
    PROJECT_ROOT,
    canonical_json,
    sha256_bytes,
    utc_now,
    write_json,
)

SNAPSHOT_DIR = PROJECT_ROOT / "data" / "snapshot"
COMMITTED_MANIFEST_DIR = PROJECT_ROOT / "data" / "manifests"
LICENSE_NOTES = {
    "SEC": "Public SEC EDGAR filing; cite source URL. Retrieved under SEC fair-access limits.",
    "PRESS": "Public Amazon Press Center page; cite canonical URL; low-volume snapshot for research PoC.",
    "NEWS": "Public About Amazon News post; cite canonical URL; low-volume snapshot for research PoC.",
    "SYNTHETIC": "Clearly labelled synthetic note authored for ACL testing; no real or confidential information.",
    "IR": "Public Amazon Investor Relations page; optional low-volume snapshot.",
}


def manifest_path(snapshot_id: str) -> Path:
    return SNAPSHOT_DIR / snapshot_id / "manifest.json"


def new_manifest(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "manifest_version": 1,
        "snapshot_id": str(cfg["snapshot_id"]),
        "as_of_date": str(cfg["as_of_date"]),
        "sec_cik": str(cfg["company"]["cik"]),
        "company_name": cfg["company"]["name"],
        "region": cfg.get("region"),
        "user_agent_contact": "<redacted: supplied via ACIA_SEC_CONTACT_EMAIL>",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "artifacts": [],
    }


def load_manifest(snapshot_id: str) -> dict[str, Any] | None:
    path = manifest_path(snapshot_id)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_or_new_manifest(cfg: dict[str, Any]) -> dict[str, Any]:
    existing = load_manifest(str(cfg["snapshot_id"]))
    return existing if existing else new_manifest(cfg)


def upsert_artifact(manifest: dict[str, Any], entry: dict[str, Any]) -> None:
    artifacts = manifest.setdefault("artifacts", [])
    for i, existing in enumerate(artifacts):
        if existing.get("artifact_id") == entry.get("artifact_id"):
            artifacts[i] = entry
            break
    else:
        artifacts.append(entry)
    manifest["updated_at"] = utc_now()


def artifact_by_id(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {a["artifact_id"]: a for a in manifest.get("artifacts", [])}


def prune_to_plan(manifest: dict[str, Any], plan: dict[str, Any]) -> int:
    """Keep only artifacts selected in the snapshot plan plus SEC metadata artifacts."""
    keep: set[str] = set()
    for key in ("sec_documents", "press_documents", "news_documents", "synthetic_documents"):
        for d in plan.get(key, []) or []:
            if d.get("artifact_id"):
                keep.add(d["artifact_id"])
    kept: list[dict[str, Any]] = []
    removed = 0
    for a in manifest.get("artifacts", []):
        aid = a.get("artifact_id") or ""
        if aid in keep or aid.startswith("sec:metadata:") or aid.startswith("sec:filing-index:"):
            kept.append(a)
        else:
            removed += 1
    manifest["artifacts"] = kept
    manifest["updated_at"] = utc_now()
    return removed


def compute_manifest_hash(manifest: dict[str, Any]) -> str:
    """Deterministic hash over snapshot identity and all artifact hashes/URLs."""
    body = {
        "snapshot_id": manifest.get("snapshot_id"),
        "as_of_date": manifest.get("as_of_date"),
        "sec_cik": manifest.get("sec_cik"),
        "artifacts": sorted(
            (
                {
                    "artifact_id": a.get("artifact_id"),
                    "source_system": a.get("source_system"),
                    "url": a.get("url"),
                    "sha256": a.get("sha256"),
                    "bytes": a.get("bytes"),
                }
                for a in manifest.get("artifacts", [])
            ),
            key=lambda x: (x["artifact_id"] or "", x["url"] or ""),
        ),
    }
    return sha256_bytes(canonical_json(body).encode("utf-8"))


def finalize_manifest(manifest: dict[str, Any], *, write_committed_copy: bool = True) -> dict[str, Any]:
    manifest["artifacts"] = sorted(
        manifest.get("artifacts", []), key=lambda a: (a.get("source_system", ""), a.get("artifact_id", ""))
    )
    manifest["artifact_count"] = len(manifest["artifacts"])
    manifest["counts_by_source"] = {}
    for a in manifest["artifacts"]:
        src = a.get("source_system", "UNKNOWN")
        manifest["counts_by_source"][src] = manifest["counts_by_source"].get(src, 0) + 1
    manifest["total_bytes"] = sum(int(a.get("bytes") or 0) for a in manifest["artifacts"])
    manifest["manifest_hash"] = compute_manifest_hash(manifest)
    manifest["updated_at"] = utc_now()
    path = write_json(manifest_path(str(manifest["snapshot_id"])), manifest)
    manifest["manifest_file"] = str(path.relative_to(PROJECT_ROOT)).replace("\\", "/")
    if write_committed_copy:
        # Sanitized tracked copy: same content, no real emails/IDs (already redacted).
        committed = COMMITTED_MANIFEST_DIR / f"snapshot_{manifest['snapshot_id']}.json"
        write_json(committed, manifest)
        manifest["committed_manifest_file"] = str(committed.relative_to(PROJECT_ROOT)).replace("\\", "/")
    return manifest


def make_entry(
    *,
    artifact_id: str,
    source_system: str,
    url: str | None,
    retrieved_at: str,
    http_status: int | None,
    content_type: str,
    data: bytes,
    local_path: str,
    scope_tags: list[str],
    notes: str = "",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "artifact_id": artifact_id,
        "source_system": source_system,
        "url": url,
        "retrieved_at": retrieved_at,
        "http_status": http_status,
        "content_type": content_type,
        "sha256": sha256_bytes(data),
        "bytes": len(data),
        "local_path": local_path,
        "scope_tags": scope_tags,
        "license_note": LICENSE_NOTES.get(source_system, ""),
        "notes": notes,
    }
    if extra:
        entry.update(extra)
    return entry
