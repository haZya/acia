"""Unit tests for Phase 4 KB identity settings (no live AWS)."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from identity_config import (
    DEFAULT_KB_USER_CONTEXT_MODE,
    identity_sources_match,
    load_acl_profiles,
    resolve_identity_store_arn,
    resolve_kb_user_context_mode,
    trusted_identity_sources,
    validate_identity_store_arn,
    validate_user_context_mode,
)
from identity_provision import (
    build_update_request,
    kb_identity_state,
    provision_kb_identity,
    verify_kb_identity,
)

ARN = "arn:aws:identitystore::111122223333:identitystore/d-example123"
REGION = "us-east-1"


def _kb(**kw: Any) -> dict[str, Any]:
    base = {
        "knowledgeBaseId": "KB12345678",
        "name": "corp-intel-poc-kb",
        "description": "test kb",
        "roleArn": "arn:aws:iam::111122223333:role/corp-intel-poc-kb-role",
        "status": "ACTIVE",
        "knowledgeBaseConfiguration": {
            "type": "MANAGED",
            "managedKnowledgeBaseConfiguration": {"embeddingModelType": "MANAGED"},
        },
        "userContextModeForRetrieval": "API_INPUT_ONLY",
    }
    base.update(kw)
    return base


class FakeBedrockAgent:
    def __init__(self, kb: dict[str, Any]):
        self.kb = copy.deepcopy(kb)
        self.updates: list[dict[str, Any]] = []

    def get_knowledge_base(self, knowledgeBaseId: str):
        assert knowledgeBaseId == self.kb["knowledgeBaseId"]
        return {"knowledgeBase": copy.deepcopy(self.kb)}

    def update_knowledge_base(self, **kw: Any):
        self.updates.append(copy.deepcopy(kw))
        for key in ("name", "description", "roleArn", "knowledgeBaseConfiguration", "storageConfiguration", "userContextModeForRetrieval", "trustedIdentitySources"):
            if key in kw:
                self.kb[key] = copy.deepcopy(kw[key])
        return {"knowledgeBase": copy.deepcopy(self.kb)}


def test_validate_identity_store_and_mode():
    assert validate_identity_store_arn(ARN) == ARN
    with pytest.raises(ValueError):
        validate_identity_store_arn("arn:aws:iam::111122223333:role/x")
    assert validate_user_context_mode("IDENTITY_ENHANCED_SESSION") == "IDENTITY_ENHANCED_SESSION"
    with pytest.raises(ValueError):
        validate_user_context_mode("SOMETHING_ELSE")
    assert trusted_identity_sources(ARN) == [{"identityStoreArn": ARN}]
    assert trusted_identity_sources(None) == []
    assert identity_sources_match([{"identityStoreArn": ARN}], trusted_identity_sources(ARN))
    assert identity_sources_match([], [])


def test_resolve_identity_store_arn_from_env_and_discovery(monkeypatch):
    monkeypatch.setenv("ACIA_IDENTITY_STORE_ARN", ARN)
    assert resolve_identity_store_arn(offline=True) == ARN
    monkeypatch.delenv("ACIA_IDENTITY_STORE_ARN")

    class FakeSso:
        def list_instances(self):
            return {
                "Instances": [
                    {"Status": "INACTIVE", "IdentityStoreArn": "arn:aws:identitystore::111122223333:identitystore/d-other"},
                    {"Status": "ACTIVE", "IdentityStoreArn": ARN},
                ]
            }

    class FakeSession:
        def client(self, name: str):
            assert name == "sso-admin"
            return FakeSso()

    assert resolve_identity_store_arn(session=FakeSession(), required=True) == ARN
    # offline without env/local value returns None (or raises when required)
    assert resolve_identity_store_arn(offline=True) is None
    with pytest.raises(RuntimeError):
        resolve_identity_store_arn(offline=True, required=True)


def test_resolve_kb_user_context_mode(monkeypatch):
    monkeypatch.delenv("ACIA_KB_USER_CONTEXT_MODE", raising=False)
    assert resolve_kb_user_context_mode() == DEFAULT_KB_USER_CONTEXT_MODE
    assert resolve_kb_user_context_mode("IDENTITY_ENHANCED_SESSION") == "IDENTITY_ENHANCED_SESSION"
    monkeypatch.setenv("ACIA_KB_USER_CONTEXT_MODE", "API_INPUT_ONLY")
    assert resolve_kb_user_context_mode() == "API_INPUT_ONLY"


def test_load_acl_profiles_ignores_placeholders(tmp_path: Path):
    local = tmp_path / "acl-users.yaml"
    local.write_text(
        'roles:\n  analyst: "analyst@example.com"\n  lead: "ir-lead@example.com"\n'
        'profiles:\n  analyst: "<ANALYST_SSO_PROFILE>"\n  lead: "lead-profile"\n',
        encoding="utf-8",
    )
    profiles = load_acl_profiles(local)
    assert profiles == {"lead": "lead-profile"}


def test_build_update_request_uses_current_kb_fields():
    kb = _kb()
    req = build_update_request(kb, mode="IDENTITY_ENHANCED_SESSION_ELSE_API_INPUT", identity_store_arn=ARN)
    assert req["knowledgeBaseId"] == "KB12345678"
    assert req["name"] == kb["name"]
    assert req["roleArn"] == kb["roleArn"]
    assert req["knowledgeBaseConfiguration"] == kb["knowledgeBaseConfiguration"]
    assert req["userContextModeForRetrieval"] == "IDENTITY_ENHANCED_SESSION_ELSE_API_INPUT"
    assert req["trustedIdentitySources"] == [{"identityStoreArn": ARN}]
    assert "storageConfiguration" not in req


def test_provision_kb_identity_dry_run_unchanged_and_update(tmp_path: Path):
    mode = "IDENTITY_ENHANCED_SESSION_ELSE_API_INPUT"
    client = FakeBedrockAgent(_kb())
    state_path = tmp_path / "identity-state.json"

    dry = provision_kb_identity(
        client, "KB12345678", mode=mode, identity_store_arn=ARN, apply=False, state_path=state_path, sleep=lambda _: None
    )
    assert dry["dry_run"] is True and dry["would_update"] is True
    assert client.updates == []
    assert not state_path.exists()

    # Simulate update then second run is idempotent.
    client.kb["status"] = "UPDATING"
    # First get returns UPDATING only if we fake it; make get return ACTIVE right after update.
    real_get = client.get_knowledge_base

    def get_kb(knowledgeBaseId: str):
        return real_get(knowledgeBaseId)

    client.get_knowledge_base = get_kb  # type: ignore[method-assign]
    # Ensure pre-update read sees ACTIVE; make it ACTIVE initially instead.
    client.kb["status"] = "ACTIVE"
    updated = provision_kb_identity(
        client, "KB12345678", mode=mode, identity_store_arn=ARN, apply=True, state_path=state_path, sleep=lambda _: None
    )
    assert updated["status"] == "UPDATED"
    assert len(client.updates) == 1
    assert client.kb["userContextModeForRetrieval"] == mode
    assert client.kb["trustedIdentitySources"] == [{"identityStoreArn": ARN}]
    assert json.loads(state_path.read_text(encoding="utf-8"))["kb_identity"]["status"] == "UPDATED"

    again = provision_kb_identity(
        client, "KB12345678", mode=mode, identity_store_arn=ARN, apply=True, state_path=state_path, sleep=lambda _: None
    )
    assert again["status"] == "UNCHANGED"
    assert len(client.updates) == 1

    verification = verify_kb_identity(client, "KB12345678", mode=mode, identity_store_arn=ARN)
    assert verification["ok"] is True
    assert all(verification["checks"].values())


def test_kb_identity_state_detects_mismatch():
    kb_ok = _kb(
        userContextModeForRetrieval="IDENTITY_ENHANCED_SESSION",
        trustedIdentitySources=[{"identityStoreArn": ARN}],
    )
    assert all(kb_identity_state(kb_ok, mode="IDENTITY_ENHANCED_SESSION", identity_store_arn=ARN).values())
    kb_bad = _kb(userContextModeForRetrieval="API_INPUT_ONLY", trustedIdentitySources=[])
    checks = kb_identity_state(kb_bad, mode="IDENTITY_ENHANCED_SESSION", identity_store_arn=ARN)
    assert checks["mode_matches"] is False and checks["trusted_sources_match"] is False
    assert checks["status_active"] is True
