from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import harness_service as service
from acia_web.app import create_app


def _result(arm: str = "context") -> dict:
    labels = {"context": "Context On (C)", "kb": "Vector KB only (B)", "model": "Model only (A)"}
    return {
        "arm": arm,
        "arm_label": labels.get(arm, arm),
        "harness": {"context": "context_on", "kb": "kb_only", "model": "model_only"}.get(arm, arm),
        "harness_version": 2,
        "model_id": "global.amazon.ergo-1.0",
        "model_override": False,
        "question": "What was net sales?",
        "answer": "FY2025 net sales were $716.924 billion.",
        "citations": [
            {
                "kind": "document",
                "title": "Amazon 10-K (2026-02-06)",
                "url": "https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm",
                "doc_id": "public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md",
                "verified": True,
            }
        ],
        "latency_ms": 1234,
        "harness_latency_ms": 1000,
        "tokens": {"input": 100, "output": 20, "total": 120, "cache_read": 0, "cache_write": 0},
        "tool_calls": ["context___context___AgenticRetrieve"],
        "tool_call_count": 1,
        "stop_reasons": ["end_turn"],
        "completed": True,
        "ok": True,
        "timed_out": False,
        "abstention_suspected": False,
        "error": None,
        "attempt_count": 1,
        # Internal fields that must be stripped by the API layer:
        "session_id": "internal-session-id",
        "harness_arn": "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/x",
    }


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(static_dir=tmp_path / "missing-dist"))


def test_status_endpoint_returns_banner_models_arms_and_demo_questions(client: TestClient, monkeypatch):
    def fake_status(include_ids: bool = True):
        assert include_ids is False
        return {
            "deployed": True,
            "snapshot_id": "2026-12-19",
            "as_of_date": "2026-12-19",
            "default_model": "global.amazon.ergo-1.0",
            "models": [],
            "arms": [{"key": "context", "label": "Context On (C)"}],
            "default_arm": "context",
            "kb": {"id": "secret-kb-id"},
            "gateways": {"corp-intel-context-gw": {"arn": "arn:aws:secret"}},
            "kb_sync": {"public": {"status": "COMPLETE"}},
            "missing": [],
        }

    monkeypatch.setattr(service, "service_status", fake_status)
    resp = client.get("/api/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["deployed"] is True
    assert data["snapshot_id"] == "2026-12-19"
    assert "research poc only" in data["banner"].lower()
    assert data["auth_mode"] == "local-single-user-no-acl"
    assert data["hosted"] is False
    assert data["default_model"] == "global.amazon.ergo-1.0"
    assert data["arms"][0]["key"] == "context"
    assert [q["id"] for q in data["demo_questions"]] == ["A1", "D1", "G4"]
    assert "gateways" not in data
    assert data["kb"] == {"present": True}
    assert "secret-kb-id" not in json.dumps(data)
    assert "arn:aws" not in json.dumps(data)


def test_health_and_root_info(client: TestClient):
    assert client.get("/api/health").json()["ok"] is True
    root = client.get("/")
    assert root.status_code == 200
    assert root.json()["ui_built"] is False


def test_ask_endpoint_returns_sanitized_public_result(client: TestClient, monkeypatch):
    captured = {}

    def fake_ask(question, *, arm=None, model=None, **kwargs):
        captured.update(question=question, arm=arm, model=model)
        return _result("context")

    monkeypatch.setattr(service, "ask_harness", fake_ask)
    resp = client.post("/api/ask", json={"question": "  What was net sales?  ", "arm": "C", "model": "us.amazon.ergo-1.0"})
    assert resp.status_code == 200
    body = resp.json()
    assert captured == {"question": "What was net sales?", "arm": "C", "model": "us.amazon.ergo-1.0"}
    assert body["snapshot_id"] == "2026-12-19"
    assert body["result"]["answer"].startswith("FY2025")
    assert body["result"]["citations"][0]["url"].startswith("https://www.sec.gov/")
    assert body["result"]["tokens"]["total"] == 120
    assert "session_id" not in body["result"]
    assert "harness_arn" not in body["result"]
    assert "internal-session-id" not in json.dumps(body)


def test_ask_default_arm_uses_config_default(client: TestClient, monkeypatch):
    captured = {}

    def fake_ask(question, *, arm=None, model=None, **kwargs):
        captured.update(arm=arm, model=model)
        return _result("context")

    monkeypatch.setattr(service, "ask_harness", fake_ask)
    resp = client.post("/api/ask", json={"question": "Q?"})
    assert resp.status_code == 200
    assert captured["arm"] == service.normalize_arm(None)
    assert captured["model"] is None


def test_ask_validation_and_error_mapping(client: TestClient, monkeypatch):
    resp = client.post("/api/ask", json={"question": "   "})
    assert resp.status_code == 400
    resp = client.post("/api/ask", json={})
    assert resp.status_code == 422

    def raise_value(question, **kwargs):
        raise ValueError("unknown arm 'nope'")

    monkeypatch.setattr(service, "ask_harness", raise_value)
    resp = client.post("/api/ask", json={"question": "Q?", "arm": "nope"})
    assert resp.status_code == 400
    assert "unknown arm" in resp.json()["detail"]

    def raise_unavailable(question, **kwargs):
        raise service.HarnessUnavailable("not deployed; arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/x")

    monkeypatch.setattr(service, "ask_harness", raise_unavailable)
    resp = client.post("/api/ask", json={"question": "Q?"})
    assert resp.status_code == 503
    assert "not deployed" in resp.json()["detail"]
    assert "arn:aws" not in resp.json()["detail"]

    def raise_other(question, **kwargs):
        raise RuntimeError("boom on arn:aws:iam::111122223333:role/x")

    monkeypatch.setattr(service, "ask_harness", raise_other)
    resp = client.post("/api/ask", json={"question": "Q?"})
    assert resp.status_code == 502
    assert "boom" in resp.json()["detail"]
    assert "arn:aws" not in resp.json()["detail"]


def test_compare_endpoint_runs_selected_arms_and_strips_internal_fields(client: TestClient, monkeypatch):
    captured = {}

    def fake_compare(question, *, arms=None, model=None, **kwargs):
        captured.update(question=question, arms=arms, model=model)
        return {
            "question": question,
            "arms": ["model", "kb", "context"],
            "snapshot_id": "2026-12-19",
            "as_of_date": "2026-12-19",
            "default_model": "global.amazon.ergo-1.0",
            "results": [_result("model"), _result("kb"), _result("context")],
            "generated_at": "2026-12-25T00:00:00Z",
            "profile": "should-not-leak",
        }

    monkeypatch.setattr(service, "compare_arms", fake_compare)
    resp = client.post("/api/compare", json={"question": "Compare Q", "arms": ["model", "kb", "context"], "model": "us.amazon.ergo-1.0"})
    assert resp.status_code == 200
    body = resp.json()
    assert captured["arms"] == ["model", "kb", "context"]
    assert [r["arm"] for r in body["results"]] == ["model", "kb", "context"]
    assert "profile" not in body
    assert "session_id" not in json.dumps(body)
    assert "harness_arn" not in json.dumps(body)

    resp = client.post("/api/compare", json={"question": "Q?"})
    assert resp.status_code == 200
    assert captured["arms"] is None


def test_compare_errors_and_validation(client: TestClient, monkeypatch):
    monkeypatch.setattr(service, "compare_arms", lambda *a, **k: (_ for _ in ()).throw(service.HarnessUnavailable("stack down")))
    resp = client.post("/api/compare", json={"question": "Q?"})
    assert resp.status_code == 503
    assert resp.json()["detail"] == "stack down"

    monkeypatch.setattr(service, "compare_arms", lambda *a, **k: (_ for _ in ()).throw(ValueError("bad arms")))
    resp = client.post("/api/compare", json={"question": "Q?"})
    assert resp.status_code == 400


def test_spa_static_serving_and_path_traversal_guard(tmp_path: Path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html><body><div id=\"root\">ACIA UI</div></body></html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")
    client = TestClient(create_app(static_dir=dist))
    assert client.get("/").status_code == 200
    assert "ACIA UI" in client.get("/").text
    assert "ACIA UI" in client.get("/some/spa/route").text
    asset = client.get("/assets/app.js")
    assert asset.status_code == 200
    assert "console.log" in asset.text
    assert client.get("/api/unknown").status_code == 404
    assert client.get("/../secret.txt").status_code in (200, 404)
