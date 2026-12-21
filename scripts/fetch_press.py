#!/usr/bin/env python3
"""Snapshot curated Press Center and About Amazon News pages.

Uses Playwright (headless Chromium) to load each selected page, saves the raw HTML
and a cleaned Markdown body, and records SHA-256 provenance in the snapshot manifest.
Falls back to plain HTTP only if the browser fails; every failure is logged.

Usage:
    python scripts/fetch_press.py [--only press|news|all] [--limit N] [--force]
                                  [--use-requests] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup
from markdownify import markdownify as markdownify_html

from common import (
    PROJECT_ROOT,
    load_config,
    sha256_bytes,
    utc_now,
    write_json,
)
from manifest import finalize_manifest, load_or_new_manifest, make_entry, prune_to_plan, upsert_artifact
from plan_snapshot import PLAN_PATH

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
RAW_PRESS_DIR = PROJECT_ROOT / "data" / "raw" / "press"
RAW_NEWS_DIR = PROJECT_ROOT / "data" / "raw" / "news"
FAILURES_PATH = PROJECT_ROOT / "artifacts" / "phase1" / "press_fetch_failures.json"

_REMOVE_TAGS = ("script", "style", "noscript", "iframe", "form", "button", "svg", "nav", "aside", "footer")
_TRENDING_RE = re.compile(r"trending news|related stories|more from|you might also like|newsletter sign", re.IGNORECASE)


def _rel(path: Path) -> str:
    return str(path.relative_to(PROJECT_ROOT)).replace("\\", "/")


def _slug(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1]


def extract_article(html: str, *, source_system: str) -> dict[str, Any]:
    """Extract title, published date and cleaned Markdown body from a page."""
    soup = BeautifulSoup(html, "lxml")

    title = None
    og_title = soup.find("meta", attrs={"property": "og:title"})
    if og_title and og_title.get("content"):
        title = og_title["content"].strip()
    if not title:
        h1 = soup.find("h1")
        title = h1.get_text(" ", strip=True) if h1 else (soup.title.get_text(strip=True) if soup.title else "")
    title = re.sub(r"\s+", " ", title or "").strip()

    published = None
    for attrs in (
        {"property": "article:published_time"},
        {"name": "article:published_time"},
        {"name": "parsely-pub-date"},
        {"name": "date"},
    ):
        meta = soup.find("meta", attrs=attrs)
        if meta and meta.get("content"):
            published = meta["content"].strip()
            break
    if not published:
        time_el = soup.find("time")
        if time_el and time_el.get("datetime"):
            published = time_el["datetime"].strip()
    published_date = published[:10] if published and re.match(r"\d{4}-\d{2}-\d{2}", published) else None

    description = ""
    og_desc = soup.find("meta", attrs={"property": "og:description"})
    if og_desc and og_desc.get("content"):
        description = og_desc["content"].strip()

    if source_system == "NEWS":
        candidates = soup.select("article.ArticlePage-articleBody") or soup.find_all("article") or soup.find_all("main")
    else:
        candidates = soup.find_all("article") or soup.find_all("main")
    if not candidates:
        candidates = [soup.body] if soup.body else []
    if not candidates or candidates[0] is None:
        raise ValueError("no article/main container found")
    best = max(candidates, key=lambda el: len(el.get_text(" ", strip=True)))

    for tag in best.find_all(_REMOVE_TAGS):
        tag.decompose()
    # Remove trending / related / newsletter blocks.
    for el in list(best.find_all(True)):
        if getattr(el, "attrs", None) is None:
            continue
        classes = " ".join(el.get("class") or [])
        ident = el.get("id") or ""
        if re.search(r"trending|related|newsletter|social-share|recirculat|outbrain|taboola", classes + " " + ident, re.I):
            el.decompose()
            continue
        if el.name == "div" and len(el.get_text(" ", strip=True)) < 1200:
            text = el.get_text(" ", strip=True)
            if _TRENDING_RE.search(text[:120]):
                el.decompose()
    # Some Brightspot pages keep a trailing contentContainer with "Trending news and stories".
    for el in list(best.find_all("div", class_=re.compile("contentContainer"))):
        text = el.get_text(" ", strip=True)
        if _TRENDING_RE.search(text[:80]):
            el.decompose()

    text = markdownify_html(str(best), heading_style="ATX", bullets="-", strip=["img"])
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) < 200:
        raise ValueError(f"extracted Markdown body too short ({len(text)} chars)")
    return {
        "title": title,
        "published_date": published_date,
        "description": description,
        "markdown": text + "\n",
    }


def _fetch_with_playwright(page, url: str) -> tuple[bytes, int, str, str]:
    resp = page.goto(url, wait_until="domcontentloaded", timeout=60000)
    if resp is None:
        raise RuntimeError("no HTTP response")
    status = resp.status
    content_type = resp.headers.get("content-type", "text/html")
    try:
        page.wait_for_selector("article, main", timeout=12000)
    except Exception:  # noqa: BLE001 - some pages may not expose the selector in time
        pass
    try:
        body = resp.body()
    except Exception:  # noqa: BLE001
        body = b""
    if not body:
        body = page.content().encode("utf-8")
    return body, status, content_type, "playwright"


def _fetch_with_requests(session: requests.Session, url: str) -> tuple[bytes, int, str, str]:
    resp = session.get(url, timeout=45)
    return resp.content, resp.status_code, resp.headers.get("Content-Type", "text/html"), "requests-fallback"


def fetch_all(
    cfg: dict[str, Any],
    plan: dict[str, Any],
    *,
    only: str = "all",
    limit: int | None = None,
    force: bool = False,
    use_requests: bool = False,
    dry_run: bool = False,
) -> tuple[int, list[dict[str, Any]]]:
    manifest = load_or_new_manifest(cfg)
    failures: list[dict[str, Any]] = []
    snapshot_id = str(cfg["snapshot_id"])

    items: list[dict[str, Any]] = []
    if only in ("all", "press"):
        for d in plan.get("press_documents", []):
            items.append({**d, "source_system": "PRESS"})
    if only in ("all", "news"):
        for d in plan.get("news_documents", []):
            items.append({**d, "source_system": "NEWS"})
    if limit is not None:
        items = items[: max(0, int(limit))]

    if dry_run:
        print(f"DRY RUN: would fetch {len(items)} pages (press/news).")
        for item in items[:10]:
            print(f"  {item['source_system']}: {item['url']}")
        if len(items) > 10:
            print(f"  ... and {len(items) - 10} more")
        return 0, []

    press_delay = 1.0
    news_delay = float(cfg.get("about_amazon_news", {}).get("crawl_delay_seconds", 10))
    session = requests.Session()
    session.headers.update({"User-Agent": BROWSER_UA, "Accept": "text/html,application/xhtml+xml"})

    playwright_ctx = None
    browser = None
    page = None
    if not use_requests:
        try:
            from playwright.sync_api import sync_playwright

            playwright_ctx = sync_playwright().start()
            browser = playwright_ctx.chromium.launch(headless=True)
            context = browser.new_context(user_agent=BROWSER_UA, viewport={"width": 1366, "height": 900})
            page = context.new_page()
        except Exception as exc:  # noqa: BLE001 - fall back to plain HTTP
            print(f"Playwright unavailable ({type(exc).__name__}); using requests fallback.")
            playwright_ctx = None
            page = None

    fetched = 0
    try:
        for idx, item in enumerate(items):
            url = item["url"]
            src = item["source_system"]
            slug = _slug(url)
            base_dir = RAW_PRESS_DIR if src == "PRESS" else RAW_NEWS_DIR
            html_path = base_dir / "html" / f"{slug}.html"
            md_path = base_dir / "markdown" / f"{slug}.md"
            artifact_id = item["artifact_id"]

            # Skip only when both files exist and --force is not set.
            if html_path.exists() and md_path.exists() and not force:
                raw_bytes = html_path.read_bytes()
                meta = extract_article(raw_bytes.decode("utf-8", errors="replace"), source_system=src)
                entry = _build_entry(
                    cfg, item, raw_bytes=raw_bytes, status=200, content_type="text/html",
                    local_html=html_path, local_md=md_path, meta=meta, render_mode="cached",
                )
                upsert_artifact(manifest, entry)
                fetched += 1
                print(f"[cached] {src} {slug}")
                continue

            try:
                if page is not None:
                    try:
                        raw_bytes, status, ctype, mode = _fetch_with_playwright(page, url)
                    except Exception as exc:  # noqa: BLE001 - fallback to requests
                        print(f"[warn] Playwright failed for {slug} ({type(exc).__name__}); trying requests")
                        raw_bytes, status, ctype, mode = _fetch_with_requests(session, url)
                else:
                    raw_bytes, status, ctype, mode = _fetch_with_requests(session, url)
                if status != 200:
                    raise RuntimeError(f"HTTP {status}")
                meta = extract_article(raw_bytes.decode("utf-8", errors="replace"), source_system=src)
                html_path.parent.mkdir(parents=True, exist_ok=True)
                html_path.write_bytes(raw_bytes)
                md_path.parent.mkdir(parents=True, exist_ok=True)
                md_path.write_text(meta["markdown"], encoding="utf-8", newline="\n")
                entry = _build_entry(
                    cfg, item, raw_bytes=raw_bytes, status=status, content_type=ctype,
                    local_html=html_path, local_md=md_path, meta=meta, render_mode=mode,
                )
                upsert_artifact(manifest, entry)
                fetched += 1
                print(f"[ok] {src} {slug} ({len(raw_bytes)} bytes, {len(meta['markdown'])} chars, {mode})")
            except Exception as exc:  # noqa: BLE001
                failures.append({"url": url, "source_system": src, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
                print(f"[FAIL] {src} {slug}: {type(exc).__name__}: {str(exc)[:120]}")

            if idx < len(items) - 1:
                time.sleep(news_delay if src == "NEWS" else press_delay)
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        if playwright_ctx is not None:
            try:
                playwright_ctx.stop()
            except Exception:  # noqa: BLE001
                pass

    if failures:
        write_json(FAILURES_PATH, {"checked_at": utc_now(), "failures": failures})
    else:
        write_json(FAILURES_PATH, {"checked_at": utc_now(), "failures": []})
    prune_to_plan(manifest, plan)
    finalize_manifest(manifest, write_committed_copy=False)
    return (1 if failures else 0), failures


def _build_entry(
    cfg: dict[str, Any],
    item: dict[str, Any],
    *,
    raw_bytes: bytes,
    status: int,
    content_type: str,
    local_html: Path,
    local_md: Path,
    meta: dict[str, Any],
    render_mode: str,
) -> dict[str, Any]:
    src = item["source_system"]
    url = item["url"]
    md_bytes = meta["markdown"].encode("utf-8")
    scope_tags = list(item.get("scope_tags") or [])
    if meta.get("published_date"):
        scope_tags.append(f"date:{meta['published_date']}")
    doc_type = "press-release" if src == "PRESS" else "news-article"
    return make_entry(
        artifact_id=item["artifact_id"],
        source_system=src,
        url=url,
        retrieved_at=utc_now(),
        http_status=status,
        content_type=content_type,
        data=raw_bytes,
        local_path=_rel(local_html),
        scope_tags=scope_tags,
        notes=f"Rendered with {render_mode}; cleaned Markdown saved separately.",
        extra={
            "doc_type": doc_type,
            "title": meta["title"],
            "published_date": meta.get("published_date"),
            "description": meta.get("description", ""),
            "slug": _slug(url),
            "markdown_path": _rel(local_md),
            "markdown_sha256": sha256_bytes(md_bytes),
            "markdown_bytes": len(md_bytes),
            "render_mode": render_mode,
            "snapshot_id": str(cfg["snapshot_id"]),
        },
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch curated Press Center and About Amazon News pages")
    parser.add_argument("--only", choices=["press", "news", "all"], default="all")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--use-requests", action="store_true", help="skip Playwright and use plain HTTP")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--plan", default=str(PLAN_PATH))
    args = parser.parse_args(argv)

    cfg = load_config("sources")
    plan_path = Path(args.plan)
    if not plan_path.exists():
        raise SystemExit(f"missing snapshot plan {plan_path}; run `python scripts/plan_snapshot.py` first")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    if plan.get("snapshot_id") != str(cfg["snapshot_id"]):
        raise SystemExit("snapshot plan does not match config/sources.yaml snapshot_id")
    rc, failures = fetch_all(
        cfg, plan, only=args.only, limit=args.limit, force=args.force,
        use_requests=args.use_requests, dry_run=args.dry_run,
    )
    if args.dry_run:
        return rc
    print(f"Done. Failures: {len(failures)} (log: {FAILURES_PATH.relative_to(PROJECT_ROOT)})")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
