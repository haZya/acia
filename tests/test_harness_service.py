from __future__ import annotations

import json
from pathlib import Path

import pytest

import harness_service as svc

ACCT = "98765" + "4321098"  # synthetic non-example account id, built at runtime


def _write_kb_manifest(root: Path) -> None:
    path = root / "data" / "kb" / "kb_docs_manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    docs = [
        {
            "doc_id": "public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md",
            "source_url": "https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm",
            "metadata": {"doc_type": "10-K", "published_date": 20260206, "fiscal_year": 2025, "sensitivity": "public"},
        },
        {
            "doc_id": "public/sec/8k/AMZN_8-K_2026-10-29_EARNINGS_EX991.md",
            "source_url": "https://www.sec.gov/Archives/edgar/data/1018724/000101872426000038/amzn-20260930xex991.htm",
            "metadata": {"doc_type": "8-K-earnings", "published_date": 20261029, "sensitivity": "public"},
        },
        {
            "doc_id": "public/press/2024/2024-01-29_amazon-and-irobot-agree-to-terminate.md",
            "source_url": "https://press.aboutamazon.com/2024/1/amazon-and-irobot-terminate",
            "metadata": {"doc_type": "press-release", "published_date": 20240129, "sensitivity": "public"},
        },
    ]
    path.write_text(json.dumps({"documents": docs}), encoding="utf-8")


def test_normalize_arm_and_arms():
    cfg = {"arms": {"model": {}, "kb": {}, "context": {}}, "default_arm": "context"}
    assert svc.normalize_arm(None, cfg) == "context"
    assert svc.normalize_arm("A", cfg) == "model"
    assert svc.normalize_arm("kb-only", cfg) == "kb"
    assert svc.normalize_arm("context_on", cfg) == "context"
    with pytest.raises(ValueError):
        svc.normalize_arm("nope", cfg)
    assert svc.normalize_arms("all", cfg) == ["model", "kb", "context"]
    assert svc.normalize_arms("B,C,A", cfg) == ["kb", "context", "model"]
    assert svc.normalize_arms(["context", "context"], cfg) == ["context"]
    with pytest.raises(ValueError):
        svc.normalize_arms("", cfg)


def test_validate_question_and_model_override():
    assert svc.validate_question("  What was net sales?  ") == "What was net sales?"
    for bad in ("", "   ", "x" * (svc.MAX_QUESTION_CHARS + 1)):
        with pytest.raises(ValueError):
            svc.validate_question(bad)
    assert svc.validate_model_override("") is None
    assert svc.validate_model_override("global.amazon.ergo-1.0") == "global.amazon.ergo-1.0"
    with pytest.raises(ValueError):
        svc.validate_model_override("bad model id; drop table")


def test_parse_stream_full_preserves_long_tool_results_and_links_tool_name():
    long_text = json.dumps({"retrievalResults": [{"text": "x" * 5000, "tail": "END"}]})
    events = [
        {"messageStart": {"role": "assistant"}},
        {"contentBlockStart": {"contentBlockIndex": 0, "start": {"toolUse": {"name": "kb___Retrieve", "toolUseId": "t1", "serverName": None}}}},
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"toolUse": {"input": '{"retrievalQuery":'}}}},
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"toolUse": {"input": '{"text":"net sales"}}'}}}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"contentBlockStart": {"contentBlockIndex": 1, "start": {"toolResult": {"toolUseId": "t1", "status": "success", "content": []}}}},
        {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"toolResult": [{"text": long_text[:2500]}]}}},
        {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"toolResult": [{"text": long_text[2500:]}]}}},
        {"contentBlockDelta": {"contentBlockIndex": 2, "delta": {"text": "FY2025 net sales were $716.924 billion."}}},
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": {"inputTokens": 10, "outputTokens": 20, "totalTokens": 30}, "metrics": {"latencyMs": 100}}},
    ]
    parsed = svc.parse_stream_full(iter(events), 0.0)
    assert parsed["completed"] is True
    assert parsed["text"] == "FY2025 net sales were $716.924 billion."
    assert parsed["tool_calls"][0]["input"] == {"retrievalQuery": {"text": "net sales"}}
    assert parsed["tool_results"][0]["tool_name"] == "kb___Retrieve"
    assert parsed["tool_results"][0]["content"] == long_text
    assert '"tail": "END"' in parsed["tool_results"][0]["content"]
    assert parsed["usage"]["total_tokens"] == 30
    assert parsed["harness_latency_ms"] == 100


def test_parse_stream_full_timeout_runtime_error_and_cap():
    events = [
        {"contentBlockStart": {"contentBlockIndex": 0, "start": {"toolUse": {"name": "x", "toolUseId": "t1"}}}},
        {"contentBlockStart": {"contentBlockIndex": 1, "start": {"toolResult": {"toolUseId": "t1", "content": [{"text": "a" * 100}]}}}},
        {"messageStop": {"stopReason": "max_iterations_exceeded"}},
    ]
    parsed = svc.parse_stream_full(iter(events), 0.0, max_tool_result_chars=20)
    assert parsed["timed_out"] is True
    assert parsed["completed"] is False
    assert parsed["tool_results"][0]["content"] == "a" * 20

    err = svc.parse_stream_full(iter([{"runtimeClientError": {"message": "boom"}}]), 0.0)
    assert err["completed"] is False
    assert err["runtime_errors"][0]["kind"] == "runtimeClientError"


def test_doc_index_and_citation_extraction_marks_sources_clickable(tmp_path: Path):
    _write_kb_manifest(tmp_path)
    index = svc.build_doc_index(tmp_path)
    assert "public/sec/10k/amzn_10-k_fy2025_2026-02-06.md" in index["docs"]
    assert index["tables"] >= {"financial_facts", "corporate_events"}

    kb_content = json.dumps(
        {
            "retrievalResults": [
                {
                    "content": {"text": "FY2025 net sales were $716.924 billion."},
                    "documentId": f"s3://corp-intel-poc-kb-{ACCT}-us-east-1/public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md",
                    "location": {
                        "s3Location": {
                            "uri": f"https://corp-intel-poc-kb-{ACCT}-us-east-1.s3.amazonaws.com/public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md"
                        }
                    },
                    "metadata": {
                        "_document_title": "AMZN_10-K_FY2025_2026-02-06.md",
                        "source_url": "https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm",
                    },
                }
            ]
        }
    )
    context_content = json.dumps(
        {
            "answer": "Answer",
            "citations": [
                {
                    "startIndex": 0,
                    "endIndex": 10,
                    "references": [
                        {
                            "documentId": f"s3://corp-intel-poc-kb-{ACCT}-us-east-1/public/sec/8k/AMZN_8-K_2026-10-29_EARNINGS_EX991.md",
                            "nodeId": "concept:AWS%20segment%20revenue",
                        },
                        {"edgeId": "glue-table:corp_intel.financial_facts", "nodeId": "<arn>"},
                    ],
                }
            ],
        }
    )
    parsed = {
        "text": (
            "Net sales were $716.924 billion ([10-K](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm)). "
            "See `financial_facts` and https://example.org/unknown-source for details."
        ),
        "tool_results": [
            {"content": kb_content, "tool_name": "kb___Retrieve"},
            {"content": context_content, "tool_name": "context___context___AgenticRetrieve"},
        ],
    }
    answer, citations, abstention = svc.build_citations(parsed, index)
    assert abstention is False
    assert ACCT not in answer
    assert "$716.924 billion" in answer
    docs = [c for c in citations if c["kind"] == "document"]
    urls = {c["url"] for c in docs}
    assert "https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm" in urls
    assert "https://www.sec.gov/Archives/edgar/data/1018724/000101872426000038/amzn-20260930xex991.htm" in urls
    assert all(c["verified"] for c in docs if c["url"] and "unknown" not in str(c["url"]))
    # dedupe: the same 10-K URL appears in tool result and inline markdown link
    tenk = [c for c in docs if c["url"] and "amzn-20251231.htm" in c["url"]]
    assert len(tenk) == 1
    concepts = [c for c in citations if c["kind"] == "concept"]
    assert any("AWS segment revenue" in c["title"] for c in concepts)
    tables = [c for c in citations if c["kind"] == "table"]
    assert {t["title"] for t in tables} >= {"corp_intel.financial_facts"}
    unknown = [c for c in citations if c["url"] == "https://example.org/unknown-source"]
    assert unknown and unknown[0]["verified"] is False
    blob = json.dumps(citations)
    assert ACCT not in blob
    assert "<arn>" not in blob


def test_sanitize_answer_rewrites_kb_links_and_redacts_account_ids(tmp_path: Path):
    _write_kb_manifest(tmp_path)
    index = svc.build_doc_index(tmp_path)
    raw = (
        f"Source: [10-K](https://corp-intel-poc-kb-{ACCT}-us-east-1.s3.amazonaws.com/public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md) "
        f"and s3://corp-intel-poc-kb-{ACCT}-us-east-1/public/press/2024/2024-01-29_amazon-and-irobot-agree-to-terminate.md "
        f"role arn:aws:iam::{ACCT}:role/demo"
    )
    clean = svc.sanitize_answer_text(raw, index)
    assert ACCT not in clean
    assert "https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm" in clean
    assert "https://press.aboutamazon.com/2024/1/amazon-and-irobot-terminate" in clean
    assert "<arn>" in clean


def test_abstention_heuristic():
    assert svc.looks_like_abstention("The closing stock price is not available in the snapshot.")
    assert svc.looks_like_abstention("I can\u2019t verify that from the corpus.")
    assert not svc.looks_like_abstention("FY2025 net sales were $716.924 billion.")
    assert not svc.looks_like_abstention("The release does not provide a segment margin breakdown.", has_citations=True)
    assert svc.looks_like_abstention("The release does not provide that figure.", has_citations=False)


def test_citations_filter_opaque_concepts_and_cap_noise(tmp_path: Path):
    _write_kb_manifest(tmp_path)
    index = svc.build_doc_index(tmp_path)
    refs = [{"nodeId": f"segmentQuarterlyMetric:{i:016x}"} for i in range(10)]
    refs += [{"nodeId": f"AMZN_8-K_2025-0{i}-01_EARNINGS_EX991.md"} for i in range(1, 5)]
    refs += [{"nodeId": "ontology-schema:https://example.org/corp-intel#ReportedFinancialFact"}]
    refs += [
        {"nodeId": "concept:AWS%20segment%20revenue"},
        {"nodeId": "concept:Amazon%20consolidated%20net%20sales"},
        {"nodeId": "concept:SegmentQuarterlyMetric"},
        {"nodeId": "concept:CorporateEvent"},
    ]
    tool_content = json.dumps({"citations": [{"references": refs}]})
    parsed = {"text": "See `financial_facts`.", "tool_results": [{"content": tool_content}]}
    _, citations, _ = svc.build_citations(parsed, index)
    concepts = [c["title"] for c in citations if c["kind"] == "concept"]
    assert "ReportedFinancialFact" in concepts
    assert len(concepts) <= svc.CITATION_LIMITS["concept"]
    for title in concepts:
        assert ":" not in title and not title.endswith(".md") and "segmentQuarterlyMetric" not in title
    tables = [c for c in citations if c["kind"] == "table"]
    assert len(tables) <= svc.CITATION_LIMITS["table"]


def test_abstention_keeps_only_answer_named_citations(tmp_path: Path):
    _write_kb_manifest(tmp_path)
    index = svc.build_doc_index(tmp_path)
    tool_doc = json.dumps(
        {
            "retrievalResults": [
                {
                    "documentId": "s3://bucket/public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md",
                    "metadata": {"source_url": "https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm"},
                }
            ]
        }
    )
    parsed = {
        "text": "The closing stock price is not available in the snapshot.",
        "tool_results": [{"content": tool_doc}],
    }
    answer, citations, abstention = svc.build_citations(parsed, index)
    assert abstention is True
    assert citations == []
    assert "not available" in answer


def test_service_status_and_harness_unavailable_without_marker(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MODEL_ID", "global.amazon.ergo-1.0")
    status = svc.service_status(root=tmp_path)
    assert status["deployed"] is False
    assert status["snapshot_id"] == "2026-12-19"
    assert status["default_model"] == "global.amazon.ergo-1.0"
    assert any("stack outputs" in m for m in status["missing"])
    with pytest.raises(svc.HarnessUnavailable):
        svc.ask_harness("Question?", root=tmp_path)


def _write_active_artifacts(root: Path, *, marker: bool = True, teardown_newer: bool = False) -> None:
    (root / "artifacts").mkdir(parents=True, exist_ok=True)
    state = {
        "fetched_at": "2026-12-24T01:00:00Z",
        "region": "us-east-1",
        "harnesses": {
            "model_only": {"id": "h-model", "arn": "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/model", "version": 2, "status": "READY", "allowed_tools": ["@none"]},
            "kb_only": {"id": "h-kb", "arn": "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/kb", "version": 2, "status": "READY"},
            "context_on": {"id": "h-ctx", "arn": "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/ctx", "version": 2, "status": "READY"},
        },
        "gateways": {"corp-intel-kb-gw": {"id": "g1", "arn": "arn:aws:x:y:111122223333:g/1", "url": "https://example.com/mcp", "status": "READY", "targets": {"kb": {}}}},
        "policy_engines": {"context_policy": {"id": "pe", "status": "ACTIVE", "policies": {"P": {"status": "ACTIVE"}}}},
    }
    (root / "artifacts" / "agentcore-state.json").write_text(json.dumps(state), encoding="utf-8")
    (root / "artifacts" / "stack-outputs.json").write_text(
        json.dumps({"stack_name": "corp-intel-poc-data", "stack_status": "CREATE_COMPLETE", "outputs": {"KnowledgeBaseId": "KB123", "KnowledgeBaseArn": "arn:aws:bedrock:us-east-1:111122223333:knowledge-base/KB123"}}),
        encoding="utf-8",
    )
    (root / "artifacts" / "context-state.json").write_text(
        json.dumps({"agent_context": {"id": "ac-abc", "arn": "arn:aws:context:us-east-1:111122223333:agent-context/ac-abc", "status": "ACTIVE"}}),
        encoding="utf-8",
    )
    kb_sync = {
        "started_at": "2026-12-24T00:00:00Z",
        "data_sources": {
            "public": {
                "expected_documents": 106,
                "ingestion_job": {"status": "COMPLETE", "statistics": {"numberOfNewDocumentsIndexed": 106}, "failed_documents": 0, "updatedAt": "2026-12-24T00:10:00Z"},
            }
        },
    }
    (root / "artifacts" / "phase1").mkdir(parents=True, exist_ok=True)
    (root / "artifacts" / "phase1" / "kb_sync.json").write_text(json.dumps(kb_sync), encoding="utf-8")
    if marker:
        (root / "artifacts" / "deployment-status.json").write_text(json.dumps({"deployed": True, "agentcore": True}), encoding="utf-8")
    if teardown_newer:
        (root / "artifacts" / "phase1" / "teardown_report.json").write_text(
            json.dumps({"ok": True, "completed_at": "2026-12-24T02:00:00Z"}), encoding="utf-8"
        )


def test_status_with_active_marker_and_stale_legacy_fallback(tmp_path: Path):
    _write_active_artifacts(tmp_path, marker=True)
    status = svc.service_status(root=tmp_path)
    assert status["deployed"] is True
    assert status["agent_context"]["status"] == "ACTIVE"
    assert status["harnesses"]["context_on"]["status"] == "READY"
    assert status["kb_sync"]["public"]["indexed_documents"] == 106
    # The backend status view omits IDs/ARNs/URLs when include_ids=False.
    public = svc.service_status(root=tmp_path, include_ids=False)
    blob = json.dumps(public)
    assert "arn:aws" not in blob
    assert "ac-abc" not in blob
    assert "KB123" not in blob

    legacy = tmp_path / "legacy"
    _write_active_artifacts(legacy, marker=False, teardown_newer=True)
    assert svc.service_status(root=legacy)["deployed"] is False

    legacy_active = tmp_path / "legacy_active"
    _write_active_artifacts(legacy_active, marker=False, teardown_newer=False)
    assert svc.service_status(root=legacy_active)["deployed"] is True


def test_ask_harness_invokes_and_returns_public_result(tmp_path: Path, monkeypatch):
    _write_kb_manifest(tmp_path)
    _write_active_artifacts(tmp_path, marker=True)
    captured: dict = {}

    class FakeSession:
        pass

    def fake_session(region, profile):
        captured["region"] = region
        captured["profile"] = profile
        return FakeSession()

    def fake_invoke(*, session, harness_arn, question, model_override, max_attempts, backoff_seconds):
        captured.update(harness_arn=harness_arn, question=question, model_override=model_override, max_attempts=max_attempts)
        return {
            "text": "Net sales were reported in the 10-K.",
            "tool_calls": [{"name": "context___context___AgenticRetrieve", "input": {"secret": "x"}}],
            "tool_results": [
                {
                    "content": json.dumps(
                        {
                            "citations": [
                                {
                                    "references": [
                                        {"documentId": f"s3://corp-intel-poc-kb-{ACCT}-us-east-1/public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md"}
                                    ]
                                }
                            ]
                        }
                    )
                }
            ],
            "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
            "stop_reasons": ["end_turn"],
            "latency_ms": 1234,
            "harness_latency_ms": 1000,
            "completed": True,
            "timed_out": False,
            "attempts": [{"attempt": 1, "ok": True}],
            "ok": True,
            "error": None,
        }

    monkeypatch.setattr(svc, "make_boto3_session", fake_session)
    monkeypatch.setattr(svc, "invoke_harness_once", fake_invoke)
    result = svc.ask_harness("  What was net sales?  ", arm="C", model="us.amazon.ergo-1.0", root=tmp_path)
    assert captured["question"] == "What was net sales?"
    assert captured["harness_arn"].endswith("harness/ctx")
    assert captured["model_override"] == "us.amazon.ergo-1.0"
    assert result["arm"] == "context"
    assert result["arm_label"] == "Context On (C)"
    assert result["model_id"] == "us.amazon.ergo-1.0"
    assert result["model_override"] is True
    assert result["answer"].startswith("Net sales")
    assert result["citations"] and result["citations"][0]["kind"] == "document"
    assert result["citations"][0]["url"].startswith("https://www.sec.gov/")
    assert result["tool_calls"] == ["context___context___AgenticRetrieve"]
    assert "input" not in json.dumps(result["tool_calls"])
    assert result["tokens"] == {"input": 100, "output": 20, "total": 120, "cache_read": 0, "cache_write": 0}
    assert result["attempt_count"] == 1
    assert result["ok"] is True
    assert "session_id" not in result
    assert "harness_arn" not in result

    # Default model selection is sent as no override.
    svc.ask_harness("Q?", arm="model", model="global.amazon.ergo-1.0", root=tmp_path)
    assert captured["model_override"] is None
    assert captured["harness_arn"].endswith("harness/model")


def test_compare_arms_keeps_going_and_records_per_arm_errors(tmp_path: Path, monkeypatch):
    _write_kb_manifest(tmp_path)
    _write_active_artifacts(tmp_path, marker=True)

    def fake_ask(question, *, arm=None, **kwargs):
        if arm == "kb":
            raise RuntimeError("ARN arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/kb failed")
        return {
            "arm": arm,
            "arm_label": f"Label {arm}",
            "question": question,
            "answer": "ok",
            "citations": [],
            "tokens": {"input": 1, "output": 1, "total": 2},
            "tool_call_count": 0,
            "tool_calls": [],
            "latency_ms": 5,
            "harness_latency_ms": 4,
            "completed": True,
            "ok": True,
            "timed_out": False,
            "abstention_suspected": False,
            "error": None,
            "attempt_count": 1,
            "model_id": "global.amazon.ergo-1.0",
            "model_override": False,
        }

    monkeypatch.setattr(svc, "ask_harness", fake_ask)
    out = svc.compare_arms("Q?", arms="all", root=tmp_path, progress=lambda k: None)
    assert out["arms"] == ["model", "kb", "context"]
    assert [r["arm"] for r in out["results"]] == ["model", "kb", "context"]
    kb = next(r for r in out["results"] if r["arm"] == "kb")
    assert kb["ok"] is False
    assert "arn:aws" not in kb["error"]["message"]
    assert next(r for r in out["results"] if r["arm"] == "context")["ok"] is True
