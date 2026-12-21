import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

import validate_data as vd
from validate_data import validate_all


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _write_doc_with_sidecar(root: Path, doc_id: str, body: str, meta: dict, acl=None):
    p = root / doc_id
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    attrs = {}
    for k, v in meta.items():
        if isinstance(v, bool):
            attrs[k] = {"value": {"type": "BOOLEAN", "booleanValue": v}}
        elif isinstance(v, (int, float)):
            attrs[k] = {"value": {"type": "NUMBER", "numberValue": v}}
        else:
            attrs[k] = {"value": {"type": "STRING", "stringValue": str(v)}}
    sidecar = {"metadataAttributes": attrs}
    if acl:
        sidecar["accessControlList"] = acl
    sp = p.with_name(p.name + ".metadata.json")
    sp.write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
    return {
        "doc_id": doc_id, "local_path": str(p), "sidecar_path": str(sp),
        "sha256": _sha(p), "sidecar_sha256": _sha(sp), "metadata": meta,
        "doc_type": meta["doc_type"], "sensitivity": meta["sensitivity"],
        "published_date": meta["published_date"], "has_per_doc_acl": bool(acl), "bytes": p.stat().st_size,
    }


def _fixture(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(vd, "PROJECT_ROOT", tmp_path)
    (tmp_path / "artifacts" / "phase1").mkdir(parents=True)
    (tmp_path / "artifacts" / "phase1" / "press_fetch_failures.json").write_text(json.dumps({"failures": []}), encoding="utf-8")

    sec_file = tmp_path / "data" / "raw" / "sec" / "10-Q.md"
    sec_file.parent.mkdir(parents=True)
    sec_file.write_text("# 10-Q\n" + "Amazon disclosure. " * 40, encoding="utf-8")
    press_file = tmp_path / "data" / "raw" / "press" / "press.md"
    press_file.parent.mkdir(parents=True)
    press_file.write_text("# Press\n" + "Amazon press release. " * 40, encoding="utf-8")

    sec_url = "https://example.org/sec/10-Q"
    press_url = "https://example.org/press/1"
    acc = "0001018724-26-000040"
    manifest = {
        "snapshot_id": "2026-12-19", "as_of_date": "2026-12-19", "sec_cik": "0001018724", "manifest_hash": "abc123",
        "artifacts": [
            {"artifact_id": "sec:10-Q:acc", "source_system": "SEC", "url": sec_url, "retrieved_at": "2026-12-21T00:00:00Z",
             "sha256": _sha(sec_file), "bytes": sec_file.stat().st_size, "local_path": "data/raw/sec/10-Q.md", "scope_tags": ["form:10-Q"]},
            {"artifact_id": "press:p1", "source_system": "PRESS", "url": press_url, "retrieved_at": "2026-12-21T00:00:00Z",
             "sha256": _sha(press_file), "bytes": press_file.stat().st_size, "local_path": "data/raw/press/press.md", "scope_tags": ["doc:press-release"]},
        ],
    }
    plan = {
        "snapshot_id": "2026-12-19", "as_of_date": "2026-12-19",
        "sec_documents": [{"artifact_id": "sec:10-Q:acc", "accession_number": acc}],
        "press_documents": [{"artifact_id": "press:p1"}],
        "news_documents": [],
        "synthetic_documents": [{"artifact_id": f"synthetic:SYNTHETIC_{x}"} for x in ("board_update", "a", "b")],
    }
    cfg = {
        "snapshot_id": "2026-12-19", "as_of_date": "2026-12-19",
        "kb": {"restricted_prefix": "restricted/"},
        "synthetic_restricted_docs": [{"file": f"SYNTHETIC_{x}.md"} for x in ("board_update", "a", "b")],
    }
    roles = {"analyst": "analyst@example.com", "lead": "ir-lead@example.com"}
    curated = tmp_path / "data" / "curated"
    curated.mkdir(parents=True)
    kb = tmp_path / "data" / "kb"
    kb.mkdir(parents=True)

    # ---- financial_facts: 5000 filler unique groups + net sales/OI Q3 2026 ----
    base = {"cik": "0001018724", "taxonomy": "us-gaap", "concept_label": "x", "frame": None, "is_instant": False,
            "is_annual_duration": False, "is_latest_for_period": True, "is_core_concept": True}
    ff_rows = []
    start0 = date(2000, 1, 1)
    for i in range(5000):
        s = start0 + timedelta(days=i)
        e = s + timedelta(days=2)
        ff_rows.append({**base, "fact_key": f"k{i}", "concept": "OperatingIncomeLoss", "unit": "USD", "value": Decimal("1.00"),
                        "start_date": s, "end_date": e, "fiscal_year": 2000, "fiscal_period": "Q1", "form": "10-K",
                        "filed_date": date(2001, 1, 1), "accession_number": f"a{i}", "duration_days": 3})
    ff_rows.append({**base, "fact_key": "ns", "concept": "RevenueFromContractWithCustomerExcludingAssessedTax", "unit": "USD",
                    "value": Decimal("201_944_000_000.00"), "start_date": date(2026, 7, 1), "end_date": date(2026, 9, 30),
                    "fiscal_year": 2026, "fiscal_period": "Q3", "form": "10-Q", "filed_date": date(2026, 10, 30),
                    "accession_number": acc, "duration_days": 92})
    ff_rows.append({**base, "fact_key": "oi", "concept": "OperatingIncomeLoss", "unit": "USD",
                    "value": Decimal("28076000000.00"), "start_date": date(2026, 7, 1), "end_date": date(2026, 9, 30),
                    "fiscal_year": 2026, "fiscal_period": "Q3", "form": "10-Q", "filed_date": date(2026, 10, 30),
                    "accession_number": acc, "duration_days": 92})
    pq.write_table(pa.Table.from_pylist(ff_rows), curated / "financial_facts.parquet")
    (curated / "concept_discovery_report.json").write_text(json.dumps({
        "roles": [{"role": "net_sales", "resolved": True}, {"role": "capex", "resolved": True}],
        "legacy_current_overlap_years": {"net_sales": [2016], "capex": [2016]},
    }), encoding="utf-8")

    # ---- filings_index ----
    fi_rows = [{"accession_number": acc, "form": "10-Q", "filing_date": date(2026, 10, 30), "report_date": date(2026, 9, 30),
                "primary_document": "q.htm", "primary_doc_url": sec_url, "items": None, "is_xbrl": True, "is_inline_xbrl": True,
                "snapshot_id": "2026-12-19"}]
    pq.write_table(pa.Table.from_pylist(fi_rows), curated / "filings_index.parquet")

    # ---- segment_quarterly: 8 quarters x 3 segments = 24 rows ----
    seg_rows = []
    quarters = [(2025, "Q1", date(2025, 3, 31)), (2025, "Q2", date(2025, 6, 30)), (2025, "Q3", date(2025, 9, 30)), (2025, "Q4", date(2025, 12, 31)),
                (2026, "Q1", date(2026, 3, 31)), (2026, "Q2", date(2026, 6, 30)), (2026, "Q3", date(2026, 9, 30)), (2026, "Q4", date(2026, 12, 31))]
    for fy, fp, pend in quarters:
        for seg, rev, oi, margin in [("North America", 112_852_000_000, 8723000000, Decimal("7.73")),
                                     ("International", 43108000000, 1580000000, Decimal("3.67")),
                                     ("AWS", 45984000000, 17773000000, Decimal("38.65"))]:
            seg_rows.append({"fiscal_year": fy, "fiscal_period": fp, "period_end_date": pend, "segment": seg,
                             "revenue_usd": rev, "operating_income_usd": oi, "operating_margin_pct": margin,
                             "source_accession": acc, "source_url": press_url, "source_kind": "8-K_EX99_1",
                             "verified_by": "test", "notes": ""})
    pq.write_table(pa.Table.from_pylist(seg_rows), curated / "segment_quarterly.parquet")
    (curated / "segment_reconciliation.json").write_text(json.dumps({
        "all_revenue_checks_passed": True, "all_operating_income_checks_passed": True, "period_count": 8,
        "tolerance_rule": "test", "periods": [],
    }), encoding="utf-8")

    # ---- KB docs ----
    docs = []
    sec_doc_id = "public/sec/10q/AMZN_10-Q_Q3_2026_2026-10-30.md"
    docs.append(_write_doc_with_sidecar(kb, sec_doc_id, "# 10-Q\n" + "Amazon disclosure. " * 40, {
        "doc_type": "10-Q", "company": "Amazon.com, Inc.", "fiscal_year": 2026, "fiscal_period": "Q3",
        "published_date": 20261030, "source_url": sec_url, "accession_number": acc, "sensitivity": "public",
    }))
    docs[-1].update({"source_system": "SEC", "source_url": sec_url, "artifact_id": "sec:10-Q:acc", "accession_number": acc})
    press_doc_id = "public/press/2026/2026-04-14_press.md"
    docs.append(_write_doc_with_sidecar(kb, press_doc_id, "# Press\n" + "Amazon press release. " * 40, {
        "doc_type": "press-release", "company": "Amazon.com, Inc.", "published_date": 20260414, "source_url": press_url, "sensitivity": "public",
    }))
    docs[-1].update({"source_system": "PRESS", "source_url": press_url, "artifact_id": "press:p1"})
    acl_override = [{"Name": "analyst@example.com", "Type": "USER", "Access": "ALLOW"}, {"Name": "ir-lead@example.com", "Type": "USER", "Access": "ALLOW"}]
    for x in ("board_update", "a", "b"):
        doc_id = f"restricted/SYNTHETIC_{x}.md"
        docs.append(_write_doc_with_sidecar(kb, doc_id, f"# SYNTHETIC DOCUMENT - NOT REAL AMAZON INFORMATION\n\nSynthetic {x}. " * 20, {
            "doc_type": "synthetic-internal-note", "company": "Amazon.com, Inc.", "published_date": 20261118,
            "source_url": f"https://example.org/corp-intel/synthetic/SYNTHETIC_{x}", "sensitivity": "synthetic-restricted",
        }, acl=acl_override if x == "board_update" else None))
        docs[-1].update({"source_system": "SYNTHETIC"})
    kb_manifest = {
        "snapshot_id": "2026-12-19", "as_of_date": "2026-12-19", "kb_bucket": "<KB_BUCKET>",
        "counts_by_doc_type": {"10-Q": 1, "press-release": 1, "synthetic-internal-note": 3},
        "counts_by_sensitivity": {"public": 2, "synthetic-restricted": 3},
        "documents": docs, "total_documents": len(docs),
    }
    (kb / "kb_docs_manifest.json").write_text(json.dumps(kb_manifest), encoding="utf-8")
    global_acl = []
    for x in ("board_update", "a", "b"):
        global_acl.append({"keyPrefix": f"s3://<KB_BUCKET>/restricted/SYNTHETIC_{x}.md", "aclEntries": [
            {"Name": "analyst@example.com", "Type": "USER", "Access": "DENY" if x == "board_update" else "DENY"},
            {"Name": "ir-lead@example.com", "Type": "USER", "Access": "ALLOW"},
        ]})
    (kb / "restricted" / "global-acl.json").write_text(json.dumps(global_acl), encoding="utf-8")

    # ---- corporate_events: 32 rows across 4 categories ----
    events = []
    cats = ["ACQUISITION", "INVESTMENT", "PARTNERSHIP", "INFRASTRUCTURE"]
    for i in range(32):
        cat = cats[i % 4]
        d = (date(2025, 1, 1) + timedelta(days=i)).isoformat()
        eid = f"EV-2025-{i:03d}"
        events.append({
            "event_id": eid, "event_category": cat, "event_sk": f"{d}#{eid}", "title": "t", "event_date": d,
            "status": "ONGOING", "status_as_of": "2026-12-19", "counterparty": "c", "amount_usd": 100,
            "amount_as_stated": "$100", "business_segment": "Corporate", "summary": "s", "source_type": "PRESS_RELEASE",
            "source_url": press_url, "source_doc_id": press_doc_id, "related_categories": None,
            "confidence": "VERIFIED", "notes": "", "snapshot_id": "2026-12-19",
        })
    (curated / "corporate_events.json").write_text(json.dumps(events), encoding="utf-8")
    return cfg, manifest, plan, curated, kb, roles


def test_validate_all_passes_and_detects_failures(tmp_path: Path, monkeypatch):
    cfg, manifest, plan, curated, kb, roles = _fixture(tmp_path, monkeypatch)
    report = validate_all(cfg=cfg, manifest=manifest, plan=plan, curated_dir=curated, kb_dir=kb, roles=roles)
    assert report["status"] == "PASS", [c for c in report["failed_checks"]]

    # 1) invalid event status -> FAIL
    events = json.loads((curated / "corporate_events.json").read_text(encoding="utf-8"))
    events[0]["status"] = "BOGUS"
    (curated / "corporate_events.json").write_text(json.dumps(events), encoding="utf-8")
    report_bad = validate_all(cfg=cfg, manifest=manifest, plan=plan, curated_dir=curated, kb_dir=kb, roles=roles)
    assert report_bad["status"] == "FAIL"
    assert any(c["id"] == "corporate_events.status_enum" for c in report_bad["failed_checks"])
    events[0]["status"] = "ONGOING"
    (curated / "corporate_events.json").write_text(json.dumps(events), encoding="utf-8")

    # 2) duplicate fact_key -> FAIL
    ff = pq.read_table(curated / "financial_facts.parquet").to_pylist()
    ff[1]["fact_key"] = ff[0]["fact_key"]
    pq.write_table(pa.Table.from_pylist(ff), curated / "financial_facts.parquet")
    report_bad = validate_all(cfg=cfg, manifest=manifest, plan=plan, curated_dir=curated, kb_dir=kb, roles=roles)
    assert any(c["id"] == "financial_facts.fact_key_unique" for c in report_bad["failed_checks"])
    ff[1]["fact_key"] = "k1"
    pq.write_table(pa.Table.from_pylist(ff), curated / "financial_facts.parquet")

    # 3) missing sidecar -> FAIL
    sidecar = kb / "public/press/2026/2026-04-14_press.md.metadata.json"
    content = sidecar.read_text(encoding="utf-8")
    sidecar.unlink()
    report_bad = validate_all(cfg=cfg, manifest=manifest, plan=plan, curated_dir=curated, kb_dir=kb, roles=roles)
    assert any(c["id"] == "kb.files_and_sidecars_exist" for c in report_bad["failed_checks"])
    sidecar.write_text(content, encoding="utf-8")
