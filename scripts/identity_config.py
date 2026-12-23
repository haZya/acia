#!/usr/bin/env python3
"""Local identity configuration helpers for Phase 4 (identity-aware retrieval).

Real IAM Identity Center identity store ARNs, SSO profile names and ACL emails are
local-only: read them from environment variables or gitignored `config/local/` and
never print or commit them.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from common import PROJECT_ROOT, load_local_config, make_boto3_session, utc_now, write_json

IDENTITY_STATE_PATH = PROJECT_ROOT / "artifacts" / "identity-state.json"

IDENTITY_STORE_ARN_RE = re.compile(r"^arn:aws:identitystore::\d{12}:identitystore/d-[a-z0-9]+$")
USER_CONTEXT_MODES = (
    "API_INPUT_ONLY",
    "IDENTITY_ENHANCED_SESSION_ELSE_API_INPUT",
    "IDENTITY_ENHANCED_SESSION",
)
DEFAULT_KB_USER_CONTEXT_MODE = "IDENTITY_ENHANCED_SESSION_ELSE_API_INPUT"
_PLACEHOLDER_RE = re.compile(r"^<[A-Z0-9_]+>$")


def validate_identity_store_arn(arn: str) -> str:
    value = str(arn).strip()
    if not IDENTITY_STORE_ARN_RE.match(value):
        raise ValueError("identity store ARN must look like arn:aws:identitystore::<account>:identitystore/d-...")
    return value


def validate_user_context_mode(mode: str) -> str:
    value = str(mode).strip()
    if value not in USER_CONTEXT_MODES:
        raise ValueError(f"invalid userContextModeForRetrieval {value!r}; expected one of {USER_CONTEXT_MODES}")
    return value


def _configured_identity_store_arn() -> str | None:
    env = os.environ.get("ACIA_IDENTITY_STORE_ARN")
    if env and env.strip():
        return validate_identity_store_arn(env)
    local = load_local_config()
    for key in ("identity_store_arn", "trusted_identity_store_arn"):
        value = local.get(key)
        if isinstance(value, str) and value.strip() and not _PLACEHOLDER_RE.match(value.strip()):
            return validate_identity_store_arn(value)
    return None


def resolve_identity_store_arn(
    *,
    region: str = "us-east-1",
    profile: str | None = None,
    session: Any | None = None,
    offline: bool = False,
    required: bool = False,
) -> str | None:
    """Resolve the organization IAM Identity Center identity store ARN.

    Order: env ACIA_IDENTITY_STORE_ARN -> local config -> read-only
    sso-admin ListInstances discovery (uses the operator session; no mutations).
    The ARN value is never logged.
    """
    try:
        configured = _configured_identity_store_arn()
    except ValueError:
        if required:
            raise
        return None
    if configured:
        return configured
    if offline:
        if required:
            raise RuntimeError(
                "identity store ARN is not configured; set ACIA_IDENTITY_STORE_ARN or "
                "identity_store_arn in config/local/aciaconfig.yaml"
            )
        return None

    try:
        sess = session or make_boto3_session(region, profile)
        sso_admin = sess.client("sso-admin")
        instances = sso_admin.list_instances().get("Instances", []) or []
        active = [i for i in instances if i.get("Status") == "ACTIVE" and i.get("IdentityStoreArn")]
        if not active:
            raise RuntimeError(
                "no active IAM Identity Center instance with an identity store ARN found; "
                "set ACIA_IDENTITY_STORE_ARN or identity_store_arn in config/local/aciaconfig.yaml"
            )
        arn = validate_identity_store_arn(str(active[0]["IdentityStoreArn"]))
        return arn
    except Exception as exc:  # noqa: BLE001
        if required:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
            raise RuntimeError(
                f"could not resolve identity store ARN ({code}); set ACIA_IDENTITY_STORE_ARN "
                "or identity_store_arn in config/local/aciaconfig.yaml"
            ) from exc
        return None


def resolve_kb_user_context_mode(explicit: str | None = None) -> str:
    if explicit:
        return validate_user_context_mode(explicit)
    env = os.environ.get("ACIA_KB_USER_CONTEXT_MODE")
    if env and env.strip():
        return validate_user_context_mode(env)
    local = load_local_config()
    value = local.get("user_context_mode")
    if isinstance(value, str) and value.strip():
        return validate_user_context_mode(value)
    return DEFAULT_KB_USER_CONTEXT_MODE


def trusted_identity_sources(identity_store_arn: str | None) -> list[dict[str, str]]:
    if not identity_store_arn:
        return []
    return [{"identityStoreArn": validate_identity_store_arn(identity_store_arn)}]


def identity_sources_match(actual: Any, expected: list[dict[str, str]]) -> bool:
    def norm(items: Any) -> set[tuple[tuple[str, str], ...]]:
        out = set()
        for item in items or []:
            if not isinstance(item, dict):
                continue
            pairs = tuple(sorted((str(k), str(v)) for k, v in item.items() if v is not None))
            if pairs:
                out.add(pairs)
        return out

    return norm(actual) == norm(expected)


def load_acl_profiles(acl_path: Path | None = None) -> dict[str, str]:
    """Resolve optional per-role local AWS profile names for ACL tests.

    Sources: config/local/acl-users.yaml `profiles:` -> env ACIA_ANALYST_PROFILE /
    ACIA_LEAD_PROFILE -> config/local/aciaconfig.yaml `acl_profiles:`. Placeholder
    values like `<ANALYST_SSO_PROFILE>` are treated as unset.
    """
    out: dict[str, str] = {}
    path = Path(acl_path) if acl_path else PROJECT_ROOT / "config" / "local" / "acl-users.yaml"
    if path.exists():
        try:
            import yaml

            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            profiles = data.get("profiles") if isinstance(data, dict) else None
            if isinstance(profiles, dict):
                for role in ("analyst", "lead"):
                    value = profiles.get(role)
                    if isinstance(value, str) and value.strip() and not _PLACEHOLDER_RE.match(value.strip()):
                        out[role] = value.strip()
        except Exception:  # noqa: BLE001
            pass
    for role, env_name in (("analyst", "ACIA_ANALYST_PROFILE"), ("lead", "ACIA_LEAD_PROFILE")):
        if role not in out:
            value = os.environ.get(env_name)
            if value and value.strip():
                out[role] = value.strip()
    local = load_local_config()
    profiles = local.get("acl_profiles")
    if isinstance(profiles, dict):
        for role in ("analyst", "lead"):
            if role not in out:
                value = profiles.get(role)
                if isinstance(value, str) and value.strip() and not _PLACEHOLDER_RE.match(value.strip()):
                    out[role] = value.strip()
    return out


def load_identity_state(path: Path = IDENTITY_STATE_PATH) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_identity_state(state: dict[str, Any], path: Path = IDENTITY_STATE_PATH) -> Path:
    state["updated_at"] = utc_now()
    return write_json(Path(path), state)
