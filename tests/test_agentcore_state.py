from __future__ import annotations

import json
from pathlib import Path

from agentcore_state import (
    _list_all,
    ensure_agentcore_target_file,
    harness_runtime_info,
    physical_gateway_name,
    physical_harness_name,
    physical_policy_engine_name,
    resolve_acia_inputs,
)


def test_list_all_forwards_kwargs_and_paginates():
    calls = []

    def fn(**kw):
        calls.append(kw)
        if "nextToken" not in kw:
            return {"items": [{"n": 1}], "nextToken": "page2"}
        return {"items": [{"n": 2}]}

    assert _list_all(fn, "items", maxResults=100) == [{"n": 1}, {"n": 2}]
    assert calls == [{"maxResults": 100}, {"maxResults": 100, "nextToken": "page2"}]


class _FakeSts:
    def get_caller_identity(self):
        return {"Account": "111122223333", "Arn": "arn:aws:sts::111122223333:assumed-role/test/session"}


class _FakeSession:
    def client(self, name):
        assert name == "sts"
        return _FakeSts()


def test_physical_names_match_cdk_length_constraints():
    assert physical_gateway_name("corp-intel-context-gw") == "CorpIntelAssistant-default-corp-intel-context-gw"
    assert len(physical_gateway_name("corp-intel-context-gw")) <= 48
    assert len(physical_gateway_name("corp-intel-kb-gw")) <= 48
    assert physical_harness_name("context_on") == "CorpIntelAssistant_default_context_on"
    for name in ("model_only", "kb_only", "context_on"):
        assert len(physical_harness_name(name)) <= 40
    assert physical_policy_engine_name("context_policy") == "CorpIntelAssistant_default_context_policy"
    assert len(physical_policy_engine_name("context_policy")) <= 48


def test_harness_runtime_info_builds_log_group_and_service_name():
    detail = {
        "environment": {
            "agentCoreRuntimeEnvironment": {
                "agentRuntimeId": "harness_CorpIntelAssistant_default_model_only-abc123",
                "agentRuntimeName": "CorpIntelAssistant_default_model_only-abc123",
                "agentRuntimeArn": "arn:aws:bedrock-agentcore:us-east-1:111122223333:runtime/x",
            }
        }
    }
    info = harness_runtime_info(detail)
    assert info["runtime_id"] == "harness_CorpIntelAssistant_default_model_only-abc123"
    assert info["log_group"] == "/aws/bedrock-agentcore/runtimes/harness_CorpIntelAssistant_default_model_only-abc123-DEFAULT"
    assert info["service_name"] == "CorpIntelAssistant_default_model_only-abc123.DEFAULT"
    assert harness_runtime_info({})["log_group"] is None


def test_ensure_agentcore_target_file_writes_gitignored_target(tmp_path: Path):
    path = tmp_path / "aws-targets.json"
    target = ensure_agentcore_target_file(session=_FakeSession(), region="us-east-1", path=path)
    assert target == {"name": "default", "account": "111122223333", "region": "us-east-1"}
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == [target]


def test_resolve_acia_inputs_requires_artifacts(tmp_path: Path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "sources.yaml").write_text('snapshot_id: "2026-12-19"\nas_of_date: "2026-12-19"\nregion: "us-east-1"\n', encoding="utf-8")
    (tmp_path / "config" / "models.yaml").write_text('default_model: "global.amazon.ergo-1.0"\n', encoding="utf-8")
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "artifacts" / "stack-outputs.json").write_text(json.dumps({"outputs": {"KnowledgeBaseId": "ABCDEFGHIJ"}}), encoding="utf-8")
    (tmp_path / "artifacts" / "context-state.json").write_text(
        json.dumps({"agent_context": {"id": "ac-0123456789abcdef0123456789abcdef", "arn": "arn:aws:context:us-east-1:111122223333:agent-context/ac-x"}}),
        encoding="utf-8",
    )
    # load_config uses the real project config dir; pass explicit values through files and verify resolution.
    inputs = resolve_acia_inputs(tmp_path)
    assert inputs["kb_id"] == "ABCDEFGHIJ"
    assert inputs["agent_context_id"] == "ac-0123456789abcdef0123456789abcdef"
    assert inputs["snapshot_id"] == "2026-12-19"
    assert inputs["region"] == "us-east-1"
