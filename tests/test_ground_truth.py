import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "evals" / "golden_set.yaml"
GT_DIR = ROOT / "evals" / "gt"
CURATED = ROOT / "data" / "curated"


def test_golden_set_structure_and_coverage():
    cqs = yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))
    assert isinstance(cqs, list) and len(cqs) == 38
    ids = [c["id"] for c in cqs]
    assert len(set(ids)) == 38
    expected_ids = (
        [f"A{i}" for i in range(1, 7)] + [f"B{i}" for i in range(1, 7)] + [f"C{i}" for i in range(1, 6)]
        + [f"D{i}" for i in range(1, 7)] + [f"E{i}" for i in range(1, 6)] + [f"F{i}" for i in range(1, 6)]
        + [f"G{i}" for i in range(1, 6)]
    )
    assert ids == expected_ids
    core = {c["id"] for c in cqs if c["core"]}
    assert core == {"A1", "A4", "B2", "B3", "C2", "C4", "D1", "D2", "D3", "E1", "F2", "G4"}
    for c in cqs:
        assert c["snapshot_id"] == "2026-12-19" and c["as_of"] == "2026-12-19"
        assert c["acl_identity"] == "public"
        assert c["expected_response"] and len(c["expected_response"]) > 40
        assert isinstance(c["assertions"], list) and c["assertions"]
        assert isinstance(c["required_sources"], list)
        assert isinstance(c["forbidden_claims"], list)
        assert isinstance(c["numeric_checks"], list)
        assert set(c["ablation_expectation"]) == {"A", "B", "C"}
        assert c["ground_truth_method"]
        # committed golden set must not contain real emails (only example.com placeholders allowed)
        blob = json.dumps(c)
        for email in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", blob):
            assert email.endswith(("example.com", "example.org", "example.net")), email
        for chk in c["numeric_checks"]:
            assert isinstance(chk["value"], (int, float))
            assert chk["unit"] in ("USD_billions", "percent", "percentage_points", "USD_per_share", "count")
            assert chk["tolerance_abs"] >= 0
    # numeric checks exist for all quantitative CQs
    for cid in ["A1", "A2", "A3", "A4", "A5", "A6", "B1", "B2", "B3", "B4", "B5", "B6", "D2", "D3", "D4", "E1", "E5", "F2", "F5"]:
        c = next(x for x in cqs if x["id"] == cid)
        assert c["numeric_checks"], cid
    # G4/G5 must have no numeric checks and forbidden claims
    for cid in ("G4", "G5"):
        c = next(x for x in cqs if x["id"] == cid)
        assert c["numeric_checks"] == [] and c["forbidden_claims"]
    # G1-G3 ACL expectations use logical roles only
    for cid in ("G1", "G2", "G3"):
        c = next(x for x in cqs if x["id"] == cid)
        assert set(c["acl_expectations"]) == {"public", "analyst", "lead"}
        assert c["forbidden_claims"]


def test_ground_truth_sql_files_exist_and_are_single_statement_files():
    cqs = yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))
    refs = {ref for c in cqs for ref in c["ground_truth_refs"]}
    assert refs, "expected ground-truth refs"
    for ref in refs:
        p = ROOT / ref
        assert p.exists(), ref
        assert p.suffix == ".sql"
        sql = p.read_text(encoding="utf-8")
        assert "SELECT" in sql.upper()
    # all sql files use the logical table names
    for p in GT_DIR.glob("*.sql"):
        sql = p.read_text(encoding="utf-8")
        assert "corp_intel." in sql


@pytest.mark.skipif(not (CURATED / "financial_facts.parquet").exists(), reason="curated data not built locally")
def test_ground_truth_build_matches_committed_golden_set():
    import build_ground_truth as bgt

    cqs, sql, meta = bgt.build()
    assert len(cqs) == 38
    assert all(v["ok"] for v in meta["sql_results"].values())
    committed = yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))
    for a, b in zip(committed, cqs):
        assert a["id"] == b["id"]
        assert a["expected_response"] == b["expected_response"]
        assert a["numeric_checks"] == b["numeric_checks"]


@pytest.mark.skipif(not (CURATED / "financial_facts.parquet").exists(), reason="curated data not built locally")
def test_ground_truth_main_default_is_non_destructive_to_tracked_evals(tmp_path: Path):
    import hashlib

    import build_ground_truth as bgt

    tracked = [GOLDEN, ROOT / "evals" / "golden_set_meta.yaml", *sorted(GT_DIR.glob("*.sql"))]
    before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked}
    rc = bgt.main(["--out-dir", str(tmp_path)])
    assert rc == 0
    after = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked}
    assert before == after

    draft = yaml.safe_load((tmp_path / "golden_set.yaml").read_text(encoding="utf-8"))
    committed = yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))
    assert draft == committed
    meta = yaml.safe_load((tmp_path / "golden_set_meta.yaml").read_text(encoding="utf-8"))
    assert meta["status"] == "draft"
    assert all(v["ok"] for v in meta["sql_verification"].values())
