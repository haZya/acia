from __future__ import annotations

import json

from typer.testing import CliRunner

import corp_intel.cli as cli
import harness_service as service

runner = CliRunner()


def _result(arm: str = "context", **overrides):
    base = {
        "arm": arm,
        "arm_label": {"context": "Context On (C)", "kb": "Vector KB only (B)", "model": "Model only (A)"}.get(arm, arm),
        "harness": {"context": "context_on", "kb": "kb_only", "model": "model_only"}.get(arm, arm),
        "model_id": "global.amazon.ergo-1.0",
        "model_override": False,
        "question": "What was net sales?",
        "answer": "FY2025 net sales were $716.924 billion.",
        "citations": [{"kind": "document", "title": "Amazon 10-K", "url": "https://www.sec.gov/x", "verified": True}],
        "latency_ms": 2100,
        "harness_latency_ms": 2000,
        "tokens": {"input": 100, "output": 20, "total": 120, "cache_read": 0, "cache_write": 0},
        "tool_calls": ["context___context___ExecuteSql"],
        "tool_call_count": 1,
        "stop_reasons": ["end_turn"],
        "completed": True,
        "ok": True,
        "timed_out": False,
        "abstention_suspected": False,
        "error": None,
        "attempt_count": 1,
    }
    base.update(overrides)
    return base


def test_help_lists_commands():
    result = runner.invoke(cli.app, ["--help"])
    assert result.exit_code == 0
    for word in ("ask", "compare", "status", "ui", "demo", "eval", "snapshot"):
        assert word in result.output


def test_ask_human_and_json(monkeypatch):
    captured = {}

    def fake_ask(question, *, arm=None, model=None, region=None, profile=None, max_attempts=2, root=None):
        captured.update(question=question, arm=arm, model=model, profile=profile, max_attempts=max_attempts)
        return _result("kb", arm_label="Vector KB only (B)", model_id=model or "global.amazon.ergo-1.0")

    monkeypatch.setattr(service, "ask_response", lambda *a, **k: {"question": "Q?", "snapshot_id": "2026-12-19", "as_of_date": "2026-12-19", "result": fake_ask(*a, **k), "generated_at": "2026-12-25T00:00:00Z"})
    human = runner.invoke(cli.app, ["ask", "What was net sales?", "--arm", "kb", "--model", "us.amazon.ergo-1.0"])
    assert human.exit_code == 0, human.output
    assert "Arm: Vector KB only (B)" in human.output
    assert "FY2025 net sales were $716.924 billion." in human.output
    assert "Sources (1):" in human.output
    assert "https://www.sec.gov/x" in human.output
    assert captured["arm"] == "kb"
    assert captured["model"] == "us.amazon.ergo-1.0"

    js = runner.invoke(cli.app, ["ask", "Q?", "--json"])
    assert js.exit_code == 0, js.output
    payload = json.loads(js.output)
    assert payload["snapshot_id"] == "2026-12-19"
    assert payload["result"]["arm"] == "kb"


def test_ask_error_status_codes(monkeypatch):
    def unavailable(*a, **k):
        raise service.HarnessUnavailable("harnesses not deployed")

    monkeypatch.setattr(service, "ask_response", unavailable)
    result = runner.invoke(cli.app, ["ask", "Q?"])
    assert result.exit_code == 3
    assert "harnesses not deployed" in result.output
    js = runner.invoke(cli.app, ["ask", "Q?", "--json"])
    assert js.exit_code == 3
    assert json.loads(js.output)["error"]["code"] == "harness_unavailable"

    def bad_input(*a, **k):
        raise ValueError("unknown arm")

    monkeypatch.setattr(service, "ask_response", bad_input)
    result = runner.invoke(cli.app, ["ask", "Q?", "--arm", "nope"])
    assert result.exit_code == 2
    assert "unknown arm" in result.output


def test_ask_failed_result_exits_nonzero(monkeypatch):
    monkeypatch.setattr(
        service,
        "ask_response",
        lambda *a, **k: {
            "question": "Q?",
            "snapshot_id": "2026-12-19",
            "result": _result(ok=False, completed=False, answer="", error={"type": "Timeout", "message": "stop reasons: timeout_exceeded"}),
        },
    )
    result = runner.invoke(cli.app, ["ask", "Q?"])
    assert result.exit_code == 1
    assert "Status: failed" in result.output
    assert "Timeout" in result.output


def test_compare_columns_and_stacked(monkeypatch):
    results = [_result("model", arm_label="Model only (A)"), _result("kb", arm_label="Vector KB only (B)"), _result("context")]
    response = {
        "question": "Compare Q",
        "arms": ["model", "kb", "context"],
        "snapshot_id": "2026-12-19",
        "as_of_date": "2026-12-19",
        "default_model": "global.amazon.ergo-1.0",
        "results": results,
        "generated_at": "2026-12-25T00:00:00Z",
    }
    captured = {}

    def fake_compare(question, *, arms=None, model=None, **kwargs):
        captured.update(question=question, arms=arms, model=model)
        return response

    monkeypatch.setattr(service, "compare_arms", fake_compare)
    columns = runner.invoke(cli.app, ["compare", "Compare Q", "--layout", "columns"])
    assert columns.exit_code == 0, columns.output
    for label in ("Model only (A)", "Vector KB only (B)", "Context On (C)"):
        assert label in columns.output
    assert "Side-by-side" not in columns.output  # terminal output, not UI heading
    assert "|" in columns.output
    assert captured["arms"] == "all"

    stacked = runner.invoke(cli.app, ["compare", "Compare Q", "--layout", "stacked", "--json"])
    assert stacked.exit_code == 0, stacked.output
    payload = json.loads(stacked.output)
    assert [r["arm"] for r in payload["results"]] == ["model", "kb", "context"]

    bad = runner.invoke(cli.app, ["compare", "Compare Q", "--layout", "bogus"])
    assert bad.exit_code == 2


def test_status_command(monkeypatch):
    monkeypatch.setattr(
        service,
        "service_status",
        lambda include_ids=True: {
            "deployed": True,
            "snapshot_id": "2026-12-19",
            "as_of_date": "2026-12-19",
            "region": "us-east-1",
            "default_model": "global.amazon.ergo-1.0",
            "missing": [],
            "stack": {"name": "corp-intel-poc-data", "status": "CREATE_COMPLETE", "output_keys": ["KnowledgeBaseId"]},
            "kb": {"id": "KB123"},
            "kb_sync": {"public": {"status": "COMPLETE", "indexed_documents": 106, "expected_documents": 106, "failed_documents": 0}},
            "agent_context": {"id": "ac-1", "status": "ACTIVE"},
            "harnesses": {"context_on": {"status": "READY", "version": 2, "arn": "arn:aws:example"}},
            "gateways": {"corp-intel-context-gw": {"status": "READY", "targets": ["context"], "arn": "arn:aws:example"}},
            "policy_engines": {"context_policy": {"status": "ACTIVE", "policies": ["P"]}},
            "arms": [{"key": "context", "label": "Context On (C)", "harness": "context_on", "harness_ready": True, "default": True}],
            "models": [{"id": "global.amazon.ergo-1.0", "routing": "global-cross-region", "default": True}],
        },
    )
    result = runner.invoke(cli.app, ["status"])
    assert result.exit_code == 0, result.output
    assert "deployed: True" in result.output
    assert "default model: global.amazon.ergo-1.0" in result.output
    assert "kb sync public: status=COMPLETE indexed=106" in result.output
    js = runner.invoke(cli.app, ["status", "--json"])
    assert js.exit_code == 0
    assert json.loads(js.output)["deployed"] is True


def test_eval_wrappers_dry_run_and_confirmation(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "_script_main", lambda name, argv: calls.append((name, argv)) or 0)
    result = runner.invoke(cli.app, ["eval", "run", "--arms", "model,kb", "--cqs", "A1", "--run-id", "demo"])
    assert result.exit_code == 0, result.output
    name, argv = calls[-1]
    assert name == "run_eval"
    assert "--dry-run" in argv and "--apply" not in argv
    assert argv[argv.index("--arms") + 1] == "model,kb"
    assert argv[argv.index("--cqs") + 1] == "A1"

    result = runner.invoke(cli.app, ["eval", "run", "--apply", "--yes", "--run-id", "demo2"])
    assert result.exit_code == 0, result.output
    assert calls[-1][1][0:1] == ["--arms"]
    assert "--apply" in calls[-1][1] and "--dry-run" not in calls[-1][1]

    result = runner.invoke(cli.app, ["eval", "score", "--run-id", "r1"])
    assert result.exit_code == 0 and calls[-1] == ("score_runs", ["--run-id", "r1"])
    result = runner.invoke(cli.app, ["eval", "report", "--run-id", "r1"])
    assert result.exit_code == 0 and calls[-1] == ("report", ["--run-id", "r1"])

    result = runner.invoke(cli.app, ["eval", "agentcore", "--run-id", "r1"])
    assert result.exit_code == 0
    assert calls[-1][0] == "run_agentcore_eval" and "--apply" not in calls[-1][1]
    result = runner.invoke(cli.app, ["eval", "agentcore", "--run-id", "r1", "--apply", "--yes"])
    assert result.exit_code == 0
    assert "--apply" in calls[-1][1]


def test_eval_paid_confirmation_aborts_when_declined(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "_script_main", lambda name, argv: calls.append((name, argv)) or 0)
    result = runner.invoke(cli.app, ["eval", "run", "--apply"], input="n\n")
    assert result.exit_code != 0
    assert calls == []


def test_snapshot_wrappers(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "_script_main", lambda name, argv: calls.append((name, argv)) or 0)
    assert runner.invoke(cli.app, ["snapshot", "plan"]).exit_code == 0
    assert calls[-1] == ("plan_snapshot", [])
    assert runner.invoke(cli.app, ["snapshot", "fetch", "--metadata-only"]).exit_code == 0
    assert calls[-1] == ("fetch_sec", ["--metadata-only"])
    assert runner.invoke(cli.app, ["snapshot", "fetch"]).exit_code == 0
    assert calls[-2:] == [("fetch_sec", []), ("fetch_press", [])]
    calls.clear()
    assert runner.invoke(cli.app, ["snapshot", "build"]).exit_code == 0
    assert [c[0] for c in calls] == ["build_structured", "build_kb_docs", "validate_data", "build_ground_truth"]
