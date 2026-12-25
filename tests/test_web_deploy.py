from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import deploy_web
import teardown
import up

ROOT = Path(__file__).resolve().parent.parent
HANDLER_PATH = ROOT / "infra" / "lambda" / "web_api" / "handler.py"
ACCT = "98765" + "4321098"  # synthetic non-example account id, built at runtime
EMAIL = "user" + "@" + "example.com"


def _load_handler():
    spec = importlib.util.spec_from_file_location("web_api_handler_test", HANDLER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _seed_root(root: Path) -> dict:
    (root / "evals").mkdir(parents=True, exist_ok=True)
    (root / "evals" / "golden_set.yaml").write_text(
        "- id: A1\n  category: structured_financial\n  core: true\n  question: Net sales?\n"
        "- id: D1\n  category: hybrid_cross_source\n  core: true\n  question: Hybrid?\n"
        "- id: G4\n  category: acl_unanswerable\n  core: true\n  question: Stock price?\n",
        encoding="utf-8",
    )
    kb = root / "data" / "kb" / "kb_docs_manifest.json"
    kb.parent.mkdir(parents=True, exist_ok=True)
    kb.write_text(
        json.dumps(
            {
                "documents": [
                    {
                        "doc_id": "public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md",
                        "source_url": "https://www.sec.gov/Archives/edgar/data/1018724/000101426000004/amzn-20251231.htm",
                        "metadata": {"doc_type": "10-K", "published_date": 20260206, "sensitivity": "public"},
                    }
                ]
            }
        ).replace("000101426000004", "000101872426000004"),
        encoding="utf-8",
    )
    artifacts = root / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    state = {
        "fetched_at": "2026-12-25T00:00:00Z",
        "region": "us-east-1",
        "harnesses": {
            "model_only": {"arn": "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/model"},
            "kb_only": {"arn": "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/kb"},
            "context_on": {"arn": "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/ctx"},
        },
    }
    (artifacts / "agentcore-state.json").write_text(json.dumps(state), encoding="utf-8")
    (artifacts / "deployment-status.json").write_text(json.dumps({"deployed": True, "agentcore": True}), encoding="utf-8")
    return _config_payload()


def _config_payload() -> dict:
    return {
        "snapshot_id": "2026-12-19",
        "as_of_date": "2026-12-19",
        "default_model": "global.amazon.ergo-1.0",
        "default_arm": "context",
        "models": [{"id": "global.amazon.ergo-1.0", "routing": "global-cross-region", "default": True}],
        "arms": [
            {"key": "model", "label": "Model only (A)", "harness": "model_only"},
            {"key": "kb", "label": "Vector KB only (B)", "harness": "kb_only"},
            {"key": "context", "label": "Context On (C)", "harness": "context_on"},
        ],
        "demo_questions": [{"id": "A1", "category": "structured_financial", "question": "Net sales?", "core": True}],
        "tables": ["corporate_events", "filings_index", "financial_facts", "segment_quarterly"],
        "docs": {
            "public/sec/10k/amzn_10-k_fy2025_2026-02-06.md": {
                "url": "https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm",
                "title": "Amazon 10-K (2026-02-06)",
            }
        },
    }


def test_build_hosted_config_and_prepare_bundle(tmp_path: Path):
    _seed_root(tmp_path)
    config, arns = deploy_web.build_hosted_config(tmp_path)
    assert arns == {
        "model": "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/model",
        "kb": "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/kb",
        "context": "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/ctx",
    }
    assert config["snapshot_id"] == "2026-12-19"
    assert config["default_arm"] == "context"
    assert [a["key"] for a in config["arms"]] == ["model", "kb", "context"]
    assert config["demo_questions"][0]["id"] == "A1"
    assert "public/sec/10k/amzn_10-k_fy2025_2026-02-06.md" in config["docs"]
    assert "financial_facts" in config["tables"]

    bundle = tmp_path / "bundle"
    info = deploy_web.prepare_bundle(bundle, root=tmp_path, skip_deps=True)
    assert (bundle / "handler.py").exists()
    saved = json.loads((bundle / "hosted_config.json").read_text(encoding="utf-8"))
    assert saved["default_model"] == "global.amazon.ergo-1.0"
    assert info["docs"] == 1
    assert info["deps"] == []


def test_build_hosted_config_fails_when_harness_missing_or_torn_down(tmp_path: Path):
    _seed_root(tmp_path)
    state_path = tmp_path / "artifacts" / "agentcore-state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["harnesses"].pop("kb_only")
    state_path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(RuntimeError, match="kb->kb_only"):
        deploy_web.build_hosted_config(tmp_path)

    _seed_root(tmp_path)
    (tmp_path / "artifacts" / "deployment-status.json").write_text(json.dumps({"deployed": False}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="torn down"):
        deploy_web.build_hosted_config(tmp_path)


def test_upload_dist_sets_content_types_and_cache_headers(tmp_path: Path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>ui</html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    (dist / "assets" / "app.js.map").write_text("{}", encoding="utf-8")

    class FakeS3:
        def __init__(self):
            self.objects = {}

        def put_object(self, **kwargs):
            self.objects[kwargs["Key"]] = kwargs

    s3 = FakeS3()
    out = deploy_web.upload_dist(s3, "bucket", dist)
    assert out == {"objects_uploaded": 2, "bytes_uploaded": len("<html>ui</html>") + len("console.log(1)")}
    assert s3.objects["index.html"]["ContentType"].startswith("text/html")
    assert s3.objects["index.html"]["CacheControl"] == "no-cache"
    assert s3.objects["assets/app.js"]["ContentType"].startswith("application/javascript")
    assert "immutable" in s3.objects["assets/app.js"]["CacheControl"]
    assert "assets/app.js.map" not in s3.objects


def test_dry_run_cli_entrypoints(capsys):
    assert deploy_web.main([]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "PocWebStack" in out and "public-corpus" in out

    assert up.main([]) == 0
    out = capsys.readouterr().out
    assert "agentcore_deploy.py --apply" in out
    assert "deploy_web.py --apply" not in out  # ENABLE_HOSTED_UI defaults false

    assert teardown.main([]) == 0
    out = capsys.readouterr().out
    assert "hosted UI stack (PocWebStack)" in out


def test_teardown_empty_bucket_plain_and_cleanup_absent():
    class FakePaginator:
        def __init__(self, s3):
            self.s3 = s3

        def paginate(self, Bucket):
            yield {"Contents": [{"Key": "a"}, {"Key": "b"}]}

    class FakeS3:
        def __init__(self):
            self.deleted = []

        def get_paginator(self, name):
            assert name == "list_objects_v2"
            return FakePaginator(self)

        def delete_objects(self, Bucket, Delete):
            self.deleted.extend(o["Key"] for o in Delete["Objects"])
            return {}

    s3 = FakeS3()
    assert teardown.empty_bucket_plain(s3, "bucket") == 2
    assert s3.deleted == ["a", "b"]

    class FakeLogs:
        def describe_log_groups(self, **kwargs):
            return {"logGroups": []}

    class FakeCfn:
        def describe_stacks(self, StackName):
            raise RuntimeError("ValidationError: Stack with id corp-intel-poc-web does not exist")

    class FakeSession:
        def client(self, name):
            if name == "cloudformation":
                return FakeCfn()
            if name == "s3":
                return s3
            if name == "logs":
                return FakeLogs()
            raise AssertionError(name)

    result = teardown.cleanup_web_stack(FakeSession())
    assert result["action"] == "not-found"
    assert result["ok"] is True


def test_handler_pure_logic_and_invocation(monkeypatch):
    handler = _load_handler()
    cfg = _config_payload()
    handler._CFG_CACHE = cfg

    assert handler.normalize_arm("C", cfg["arms"]) == "context"
    assert handler.normalize_arm("kb-only", cfg["arms"]) == "kb"
    with pytest.raises(ValueError):
        handler.normalize_arm("nope", cfg["arms"])
    assert handler.normalize_model("", cfg["default_model"]) is None
    assert handler.normalize_model(cfg["default_model"], cfg["default_model"]) is None
    assert handler.normalize_model("us.amazon.ergo-1.0", cfg["default_model"]) == "us.amazon.ergo-1.0"
    with pytest.raises(ValueError):
        handler.normalize_model("bad model; x", cfg["default_model"])
    redacted = handler._redact(f"arn:aws:iam::{ACCT}:role/x account {ACCT} mail {EMAIL}")
    assert ACCT not in redacted and EMAIL not in redacted and "<arn>" in redacted

    index = handler._Index(cfg)
    answer = handler.sanitize_answer(
        f"See [10-K](https://corp-intel-poc-kb-{ACCT}-us-east-1.s3.amazonaws.com/public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md).",
        index,
    )
    assert ACCT not in answer
    assert "https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm" in answer

    tool_content = json.dumps(
        {
            "retrievalResults": [
                {
                    "content": {"text": "net sales"},
                    "documentId": f"s3://corp-intel-poc-kb-{ACCT}-us-east-1/public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md",
                    "metadata": {"source_url": "https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm"},
                }
            ]
        }
    )
    citations = handler.extract_citations("See `financial_facts`.", [tool_content], index)
    kinds = {c["kind"] for c in citations}
    assert "document" in kinds and "table" in kinds
    assert any(c["url"] and "amzn-20251231.htm" in c["url"] for c in citations)
    assert ACCT not in json.dumps(citations)

    events = [
        {"contentBlockStart": {"contentBlockIndex": 0, "start": {"toolUse": {"name": "kb___Retrieve", "toolUseId": "t1"}}}},
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"toolUse": {"input": '{"x":1}'}}}},
        {"contentBlockStart": {"contentBlockIndex": 1, "start": {"toolResult": {"toolUseId": "t1", "content": [{"text": tool_content}]}}}},
        {"contentBlockDelta": {"contentBlockIndex": 2, "delta": {"text": "FY2025 net sales."}}},
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}, "metrics": {"latencyMs": 20}}},
    ]
    parsed = handler.parse_stream(iter(events), 0.0)
    assert parsed["completed"] is True
    assert parsed["text"] == "FY2025 net sales."
    assert parsed["tool_calls"][0]["input"] == {"x": 1}
    assert parsed["usage"]["total_tokens"] == 15
    assert "net sales" in parsed["tool_results"][0]

    # Status is hosted/public-demo labelled and uses env harness ARNs.
    monkeypatch.setenv(
        "ACIA_HARNESS_ARNS_JSON",
        json.dumps(
            {
                "model": "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/model",
                "kb": "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/kb",
                "context": "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/ctx",
            }
        ),
    )
    status = handler.status_payload()
    assert status["hosted"] is True
    assert status["deployed"] is True
    assert "public-corpus demo" in status["banner"].lower()
    assert status["auth_mode"] == "hosted-public-corpus-demo-no-acl"
    assert [a["key"] for a in status["arms"]] == ["model", "kb", "context"]

    # Ask endpoint with stubbed invoke.
    def fake_invoke(arn, question, model_override, region):
        assert arn.endswith("harness/ctx")
        assert question == "Net sales?"
        assert model_override is None
        return parsed

    monkeypatch.setattr(handler, "_invoke", fake_invoke)
    resp = handler._handle_ask("/api/ask", {"question": "Net sales?", "arm": "C"})
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    result = body["result"]
    assert result["arm"] == "context"
    assert result["ok"] is True
    assert result["tokens"]["total"] == 15
    assert result["citations"]
    assert "harness_arn" not in result
    assert "arn:aws" not in resp["body"]

    # Unanswerable response flags abstention.
    abstain = dict(parsed, text="The closing stock price is not available in the snapshot.")
    monkeypatch.setattr(handler, "_invoke", lambda *a, **k: abstain)
    resp = handler._handle_ask("/api/ask", {"question": "Stock price?", "arm": "model"})
    body = json.loads(resp["body"])
    assert body["result"]["abstention_suspected"] is True

    # Validation and missing harness mapping.
    assert handler._handle_ask("/api/ask", {"question": " "})["statusCode"] == 400
    assert handler._handle_ask("/api/ask", {"question": "Q?", "arm": "bad"})["statusCode"] == 400
    monkeypatch.delenv("ACIA_HARNESS_ARNS_JSON")
    assert handler._handle_ask("/api/ask", {"question": "Q?"})["statusCode"] == 503
