from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
ASSISTANT = ROOT / "assistant"
AGENTCORE_JSON = ASSISTANT / "agentcore" / "agentcore.json"


def _load_yaml(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_agentcore_project_config_has_required_resources():
    spec = json.loads(AGENTCORE_JSON.read_text(encoding="utf-8"))
    assert spec["name"] == "CorpIntelAssistant"
    assert spec["version"] == 2
    assert spec["managedBy"] == "CDK"
    assert {h["name"] for h in spec["harnesses"]} == {"model_only", "kb_only", "context_on"}
    gateways = {g["name"]: g for g in spec["agentCoreGateways"]}
    assert set(gateways) == {"corp-intel-kb-gw", "corp-intel-context-gw"}
    for gw in gateways.values():
        assert gw["protocolType"] == "MCP"
        assert gw["authorizerType"] == "AWS_IAM"
        assert gw["enableSemanticSearch"] is False

    kb_target = gateways["corp-intel-kb-gw"]["targets"][0]
    assert kb_target["name"] == "kb"
    assert kb_target["targetType"] == "connector"
    assert kb_target["connectorId"] == "bedrock-knowledge-bases"
    configs = {c["name"]: c for c in kb_target["configurations"]}
    assert set(configs) == {"Retrieve", "AgenticRetrieveStream"}
    assert configs["Retrieve"]["parameterValues"]["knowledgeBaseId"] == "ACIAKBID00"
    agentic = configs["AgenticRetrieveStream"]["parameterValues"]
    assert agentic["retrievers"][0]["configuration"]["knowledgeBase"]["knowledgeBaseId"] == "ACIAKBID00"
    assert agentic["agenticRetrieveConfiguration"]["foundationModelType"] == "MANAGED"
    assert agentic["agenticRetrieveConfiguration"]["rerankingModelType"] == "MANAGED"

    ctx_target = gateways["corp-intel-context-gw"]["targets"][0]
    assert ctx_target["name"] == "context"
    assert ctx_target["targetType"] == "mcpServer"
    assert ctx_target["endpoint"] == "https://context-mcp.us-east-1.api.aws/mcp"
    assert ctx_target["outboundAuth"] == {
        "type": "GATEWAY_IAM_ROLE",
        "service": "context-mcp",
        "region": "us-east-1",
    }
    # Phase 4: policy engine attached to the Context gateway, policies provisioned
    # after deploy with the deployed gateway ARN (statement lives in policies/*.cedar).
    assert gateways["corp-intel-context-gw"]["policyEngineConfiguration"] == {
        "policyEngineName": "context_policy",
        "mode": "ENFORCE",
    }
    assert "policyEngineConfiguration" not in gateways["corp-intel-kb-gw"]
    engines = {e["name"]: e for e in spec["policyEngines"]}
    assert set(engines) == {"context_policy"}
    assert engines["context_policy"]["policies"] == []
    manifest_path = ASSISTANT / "policies" / "policies.yaml"
    manifest = _load_yaml(manifest_path)
    assert manifest["policy_engine"] == "context_policy"
    assert manifest["gateway"] == "corp-intel-context-gw"
    assert [p["name"] for p in manifest["policies"]] == ["ContextRetrievalAllowlist", "ContextAdminForbid"]
    for item in manifest["policies"]:
        text = (ASSISTANT / "policies" / item["file"]).read_text(encoding="utf-8")
        assert "<CONTEXT_GATEWAY_ARN>" in text
        assert "arn:aws:bedrock-agentcore:" not in text


def test_harness_configs_are_least_privilege_and_shared_limits():
    expected = {
        "model_only": {"allowed_tools": ["@none"], "tools": []},
        "kb_only": {
            "allowed_tools": ["@kb/kb___Retrieve", "@kb/kb___AgenticRetrieveStream"],
            "tool_name": "kb",
        },
        "context_on": {
            "allowed_tools": [
                "@context/context___context___AgenticRetrieve",
                "@context/context___context___SearchAgentContext",
                "@context/context___context___ExecuteSql",
            ],
            "tool_name": "context",
        },
    }
    for harness, exp in expected.items():
        path = ASSISTANT / "app" / harness / "harness.yaml"
        data = _load_yaml(path)
        assert data["name"] == harness
        assert data["model"]["bedrockModelConfig"]["modelId"] == "global.amazon.ergo-1.0"
        assert data["maxIterations"] == 12
        assert data["maxTokens"] == 8192
        assert data["timeoutSeconds"] == 300
        env = data["environment"]["agentCoreRuntimeEnvironment"]
        assert env["lifecycleConfiguration"]["idleRuntimeSessionTimeout"] == 300
        assert env["lifecycleConfiguration"]["maxLifetime"] == 3600
        assert data["memory"] == {"disabled": {}}
        assert data["skills"] == []
        assert data["allowedTools"] == exp["allowed_tools"]
        for selector in data["allowedTools"]:
            assert len(selector) <= 64
            assert selector not in ("*", "@builtin")
            for builtin in ("shell", "read", "write", "edit", "browser", "code_interpreter", "subagent"):
                assert builtin not in selector.lower()
        if exp.get("tools") == []:
            assert data["tools"] == []
        else:
            tools = data["tools"]
            assert len(tools) == 1
            tool = tools[0]
            assert tool["type"] == "agentcore_gateway"
            assert tool["name"] == exp["tool_name"]
            assert tool["config"]["agentCoreGateway"]["outboundAuth"] == {"awsIam": {}}
            # Committed gateway ARNs must use an example account only.
            arn = tool["config"]["agentCoreGateway"]["gatewayArn"]
            assert "111122223333" in arn
            assert not re.search(r"arn:aws:[^:]+:[^:]+:(?!111122223333)\d{12}:", arn)


def test_prompts_share_skeleton_and_keep_runtime_ids_as_placeholders():
    prompts = {name: (ASSISTANT / "prompts" / f"{name}.md").read_text(encoding="utf-8") for name in ("base", "kb", "context")}
    for text in prompts.values():
        assert "Do not provide investment advice" in text
        assert "Cite the supporting source" in text
        assert "not available in the snapshot" in text
        assert "<SNAPSHOT_ID>" in text
        assert "<AS_OF_DATE>" in text
        assert "synthetic" not in text.lower()
    assert "no tools are available" in prompts["base"].lower()
    assert "kb___Retrieve" in prompts["kb"] and "kb___AgenticRetrieveStream" in prompts["kb"]
    assert "agentContextId" in prompts["context"]
    assert "<AGENT_CONTEXT_ID>" in prompts["context"]
    assert "context___context___ExecuteSql" in prompts["context"]
    assert "context___context___AgenticRetrieve" in prompts["context"]
    # No literal real Agent Context ID (ac- + 32 hex) in committed prompts.
    for text in prompts.values():
        assert not re.search(r"\bac-[0-9a-f]{32}\b", text)


def test_arms_config_matches_harnesses_and_allowed_tools():
    arms = _load_yaml(ROOT / "config" / "arms.yaml")
    assert set(arms["arms"]) == {"model", "kb", "context"}
    assert arms["default_arm"] == "context"
    for arm_key, arm in arms["arms"].items():
        harness = arm["harness"]
        data = _load_yaml(ASSISTANT / "app" / harness / "harness.yaml")
        assert data["name"] == harness
        assert arm["allowed_tools"] == data["allowedTools"]
        assert (ROOT / arm["prompt_file"]).exists()


def test_cdk_stack_wires_dynamic_runtime_values():
    bin_ts = (ASSISTANT / "agentcore" / "cdk" / "bin" / "cdk.ts").read_text(encoding="utf-8")
    stack_ts = (ASSISTANT / "agentcore" / "cdk" / "lib" / "cdk-stack.ts").read_text(encoding="utf-8")
    assert "ACIAKBID00" in bin_ts
    assert "stack-outputs.json" in bin_ts and "context-state.json" in bin_ts
    assert "ACIA_AGENT_CONTEXT_ID" in bin_ts and "ACIA_KB_ID" in bin_ts
    assert "prompts/base.md" in bin_ts and "prompts/context.md" in bin_ts
    assert "agentContextId" in bin_ts
    assert "ACIA_POLICY_MODE" in bin_ts
    assert "context:AgenticRetrieve" in stack_ts and "context:ExecuteSql" in stack_ts
    assert "addPropertyOverride('Tools'" in stack_ts
    assert "corp-intel-context-gw" in stack_ts and "corp-intel-kb-gw" in stack_ts
    assert "CfnHarness" in stack_ts
    # Tracked config must not contain real account IDs or ARNs (examples only).
    for text in (bin_ts, stack_ts, AGENTCORE_JSON.read_text(encoding="utf-8")):
        for match in re.finditer(r"(?<![0-9A-Za-z])(\d{12})(?![0-9A-Za-z])", text):
            assert match.group(1) in {"111122223333", "123456789012", "012345678901", "210987654321"}
