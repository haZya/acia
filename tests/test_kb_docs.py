import json
from pathlib import Path

import pytest

import build_kb_docs as bkd
from build_kb_docs import (
    build_kb_docs,
    build_sidecar,
    generate_global_acl,
    per_doc_acl_override,
    sec_html_to_markdown,
)
from common import kb_doc_id_for_press


def _cfg():
    return {
        "snapshot_id": "2026-12-19",
        "as_of_date": "2026-12-19",
        "company": {"name": "Amazon.com, Inc."},
        "kb": {"restricted_prefix": "restricted/"},
        "synthetic_restricted_docs": [
            {"id": "SYNTHETIC_lead_only", "file": "SYNTHETIC_lead_only.md", "title": "Lead only note",
             "published_date": "2026-10-20", "allowed_roles": ["lead"], "acl_source": "global"},
            {"id": "SYNTHETIC_shared", "file": "SYNTHETIC_shared.md", "title": "Shared note",
             "published_date": "2026-11-18", "allowed_roles": ["analyst", "lead"], "acl_source": "per-document",
             "global_acl_conflict_roles": ["analyst"]},
        ],
    }


ROLES = {"analyst": "analyst@example.com", "lead": "ir-lead@example.com"}


def test_sidecar_types_and_acl_override():
    sc = build_sidecar({"doc_type": "10-Q", "fiscal_year": 2026, "is_xbrl": True, "skip": None})
    attrs = sc["metadataAttributes"]
    assert attrs["doc_type"]["value"] == {"type": "STRING", "stringValue": "10-Q"}
    assert attrs["fiscal_year"]["value"] == {"type": "NUMBER", "numberValue": 2026}
    assert attrs["is_xbrl"]["value"] == {"type": "BOOLEAN", "booleanValue": True}
    assert "skip" not in attrs
    assert "accessControlList" not in sc
    acl = [{"Name": "analyst@example.com", "Type": "USER", "Access": "ALLOW"}]
    sc2 = build_sidecar({"doc_type": "x"}, acl_override=acl)
    assert sc2["accessControlList"] == acl


def test_global_acl_deny_overrides_and_per_doc_conflict():
    acl = generate_global_acl("example-bucket", _cfg()["synthetic_restricted_docs"], ROLES)
    assert len(acl) == 2
    lead_only = acl[0]
    assert lead_only["keyPrefix"] == "s3://example-bucket/restricted/SYNTHETIC_lead_only.md"
    by_role = {e["Name"]: e["Access"] for e in lead_only["aclEntries"]}
    assert by_role == {"analyst@example.com": "DENY", "ir-lead@example.com": "ALLOW"}
    # per-document doc deliberately has global DENY for analyst; sidecar override ALLOWs both roles
    shared = acl[1]
    by_role_shared = {e["Name"]: e["Access"] for e in shared["aclEntries"]}
    assert by_role_shared == {"analyst@example.com": "DENY", "ir-lead@example.com": "ALLOW"}
    override = per_doc_acl_override(_cfg()["synthetic_restricted_docs"][1], ROLES)
    assert override == [
        {"Name": "analyst@example.com", "Type": "USER", "Access": "ALLOW"},
        {"Name": "ir-lead@example.com", "Type": "USER", "Access": "ALLOW"},
    ]
    assert per_doc_acl_override(_cfg()["synthetic_restricted_docs"][0], ROLES) is None


def test_sec_html_to_markdown_strips_scripts_and_hidden_xbrl():
    html = """
    <html><body>
      <script>alert('x')</script>
      <ix:header><ix:hidden>SECRET_HIDDEN_FACT</ix:hidden></ix:header>
      <div style="display:none">HIDDEN_DIV</div>
      <h1>Item 1. Business</h1>
      <p>Amazon operates through three reportable segments: North America, International, and AWS.</p>
      <table><tr><th>Segment</th><th>Net sales</th></tr><tr><td>AWS</td><td>128,725</td></tr></table>
    </body></html>
    """
    md = sec_html_to_markdown(html)
    assert "SECRET_HIDDEN_FACT" not in md
    assert "HIDDEN_DIV" not in md
    assert "alert" not in md
    assert "Item 1. Business" in md
    assert "AWS" in md and "128,725" in md


def test_build_kb_docs_full(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(bkd, "PROJECT_ROOT", tmp_path)
    raw_sec = tmp_path / "data" / "raw" / "sec" / "docs" / "acc" / "amzn-20260930.htm"
    raw_sec.parent.mkdir(parents=True)
    raw_sec.write_text(
        "<html><body><h1>Form 10-Q</h1><p>" + ("Amazon net sales and segment disclosure. " * 20) + "</p>"
        "<script>bad()</script></body></html>",
        encoding="utf-8",
    )
    press_md = tmp_path / "data" / "raw" / "press" / "markdown" / "long-slug.md"
    press_md.parent.mkdir(parents=True)
    press_md.write_text("# Press release\n\n" + ("Amazon announced a partnership. " * 20), encoding="utf-8")
    synth_dir = tmp_path / "data" / "synthetic" / "restricted"
    synth_dir.mkdir(parents=True)
    for item in _cfg()["synthetic_restricted_docs"]:
        (synth_dir / item["file"]).write_text(
            "# SYNTHETIC DOCUMENT - NOT REAL AMAZON INFORMATION\n\n" + ("Fictional content for ACL testing. " * 12),
            encoding="utf-8",
        )

    long_slug = "a-very-long-press-release-slug-" + "x" * 80
    press_url = "https://press.aboutamazon.com/2026/4/" + long_slug
    manifest = {
        "artifacts": [
            {
                "artifact_id": "sec:10-Q:acc", "source_system": "SEC", "local_path": str(raw_sec.relative_to(tmp_path)).replace("\\", "/"),
                "url": "https://www.sec.gov/Archives/edgar/data/1018724/acc/amzn-20260930.htm",
                "accession_number": "0001018724-26-000040", "form": "10-Q", "filing_date": "2026-10-30",
                "report_date": "2026-09-30", "kb_doc_id": "public/sec/10q/AMZN_10-Q_Q3_2026_2026-10-30.md",
                "title": "Amazon.com, Inc. Form 10-Q for Q3 2026",
            },
            {
                "artifact_id": "press:long", "source_system": "PRESS", "url": press_url,
                "published_date": "2026-04-14", "slug": long_slug, "title": "A long press release",
                "markdown_path": str(press_md.relative_to(tmp_path)).replace("\\", "/"),
            },
        ]
    }
    plan = {
        "sec_documents": [
            {
                "artifact_id": "sec:10-Q:acc", "form": "10-Q", "exhibit": None,
                "title": "Amazon.com, Inc. Form 10-Q for Q3 2026", "accession_number": "0001018724-26-000040",
                "filing_date": "2026-10-30", "report_date": "2026-09-30",
                "url": "https://www.sec.gov/Archives/edgar/data/1018724/acc/amzn-20260930.htm",
                "kb_doc_id": "public/sec/10q/AMZN_10-Q_Q3_2026_2026-10-30.md",
            }
        ]
    }
    out_dir = tmp_path / "data" / "kb"
    result = build_kb_docs(_cfg(), manifest, plan, ROLES, kb_bucket="example-kb-bucket", out_dir=out_dir, synthetic_src_dir=synth_dir)
    assert result["total_documents"] == 4
    assert result["counts_by_sensitivity"] == {"public": 2, "synthetic-restricted": 2}
    ids = {d["doc_id"] for d in result["documents"]}
    assert "public/sec/10q/AMZN_10-Q_Q3_2026_2026-10-30.md" in ids
    expected_press_id = kb_doc_id_for_press(source_system="PRESS", published_date="2026-04-14", slug=long_slug)
    assert expected_press_id in ids and len(expected_press_id.rsplit("/", 1)[-1]) < 100
    assert "restricted/SYNTHETIC_lead_only.md" in ids and "restricted/SYNTHETIC_shared.md" in ids

    sec_sidecar = json.loads((out_dir / "public/sec/10q/AMZN_10-Q_Q3_2026_2026-10-30.md.metadata.json").read_text(encoding="utf-8"))
    attrs = sec_sidecar["metadataAttributes"]
    assert attrs["doc_type"]["value"]["stringValue"] == "10-Q"
    assert attrs["fiscal_year"]["value"]["numberValue"] == 2026
    assert attrs["fiscal_period"]["value"]["stringValue"] == "Q3"
    assert attrs["accession_number"]["value"]["stringValue"] == "0001018724-26-000040"
    assert attrs["sensitivity"]["value"]["stringValue"] == "public"
    assert "accessControlList" not in sec_sidecar

    lead_sc = json.loads((out_dir / "restricted/SYNTHETIC_lead_only.md.metadata.json").read_text(encoding="utf-8"))
    assert "accessControlList" not in lead_sc
    shared_sc = json.loads((out_dir / "restricted/SYNTHETIC_shared.md.metadata.json").read_text(encoding="utf-8"))
    assert {e["Name"] for e in shared_sc["accessControlList"]} == {"analyst@example.com", "ir-lead@example.com"}
    assert all(e["Access"] == "ALLOW" for e in shared_sc["accessControlList"])

    global_acl = json.loads((out_dir / "restricted/global-acl.json").read_text(encoding="utf-8"))
    assert [e["keyPrefix"] for e in global_acl] == [
        "s3://example-kb-bucket/restricted/SYNTHETIC_lead_only.md",
        "s3://example-kb-bucket/restricted/SYNTHETIC_shared.md",
    ]
    # no real emails in public docs
    for d in result["documents"]:
        if d["sensitivity"] == "public":
            txt = Path(d["local_path"]).read_text(encoding="utf-8")
            assert "@" not in txt.replace("mailto:", "") or "example.com" in txt or "amazon.com" not in txt
            assert "bad()" not in txt
