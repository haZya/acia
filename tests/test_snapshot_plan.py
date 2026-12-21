import json
from pathlib import Path

import pytest

from common import kb_doc_id_for_press, kb_slug
from plan_snapshot import build_plan, resolve_exhibit_99_1


def _submissions():
    def row(form, filing, report, acc, doc, items="", primary="doc.htm"):
        return {
            "accessionNumber": acc,
            "filingDate": filing,
            "reportDate": report,
            "form": form,
            "items": items,
            "primaryDocument": doc or primary,
            "isXBRL": 1,
            "isInlineXBRL": 1,
            "primaryDocDescription": form,
        }

    rows = [
        row("10-K", "2024-02-02", "2023-12-31", "0001018724-24-000008", "amzn-20231231.htm"),
        row("10-K", "2025-02-07", "2024-12-31", "0001018724-25-000004", "amzn-20241231.htm"),
        row("10-K", "2026-02-06", "2025-12-31", "0001018724-26-000004", "amzn-20251231.htm"),
        row("10-Q", "2025-10-31", "2025-09-30", "0001018724-25-000123", "amzn-20250930.htm"),
        row("10-Q", "2026-04-30", "2026-03-31", "0001018724-26-000014", "amzn-20260331.htm"),
        row("10-Q", "2026-07-31", "2026-06-30", "0001018724-26-000026", "amzn-20260630.htm"),
        row("10-Q", "2026-10-30", "2026-09-30", "0001018724-26-000040", "amzn-20260930.htm"),
        row("8-K", "2026-10-29", "2026-10-29", "0001018724-26-000038", "amzn-20261029.htm", "2.02,9.01"),
        row("8-K", "2026-07-30", "2026-07-30", "0001018724-26-000024", "amzn-20260730.htm", "2.02,9.01"),
        row("8-K", "2024-05-14", "2024-05-14", "0001104659-24-061143", "tm2414460d1_8k.htm", "5.02"),
        row("DEF 14A", "2026-04-09", "2026-05-20", "0001104659-26-041026", "tm261382-1_def14a.htm"),
        row("4", "2026-10-01", "", "0001018724-26-000099", "form4.xml"),
    ]
    cols = list(rows[0].keys())
    return {"filings": {"recent": {c: [r[c] for r in rows] for c in cols}}}


def _config():
    return {
        "snapshot_id": "2026-12-19",
        "as_of_date": "2026-12-19",
        "region": "us-east-1",
        "name_prefix": "corp-intel-poc",
        "company": {"name": "Amazon.com, Inc.", "cik": "0001018724"},
        "sec": {
            "archives_base": "https://www.sec.gov/Archives/edgar/data/1018724",
            "forms": {
                "annual_reports": {"count": 3, "fiscal_years": [2023, 2024, 2025]},
                "quarterly_reports": {"latest_count": 4},
                "earnings_8k_ex99_1": {"latest_count": 2},
                "proxy_def14a": {"latest_count": 1},
            },
            "filings_index_forms": ["10-K", "10-Q", "8-K", "DEF 14A"],
            "filings_index_since": "2023-01-01",
            "extra_curated_8k": [{"accession": "0001104659-24-061143", "reason": "leadership"}],
        },
        "press": {"curated_urls": ["https://press.aboutamazon.com/2026/10/example-press"], "max_items": 70},
        "about_amazon_news": {"allowlist": ["https://www.aboutamazon.com/news/company-news/example-news"], "max_items": 20},
        "synthetic_restricted_docs": [
            {"id": "SYNTHETIC_a", "file": "SYNTHETIC_a.md", "title": "A", "allowed_roles": ["lead"], "acl_source": "global"}
        ],
        "corpus_limits": {"max_kb_documents": 120},
    }


def test_plan_selection_and_exhibit_resolution(tmp_path: Path):
    cfg = _config()
    # cached filing indexes for the two latest 8-K earnings candidates
    for acc, exhibit in [
        ("0001018724-26-000038", "amzn-20260930xex991.htm"),
        ("0001018724-26-000024", "amzn-20260630xex991.htm"),
    ]:
        (tmp_path / f"{acc}.json").write_text(
            json.dumps(
                {
                    "directory": {
                        "item": [
                            {"name": "0001018724-26-000038-index.html"},
                            {"name": "amzn-primary.htm"},
                            {"name": exhibit},
                            {"name": "amzn-otherxex992.htm"},
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
    assert resolve_exhibit_99_1("0001018724-26-000038", "amzn-primary.htm", index_dir=tmp_path) == "amzn-20260930xex991.htm"
    plan = build_plan(cfg, _submissions(), index_dir=tmp_path)
    assert plan["counts"] == {
        "sec_documents": 11,
        "sec_10k": 3,
        "sec_10q": 4,
        "sec_8k_earnings_ex991": 2,
        "sec_def14a": 1,
        "sec_extra_8k": 1,
        "filings_index_rows": 11,
        "press_documents": 1,
        "news_documents": 1,
        "synthetic_restricted_documents": 1,
        "total_kb_documents": 14,
    }
    earn = [d for d in plan["sec_documents"] if d.get("exhibit") == "EX-99.1"]
    assert {d["report_date"] for d in earn} == {"2026-06-30", "2026-09-30"}
    assert any(d["title"].endswith("(Q3 2026)") for d in earn)
    assert all("fp:M" not in " ".join(d["scope_tags"]) for d in plan["sec_documents"])
    # deterministic content hash (independent of generated_at/status)
    plan2 = build_plan(cfg, _submissions(), index_dir=tmp_path)
    assert plan["plan_content_sha256"] == plan2["plan_content_sha256"]


def test_plan_missing_index_raises(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        build_plan(_config(), _submissions(), index_dir=tmp_path)


def test_kb_slug_shortening_is_deterministic_and_bounded():
    slug = "a" * 120
    short = kb_slug(slug)
    assert len(short) <= 72
    assert short == kb_slug(slug)
    assert short != kb_slug("b" * 120)
    assert kb_slug("short-slug") == "short-slug"
    doc_id = kb_doc_id_for_press(source_system="PRESS", published_date="2026-09-16", slug=slug)
    assert doc_id.startswith("public/press/2026/2026-09-16_")
    assert doc_id.endswith(".md")
    assert len(doc_id.rsplit("/", 1)[-1]) <= 90
