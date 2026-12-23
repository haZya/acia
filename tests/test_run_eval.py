from __future__ import annotations

import json
from pathlib import Path

from botocore.exceptions import ReadTimeoutError

import run_eval


def test_parse_arms_aliases():
    arms_cfg = {"arms": {"model": {}, "kb": {}, "context": {}}}
    assert run_eval.parse_arms("all", arms_cfg) == ["model", "kb", "context"]
    assert run_eval.parse_arms("A,C", arms_cfg) == ["model", "context"]
    assert run_eval.parse_arms("kb-only,context_on", arms_cfg) == ["kb", "context"]
    try:
        run_eval.parse_arms("nope", arms_cfg)
        raise AssertionError("expected KeyError")
    except KeyError:
        pass


def test_run_path_repeat_naming(tmp_path: Path):
    assert run_eval.run_path(tmp_path, "context", "A1", 1) == tmp_path / "context" / "A1.json"
    assert run_eval.run_path(tmp_path, "context", "A1", 2) == tmp_path / "context" / "A1__r2.json"


def test_parse_stream_captures_text_tools_metadata_and_errors():
    events = [
        {"messageStart": {"role": "assistant"}},
        {"contentBlockStart": {"contentBlockIndex": 0, "start": {"toolUse": {"name": "kb___Retrieve", "toolUseId": "t1", "serverName": None}}}},
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"toolUse": {"input": '{"retrievalQuery":'}}}},
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"toolUse": {"input": '{"text":"net sales"}}'}}}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"contentBlockStart": {"contentBlockIndex": 1, "start": {"toolResult": {"toolUseId": "t1", "status": "success", "content": [{"text": "passage"}]}}}},
        {"contentBlockDelta": {"contentBlockIndex": 2, "delta": {"text": "FY2025 net sales were $716.924 billion. "}}},
        {"contentBlockDelta": {"contentBlockIndex": 2, "delta": {"text": "Source: financial_facts."}}},
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": {"inputTokens": 10, "outputTokens": 20, "totalTokens": 30, "cacheReadInputTokens": 5, "cacheWriteInputTokens": 7}, "metrics": {"latencyMs": 100}}},
        {"metadata": {"usage": {"inputTokens": 2, "outputTokens": 4, "totalTokens": 6, "cacheReadInputTokens": 1, "cacheWriteInputTokens": 3}, "metrics": {"latencyMs": 50}}},
    ]
    parsed = run_eval._parse_stream(iter(events), 0.0)
    assert parsed["completed"] is True
    assert parsed["timed_out"] is False
    assert parsed["text"] == "FY2025 net sales were $716.924 billion. Source: financial_facts."
    assert len(parsed["tool_calls"]) == 1
    call = parsed["tool_calls"][0]
    assert call["name"] == "kb___Retrieve"
    assert call["input"] == {"retrievalQuery": {"text": "net sales"}}
    assert parsed["usage"] == {
        "input_tokens": 12,
        "output_tokens": 24,
        "total_tokens": 36,
        "cache_read_input_tokens": 6,
        "cache_write_input_tokens": 10,
    }
    assert parsed["harness_latency_ms"] == 150
    assert parsed["stop_reasons"] == ["end_turn"]
    assert parsed["event_counts"]["metadata"] == 2
    assert len(parsed["tool_results"]) == 1


def test_parse_stream_marks_timeout_and_runtime_error_not_completed():
    timeout = run_eval._parse_stream(
        iter([{"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "partial"}}}, {"messageStop": {"stopReason": "timeout_exceeded"}}]),
        0.0,
    )
    assert timeout["timed_out"] is True
    assert timeout["completed"] is False
    err = run_eval._parse_stream(iter([{"runtimeClientError": {"message": "boom"}}]), 0.0)
    assert err["completed"] is False
    assert err["runtime_errors"][0]["kind"] == "runtimeClientError"


def test_retryable_classification():
    assert run_eval._is_retryable(ReadTimeoutError(endpoint_url="https://example.com"))
    assert not run_eval._is_retryable(ValueError("nope"))
    assert run_eval._stream_error_retryable(
        {"runtime_errors": [{"kind": "runtimeClientError", "detail": "serviceUnavailableException: Bedrock is unable to process your request."}]}
    )
    assert not run_eval._stream_error_retryable({"runtime_errors": [{"kind": "runtimeClientError", "detail": "validation failed"}]})


def test_dry_run_does_not_require_aws_state(capsys):
    rc = run_eval.main(["--dry-run", "--arms", "all", "--cqs", "core", "--run-id", "dryrun-test"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "invocations=36" in out
    assert "A1" in out
