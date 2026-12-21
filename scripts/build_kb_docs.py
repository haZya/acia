#!/usr/bin/env python3
"""Generate curated Knowledge Base documents, metadata sidecars and the global ACL file.

Inputs are the frozen raw snapshot + manifest + curated seeds. Outputs go to the
gitignored data/kb/ directory (never committed; generated ACL files are untracked).
Real role->email values are read from gitignored config/local/acl-users.yaml and are
never printed.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import warnings
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from markdownify import markdownify as markdownify_html

from common import (
    PROJECT_ROOT,
    assert_no_real_emails,
    kb_doc_id_for_press,
    load_acl_roles,
    load_config,
    sha256_file,
    utc_now,
    write_json,
    write_text,
)
from manifest import load_manifest
from plan_snapshot import PLAN_PATH

KB_DIR = PROJECT_ROOT / "data" / "kb"
SYNTHETIC_SRC_DIR = PROJECT_ROOT / "data" / "synthetic" / "restricted"
STACK_OUTPUTS = PROJECT_ROOT / "artifacts" / "stack-outputs.json"

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)


# ---------------------------------------------------------------------------
# Markdown conversion
# ---------------------------------------------------------------------------
def sec_html_to_markdown(html: str) -> str:
    """Convert an EDGAR HTML document to cleaned Markdown (scripts/hidden XBRL removed)."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "iframe", "svg", "form", "button", "nav"]):
        tag.decompose()
    for tag in list(soup.find_all(True)):
        if getattr(tag, "attrs", None) is None:
            continue
        name = (tag.name or "").lower()
        if name.startswith("ix:header") or name == "xbrli:xbrl":
            tag.decompose()
            continue
        style = (tag.get("style") or "").replace(" ", "").lower()
        if "display:none" in style:
            tag.decompose()
    root = soup.body or soup
    text = markdownify_html(str(root), heading_style="ATX", bullets="-", strip=["img"])
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _sec_header(title: str, *, form: str, filing_date: str, report_date: str | None, accession: str,
                url: str, snapshot_id: str, as_of_date: str, extra: str = "") -> str:
    lines = [
        f"# {title}",
        "",
        f"- Form: {form}{extra}",
        f"- Filing date: {filing_date}",
    ]
    if report_date:
        lines.append(f"- Period end: {report_date}")
    lines += [
        f"- Accession number: {accession}",
        f"- Source URL: {url}",
        f"- Snapshot: {snapshot_id} (as of {as_of_date})",
        "",
        "---",
        "",
    ]
    return "\n".join(lines)


def _news_header(title: str, *, published_date: str, url: str, doc_type: str, snapshot_id: str, as_of_date: str) -> str:
    return "\n".join(
        [
            f"# {title}",
            "",
            f"- Published: {published_date}",
            f"- Document type: {doc_type}",
            f"- Source URL: {url}",
            f"- Snapshot: {snapshot_id} (as of {as_of_date})",
            "",
            "---",
            "",
        ]
    )


# ---------------------------------------------------------------------------
# Sidecars / ACL
# ---------------------------------------------------------------------------
def build_sidecar(metadata: dict[str, Any], acl_override: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """Convert flat metadata to the Managed KB metadata sidecar format.

    Supported metadata value types: str -> STRING, int/float -> NUMBER, bool -> BOOLEAN.
    """
    attrs: dict[str, Any] = {}
    for key, value in metadata.items():
        if value is None:
            continue
        if isinstance(value, bool):
            attrs[key] = {"value": {"type": "BOOLEAN", "booleanValue": value}}
        elif isinstance(value, (int, float)):
            attrs[key] = {"value": {"type": "NUMBER", "numberValue": value}}
        else:
            attrs[key] = {"value": {"type": "STRING", "stringValue": str(value)}}
    sidecar: dict[str, Any] = {"metadataAttributes": attrs}
    if acl_override:
        sidecar["accessControlList"] = acl_override
    return sidecar


def generate_global_acl(
    kb_bucket: str,
    synthetic_docs: list[dict[str, Any]],
    roles: dict[str, str],
    restricted_prefix: str = "restricted/",
) -> list[dict[str, Any]]:
    """Generate the global ACL JSON array for the restricted S3 data source.

    Deny overrides allow. For documents with acl_source == 'per-document', the global
    entry deliberately DENYs the configured conflict roles; the per-document sidecar
    accessControlList overrides the global file (precedence test).
    """
    entries: list[dict[str, Any]] = []
    all_roles = ("analyst", "lead")
    for doc in synthetic_docs:
        allowed = set(doc.get("allowed_roles", []))
        conflict = set(doc.get("global_acl_conflict_roles", [])) if doc.get("acl_source") == "per-document" else set()
        acl_entries = []
        for role in all_roles:
            if role not in roles:
                continue
            access = "ALLOW" if (role in allowed and role not in conflict) else "DENY"
            acl_entries.append({"Name": roles[role], "Type": "USER", "Access": access})
        key_prefix = f"s3://{kb_bucket}/{restricted_prefix}{doc['file']}"
        entries.append({"keyPrefix": key_prefix, "aclEntries": acl_entries})
    return entries


def per_doc_acl_override(doc: dict[str, Any], roles: dict[str, str]) -> list[dict[str, str]] | None:
    if doc.get("acl_source") != "per-document":
        return None
    out: list[dict[str, str]] = []
    for role in ("analyst", "lead"):
        if role in set(doc.get("allowed_roles", [])) and role in roles:
            out.append({"Name": roles[role], "Type": "USER", "Access": "ALLOW"})
    return out


def _require_metadata(meta: dict[str, Any], doc_id: str) -> None:
    required = ("doc_type", "company", "published_date", "source_url", "sensitivity")
    missing = [k for k in required if meta.get(k) in (None, "")]
    if missing:
        raise ValueError(f"{doc_id}: missing required metadata attributes {missing}")
    if meta["sensitivity"] not in ("public", "synthetic-restricted"):
        raise ValueError(f"{doc_id}: invalid sensitivity {meta['sensitivity']!r}")


def _quarter_from_date(value: str) -> str:
    return {3: "Q1", 6: "Q2", 9: "Q3", 12: "Q4"}.get(int(value[5:7]), "Q4")


def _date_number(value: str) -> int:
    return int(value.replace("-", "")[:8])


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------
def build_kb_docs(
    cfg: dict[str, Any],
    manifest: dict[str, Any],
    plan: dict[str, Any],
    roles: dict[str, str],
    *,
    kb_bucket: str,
    out_dir: Path = KB_DIR,
    synthetic_src_dir: Path = SYNTHETIC_SRC_DIR,
) -> dict[str, Any]:
    snapshot_id = str(cfg["snapshot_id"])
    as_of = str(cfg["as_of_date"])
    company = cfg["company"]["name"]
    by_artifact = {a["artifact_id"]: a for a in manifest.get("artifacts", [])}

    if out_dir.exists():
        for sub in ("public", "restricted"):
            target = out_dir / sub
            if target.exists():
                shutil.rmtree(target)
    out_dir.mkdir(parents=True, exist_ok=True)

    docs_manifest: list[dict[str, Any]] = []
    errors: list[str] = []

    def emit(doc_id: str, markdown: str, metadata: dict[str, Any], *, source_system: str, source_url: str,
             acl_override: list[dict[str, str]] | None = None, extra: dict[str, Any] | None = None) -> None:
        _require_metadata(metadata, doc_id)
        if len(markdown.strip()) < 300:
            errors.append(f"{doc_id}: document shorter than 300 chars ({len(markdown.strip())})")
            return
        path = out_dir / doc_id
        write_text(path, markdown.rstrip() + "\n")
        sidecar = build_sidecar(metadata, acl_override)
        sidecar_path = path.with_name(path.name + ".metadata.json")
        write_json(sidecar_path, sidecar)
        rec = {
            "doc_id": doc_id,
            "local_path": str(path),
            "sidecar_path": str(sidecar_path),
            "sha256": sha256_file(path),
            "sidecar_sha256": sha256_file(sidecar_path),
            "metadata": metadata,
            "source_system": source_system,
            "source_url": source_url,
            "doc_type": metadata["doc_type"],
            "sensitivity": metadata["sensitivity"],
            "published_date": metadata["published_date"],
            "has_per_doc_acl": bool(acl_override),
            "bytes": path.stat().st_size,
        }
        if extra:
            rec.update(extra)
        docs_manifest.append(rec)

    # --- SEC documents ---
    for doc in plan.get("sec_documents", []):
        art = by_artifact.get(doc["artifact_id"])
        if not art:
            errors.append(f"{doc['kb_doc_id']}: missing manifest artifact {doc['artifact_id']}")
            continue
        raw_path = PROJECT_ROOT / art["local_path"]
        if not raw_path.exists():
            errors.append(f"{doc['kb_doc_id']}: missing raw file {raw_path}")
            continue
        html = raw_path.read_text(encoding="utf-8", errors="replace")
        body = sec_html_to_markdown(html)
        form = doc["form"]
        exhibit = doc.get("exhibit")
        title = doc.get("title") or f"Amazon.com, Inc. Form {form}"
        extra = f" ({exhibit})" if exhibit else ""
        header = _sec_header(
            title, form=form, filing_date=doc["filing_date"], report_date=doc.get("report_date"),
            accession=doc["accession_number"], url=doc["url"], snapshot_id=snapshot_id, as_of_date=as_of, extra=extra,
        )
        if form == "10-K":
            doc_type = "10-K"
            fy = int(doc["report_date"][:4])
            fp = "FY"
        elif form == "10-Q":
            doc_type = "10-Q"
            fy = int(doc["report_date"][:4])
            fp = _quarter_from_date(doc["report_date"])
        elif form == "8-K" and exhibit == "EX-99.1":
            doc_type = "8-K-earnings"
            fy = int(doc["report_date"][:4])
            fp = _quarter_from_date(doc["report_date"])
        elif form == "DEF 14A":
            doc_type = "DEF 14A"
            fy = None
            fp = None
        else:
            doc_type = "8-K"
            fy = None
            fp = None
        metadata: dict[str, Any] = {
            "doc_type": doc_type,
            "company": company,
            "published_date": _date_number(doc["filing_date"]),
            "source_url": doc["url"],
            "accession_number": doc["accession_number"],
            "sensitivity": "public",
        }
        if fy is not None:
            metadata["fiscal_year"] = fy
            metadata["fiscal_period"] = fp
        emit(
            doc["kb_doc_id"], header + body, metadata,
            source_system="SEC", source_url=doc["url"],
            extra={"artifact_id": doc["artifact_id"], "accession_number": doc["accession_number"],
                   "form": form, "filing_date": doc["filing_date"], "report_date": doc.get("report_date")},
        )

    # --- Press and news documents ---
    for art in sorted(
        (a for a in manifest.get("artifacts", []) if a.get("source_system") in ("PRESS", "NEWS")),
        key=lambda a: (a.get("published_date") or "", a.get("slug") or ""),
    ):
        src = art["source_system"]
        kind = "press" if src == "PRESS" else "news"
        published = art.get("published_date") or "unknown"
        slug = art.get("slug") or art["artifact_id"].split(":", 1)[-1]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", published):
            errors.append(f"{art['artifact_id']}: missing/invalid published_date {published!r}")
            continue
        md_path = PROJECT_ROOT / art["markdown_path"]
        if not md_path.exists():
            errors.append(f"{art['artifact_id']}: missing markdown {md_path}")
            continue
        body = md_path.read_text(encoding="utf-8").strip()
        doc_type = "press-release" if src == "PRESS" else "news-article"
        title = art.get("title") or slug
        doc_id = kb_doc_id_for_press(source_system=src, published_date=published, slug=slug)
        header = _news_header(title, published_date=published, url=art["url"], doc_type=doc_type,
                              snapshot_id=snapshot_id, as_of_date=as_of)
        metadata = {
            "doc_type": doc_type,
            "company": company,
            "published_date": _date_number(published),
            "source_url": art["url"],
            "sensitivity": "public",
        }
        emit(doc_id, header + body, metadata, source_system=src, source_url=art["url"],
             extra={"artifact_id": art["artifact_id"], "published_date_iso": published})

    # --- Synthetic restricted documents ---
    for item in cfg.get("synthetic_restricted_docs", []) or []:
        src_path = synthetic_src_dir / item["file"]
        if not src_path.exists():
            errors.append(f"restricted/{item['file']}: missing synthetic source {src_path}")
            continue
        body = src_path.read_text(encoding="utf-8").strip()
        published = str(item.get("published_date") or as_of)
        doc_id = f"restricted/{item['file']}"
        source_url = f"https://example.org/corp-intel/synthetic/{item['id']}"
        title = item.get("title") or item["id"]
        header = "\n".join(
            [
                f"# {title}",
                "",
                f"- Published: {published}",
                "- Classification: synthetic-restricted",
                f"- Source URL: {source_url}",
                f"- Snapshot: {snapshot_id} (as of {as_of})",
                "",
                "---",
                "",
            ]
        )
        metadata = {
            "doc_type": "synthetic-internal-note",
            "company": company,
            "published_date": _date_number(published),
            "source_url": source_url,
            "sensitivity": "synthetic-restricted",
        }
        emit(
            doc_id, header + body, metadata, source_system="SYNTHETIC", source_url=source_url,
            acl_override=per_doc_acl_override(item, roles),
            extra={"artifact_id": item["id"], "synthetic_id": item["id"], "published_date_iso": published,
                   "allowed_roles": item.get("allowed_roles", []), "acl_source": item.get("acl_source", "global")},
        )

    if errors:
        raise ValueError("KB document build errors:\n  " + "\n  ".join(errors))

    # --- Global ACL file (restricted data source only) ---
    restricted_prefix = cfg["kb"].get("restricted_prefix", "restricted/")
    global_acl = generate_global_acl(
        kb_bucket, cfg.get("synthetic_restricted_docs", []) or [], roles, restricted_prefix=restricted_prefix
    )
    acl_path = out_dir / restricted_prefix / "global-acl.json"
    write_json(acl_path, global_acl)

    # Defensive: generated docs/sidecars must never contain real (non-example) emails
    # unless they come from the local untracked mapping. We do not write ACL emails
    # into any public doc; sidecars under data/kb are gitignored.
    doc_manifest = {
        "snapshot_id": snapshot_id,
        "as_of_date": as_of,
        "generated_at": utc_now(),
        "kb_bucket": kb_bucket,
        "counts_by_doc_type": dict(sorted(Counter(d["doc_type"] for d in docs_manifest).items())),
        "counts_by_sensitivity": dict(sorted(Counter(d["sensitivity"] for d in docs_manifest).items())),
        "counts_by_source": dict(sorted(Counter(d["source_system"] for d in docs_manifest).items())),
        "total_documents": len(docs_manifest),
        "global_acl_path": str(acl_path),
        "global_acl_entries": len(global_acl),
        "documents": docs_manifest,
    }
    write_json(out_dir / "kb_docs_manifest.json", doc_manifest)
    return doc_manifest


def resolve_kb_bucket(cli_value: str | None = None) -> str:
    if cli_value:
        return cli_value
    if STACK_OUTPUTS.exists():
        data = json.loads(STACK_OUTPUTS.read_text(encoding="utf-8"))
        for key in ("kb_bucket", "KbBucketName", "kbBucketName", "KnowledgeBaseBucket"):
            if data.get(key):
                return str(data[key])
        if isinstance(data.get("outputs"), dict):
            for key in ("kb_bucket", "KbBucketName", "kbBucketName"):
                if data["outputs"].get(key):
                    return str(data["outputs"][key])
    return "<KB_BUCKET>"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build curated KB docs, sidecars and generated global ACL")
    parser.add_argument("--kb-bucket", default=None, help="KB S3 bucket name (for global ACL S3 URIs)")
    parser.add_argument("--out-dir", default=str(KB_DIR))
    parser.add_argument("--local-acl", default=None, help="local role->email mapping YAML (gitignored)")
    parser.add_argument("--plan", default=str(PLAN_PATH))
    args = parser.parse_args(argv)

    cfg = load_config("sources")
    manifest = load_manifest(str(cfg["snapshot_id"]))
    if not manifest:
        raise SystemExit("missing snapshot manifest; run fetch_sec.py and fetch_press.py first")
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    roles = load_acl_roles(Path(args.local_acl) if args.local_acl else None)
    kb_bucket = resolve_kb_bucket(args.kb_bucket)
    if kb_bucket == "<KB_BUCKET>":
        print("NOTE: KB bucket not known yet (stack outputs missing); global ACL uses placeholder <KB_BUCKET>.")
        print("      Pass --kb-bucket or re-run after deploy so the ACL S3 URIs are real.")
    result = build_kb_docs(cfg, manifest, plan, roles, kb_bucket=kb_bucket, out_dir=Path(args.out_dir))
    print(f"KB docs generated: {result['total_documents']} (types={result['counts_by_doc_type']})")
    print(f"Sensitivities: {result['counts_by_sensitivity']}")
    print(f"Global ACL entries: {result['global_acl_entries']} (emails not printed)")
    print(f"Wrote {Path(args.out_dir) / 'kb_docs_manifest.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
