"""Unit tests for Phase 4 Gateway policy provisioning (no live AWS)."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from policy_provision import (
    POLICY_MANIFEST_PATH,
    build_gateway_mode_update,
    delete_policies,
    load_policy_manifest,
    provision_policies,
    render_policy_statement,
    set_gateway_mode,
    validate_gateway_arn,
)

REGION = "us-east-1"
ACCOUNT = "111122223333"
GATEWAY_ARN = f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:gateway/corpintelassistant-default-corp-intel-context-gw-example123"
ENGINE_ID = "context_policy-abc1234567"


class FakeControl:
    def __init__(self):
        self.policies: dict[str, dict[str, Any]] = {}
        self.created: list[dict[str, Any]] = []
        self.updated: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.gateway_mode = "LOG_ONLY"
        self.gateway_updates: list[dict[str, Any]] = []
        self._counter = 0

    def list_policies(self, policyEngineId: str, **kw: Any):
        assert policyEngineId == ENGINE_ID
        return {"policies": [copy.deepcopy(p) for p in self.policies.values()]}

    def get_policy(self, policyEngineId: str, policyId: str):
        assert policyEngineId == ENGINE_ID
        p = self.policies[policyId]
        if p.pop("_activate_on_get", False):
            p["status"] = "ACTIVE"
        return copy.deepcopy(p)

    def create_policy(self, **kw: Any):
        self.created.append(copy.deepcopy(kw))
        self._counter += 1
        pid = f"{kw['name']}-id{self._counter}"
        self.policies[pid] = {
            "policyId": pid,
            "policyEngineId": ENGINE_ID,
            "name": kw["name"],
            "description": kw.get("description", ""),
            "status": "CREATING",
            "enforcementMode": kw.get("enforcementMode", "ACTIVE"),
            "definition": kw["definition"],
        }
        # Transition on next get.
        self.policies[pid]["_activate_on_get"] = True
        return {"policyId": pid, "status": "CREATING"}

    def update_policy(self, **kw: Any):
        self.updated.append(copy.deepcopy(kw))
        p = self.policies[kw["policyId"]]
        description = kw.get("description", p.get("description", ""))
        if isinstance(description, dict):
            description = description.get("optionalValue", "")
        p["description"] = description
        p["definition"] = kw.get("definition", p.get("definition"))
        p["enforcementMode"] = kw.get("enforcementMode", p.get("enforcementMode"))
        p["status"] = "UPDATING"
        p["_activate_on_get"] = True
        return {"policyId": p["policyId"], "status": "UPDATING"}

    def delete_policy(self, policyEngineId: str, policyId: str):
        assert policyEngineId == ENGINE_ID
        self.deleted.append(self.policies[policyId]["name"])
        del self.policies[policyId]
        return {}

    def get_gateway(self, gatewayIdentifier: str):
        return {
            "gatewayIdentifier": gatewayIdentifier,
            "name": "CorpIntelAssistant-default-corp-intel-context-gw",
            "roleArn": f"arn:aws:iam::{ACCOUNT}:role/gateway-role",
            "authorizerType": "AWS_IAM",
            "protocolType": "MCP",
            "protocolConfiguration": {"mcp": {}},
            "status": "READY",
            "policyEngineConfiguration": {
                "arn": f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:policy-engine/{ENGINE_ID}",
                "mode": self.gateway_mode,
            },
        }

    def update_gateway(self, **kw: Any):
        self.gateway_updates.append(copy.deepcopy(kw))
        if "policyEngineConfiguration" in kw:
            self.gateway_mode = kw["policyEngineConfiguration"]["mode"]
        return {"gatewayId": kw["gatewayIdentifier"], "status": "UPDATING"}


def test_policy_manifest_files_match_and_use_placeholder():
    manifest = load_policy_manifest(POLICY_MANIFEST_PATH)
    assert manifest["policy_engine"] == "context_policy"
    assert manifest["gateway"] == "corp-intel-context-gw"
    names = [p["name"] for p in manifest["policies"]]
    assert names == ["ContextRetrievalAllowlist", "ContextAdminForbid"]
    for spec in manifest["policies"]:
        assert "<CONTEXT_GATEWAY_ARN>" in spec["template"]
        cmd = spec["template"]
        assert "AgentCore::IamEntity" in cmd
        assert "AgentCore::Gateway" in cmd
        assert "context___context___" in cmd
    # Allowlist policy permits the four retrieval tools; forbid policy names admin/curation tools.
    allow = next(p for p in manifest["policies"] if p["name"] == "ContextRetrievalAllowlist")["template"]
    forbid = next(p for p in manifest["policies"] if p["name"] == "ContextAdminForbid")["template"]
    for tool in ("AgenticRetrieve", "SearchAgentContext", "TraverseAgentContext", "ExecuteSql"):
        assert f'context___context___{tool}"' in allow
    for tool in ("CreateChangeSet", "AcceptCurationProposal", "ListAgentContexts"):
        assert f'context___context___{tool}"' in forbid
    assert "AcceptCurationProposal" not in allow


def test_render_policy_statement_and_validation():
    template = (POLICY_MANIFEST_PATH.parent / "context_retrieval_allowlist.cedar").read_text(encoding="utf-8")
    rendered = render_policy_statement(template, GATEWAY_ARN)
    assert GATEWAY_ARN in rendered and "<CONTEXT_GATEWAY_ARN>" not in rendered
    with pytest.raises(ValueError):
        render_policy_statement("permit(principal, action, resource);", GATEWAY_ARN)
    with pytest.raises(ValueError):
        validate_gateway_arn("<CONTEXT_GATEWAY_ARN>")
    with pytest.raises(ValueError):
        render_policy_statement(template + " // <CONTEXT_GATEWAY_ARN>", GATEWAY_ARN)


def test_provision_policies_dry_run_create_update_unchanged_and_delete():
    manifest = load_policy_manifest(POLICY_MANIFEST_PATH)
    control = FakeControl()

    dry = provision_policies(control, ENGINE_ID, GATEWAY_ARN, manifest, apply=False, sleep=lambda _: None)
    assert dry["dry_run"] is True and dry["ok"] is True
    assert {r["action"] for r in dry["results"]} == {"would_create"}
    assert control.created == []

    created = provision_policies(control, ENGINE_ID, GATEWAY_ARN, manifest, apply=True, sleep=lambda _: None)
    assert created["ok"] is True
    assert {r["action"] for r in created["results"]} == {"CREATED"}
    assert len(control.created) == 2
    assert all(c["validationMode"] == "IGNORE_ALL_FINDINGS" for c in control.created)
    assert all(c["enforcementMode"] == "ACTIVE" for c in control.created)
    assert all(GATEWAY_ARN in c["definition"]["policy"]["statement"] for c in control.created)

    again = provision_policies(control, ENGINE_ID, GATEWAY_ARN, manifest, apply=True, sleep=lambda _: None)
    assert {r["action"] for r in again["results"]} == {"UNCHANGED"}
    assert len(control.created) == 2 and control.updated == []

    # Change desired statement -> one update.
    manifest2 = copy.deepcopy(manifest)
    manifest2["policies"][0]["template"] += "\n// changed"
    changed = provision_policies(control, ENGINE_ID, GATEWAY_ARN, manifest2, apply=True, sleep=lambda _: None)
    actions = {r["name"]: r["action"] for r in changed["results"]}
    assert actions == {"ContextRetrievalAllowlist": "UPDATED", "ContextAdminForbid": "UNCHANGED"}
    assert len(control.updated) == 1
    assert isinstance(control.updated[0]["description"], dict)
    assert changed["ok"] is True
    changed_again = provision_policies(control, ENGINE_ID, GATEWAY_ARN, manifest2, apply=True, sleep=lambda _: None)
    assert {r["action"] for r in changed_again["results"]} == {"UNCHANGED"}
    assert len(control.updated) == 1

    deleted = delete_policies(control, ENGINE_ID, names=["ContextRetrievalAllowlist"], apply=True)
    assert deleted["ok"] is True and deleted["results"][0]["action"] == "DELETED"
    assert control.deleted == ["ContextRetrievalAllowlist"]


def test_set_gateway_mode_updates_and_preserves_fields():
    control = FakeControl()
    control.gateway_mode = "LOG_ONLY"
    dry = set_gateway_mode(control, "gw-id", "ENFORCE", apply=False, sleep=lambda _: None)
    assert dry["action"] == "would_update" and dry["previous_mode"] == "LOG_ONLY"
    assert control.gateway_updates == []

    res = set_gateway_mode(control, "gw-id", "ENFORCE", apply=True, sleep=lambda _: None)
    assert res["action"] == "UPDATED" and res["mode"] == "ENFORCE"
    sent = control.gateway_updates[-1]
    assert sent["gatewayIdentifier"] == "gw-id"
    assert sent["name"] == "CorpIntelAssistant-default-corp-intel-context-gw"
    assert sent["authorizerType"] == "AWS_IAM"
    assert sent["policyEngineConfiguration"]["mode"] == "ENFORCE"
    assert sent["protocolType"] == "MCP"
    assert "roleArn" in sent

    again = set_gateway_mode(control, "gw-id", "ENFORCE", apply=True, sleep=lambda _: None)
    assert again["action"] == "UNCHANGED"
    assert len(control.gateway_updates) == 1


def test_build_gateway_mode_update_requires_policy_engine():
    detail = {
        "gatewayId": "gw-id",
        "name": "gw",
        "roleArn": f"arn:aws:iam::{ACCOUNT}:role/r",
        "authorizerType": "AWS_IAM",
    }
    with pytest.raises(ValueError):
        build_gateway_mode_update(detail, "ENFORCE")
    with pytest.raises(ValueError):
        build_gateway_mode_update({**detail, "policyEngineConfiguration": {"arn": "x"}}, "BAD")
    built = build_gateway_mode_update(
        {**detail, "policyEngineConfiguration": {"arn": "arn:example", "mode": "LOG_ONLY"}},
        "ENFORCE",
    )
    assert built["gatewayIdentifier"] == "gw-id"
    assert built["policyEngineConfiguration"]["mode"] == "ENFORCE"
