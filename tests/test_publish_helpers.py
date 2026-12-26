import json
from pathlib import Path

import pytest

from aws_state import load_stack_outputs, require_outputs
from publish_snapshot import _content_type, _plan_kb_uploads, _raw_key


def test_raw_key_layout():
    assert _raw_key("2026-12-19", "data/raw/sec/docs/acc/a.htm") == "raw/2026-12-19/sec/docs/acc/a.htm"
    assert _raw_key("2026-12-19", "data/raw/press/html/x.html") == "raw/2026-12-19/press/html/x.html"
    assert _raw_key("2026-12-19", "data/synthetic/restricted/SYNTHETIC_a.md") == "raw/2026-12-19/synthetic/restricted/SYNTHETIC_a.md"
    assert _raw_key("2026-12-19", "data/curated/financial_facts.parquet") == "raw/2026-12-19/curated/financial_facts.parquet"


def test_content_type():
    assert _content_type(Path("a.md")).startswith("text/markdown")
    assert _content_type(Path("a.json")) == "application/json"
    assert _content_type(Path("a.parquet")) == "application/vnd.apache.parquet"
    assert _content_type(Path("a.bin")) == "application/octet-stream"


def test_plan_kb_uploads_only_public_and_restricted(tmp_path: Path):
    (tmp_path / "public" / "press").mkdir(parents=True)
    (tmp_path / "public" / "press" / "a.md").write_text("doc", encoding="utf-8")
    (tmp_path / "public" / "press" / "a.md.metadata.json").write_text("{}", encoding="utf-8")
    (tmp_path / "restricted").mkdir(parents=True)
    (tmp_path / "restricted" / "SYNTHETIC_a.md").write_text("doc", encoding="utf-8")
    (tmp_path / "restricted" / "global-acl.json").write_text("[]", encoding="utf-8")
    (tmp_path / "kb_docs_manifest.json").write_text("{}", encoding="utf-8")
    uploads = _plan_kb_uploads(tmp_path)
    keys = [k for k, _ in uploads]
    assert sorted(keys) == sorted(
        [
            "public/press/a.md",
            "public/press/a.md.metadata.json",
            "restricted/global-acl.json",
            "restricted/SYNTHETIC_a.md",
        ]
    )


def test_stack_outputs_load_and_require(tmp_path: Path):
    p = tmp_path / "stack-outputs.json"
    p.write_text(json.dumps({"stack_name": "corp-intel-poc-data", "outputs": {"RawBucketName": "b"}}), encoding="utf-8")
    outputs = load_stack_outputs(p)
    assert outputs == {"RawBucketName": "b"}
    require_outputs(outputs, ("RawBucketName",))
    with pytest.raises(KeyError):
        require_outputs(outputs, ("RawBucketName", "KbBucketName"))
    with pytest.raises(FileNotFoundError):
        load_stack_outputs(tmp_path / "missing.json")
