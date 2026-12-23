#!/usr/bin/env python3
"""Apply Managed Knowledge Base identity-aware retrieval settings (Phase 4).

CloudFormation's AWS::Bedrock::KnowledgeBase resource does not expose
`userContextModeForRetrieval` or `trustedIdentitySources` (verified in the
resource schema), so this idempotent script updates the existing Managed KB with
boto3 `bedrock-agent.UpdateKnowledgeBase`.

Default mode is a DRY RUN. Pass --apply only after explicit approval: the update
is a mutating AWS call. No emails/ARNs are printed; state stays untracked in
artifacts/identity-state.json.
"""
from __future__ import annotations

import argparse
import copy
import time
from pathlib import Path
from typing import Any, Callable

from aws_state import STACK_NAME, fetch_and_save_stack_outputs, require_outputs
from common import (
    make_boto3_session,
    redact_aws_text,
    resolve_aws_profile,
    utc_now,
)
from identity_config import (
    IDENTITY_STATE_PATH,
    identity_sources_match,
    load_identity_state,
    resolve_identity_store_arn,
    resolve_kb_user_context_mode,
    save_identity_state,
    trusted_identity_sources,
    validate_identity_store_arn,
    validate_user_context_mode,
)


def build_update_request(kb: dict[str, Any], *, mode: str, identity_store_arn: str) -> dict[str, Any]:
    """Build UpdateKnowledgeBase input from a GetKnowledgeBase response."""
    mode = validate_user_context_mode(mode)
    arn = validate_identity_store_arn(identity_store_arn)
    for field in ("name", "roleArn", "knowledgeBaseConfiguration"):
        if not kb.get(field):
            raise ValueError(f"knowledge base detail missing required field {field}")
    req: dict[str, Any] = {
        "knowledgeBaseId": kb["knowledgeBaseId"] if "knowledgeBaseId" in kb else kb.get("id"),
        "name": kb["name"],
        "roleArn": kb["roleArn"],
        "knowledgeBaseConfiguration": copy.deepcopy(kb["knowledgeBaseConfiguration"]),
        "userContextModeForRetrieval": mode,
        "trustedIdentitySources": trusted_identity_sources(arn),
    }
    if not req["knowledgeBaseId"]:
        raise ValueError("knowledge base detail missing knowledgeBaseId")
    if kb.get("description"):
        req["description"] = kb["description"]
    if kb.get("storageConfiguration"):
        req["storageConfiguration"] = copy.deepcopy(kb["storageConfiguration"])
    return req


def kb_identity_state(kb: dict[str, Any], *, mode: str, identity_store_arn: str) -> dict[str, bool]:
    expected = trusted_identity_sources(identity_store_arn)
    return {
        "mode_matches": kb.get("userContextModeForRetrieval") == validate_user_context_mode(mode),
        "trusted_sources_match": identity_sources_match(kb.get("trustedIdentitySources"), expected),
        "status_active": kb.get("status") == "ACTIVE",
    }


def wait_kb_active(
    client,
    kb_id: str,
    *,
    timeout: float = 300.0,
    interval: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        kb = client.get_knowledge_base(knowledgeBaseId=kb_id).get("knowledgeBase") or {}
        status = kb.get("status")
        if status == "ACTIVE":
            return kb
        if status in ("FAILED", "DELETE_UNSUCCESSFUL"):
            raise RuntimeError(f"knowledge base update failed (status={status})")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"knowledge base not ACTIVE after {timeout}s (last status {status})")
        sleep(interval)


def verify_kb_identity(
    client,
    kb_id: str,
    *,
    mode: str,
    identity_store_arn: str,
) -> dict[str, Any]:
    kb = client.get_knowledge_base(knowledgeBaseId=kb_id).get("knowledgeBase") or {}
    checks = kb_identity_state(kb, mode=mode, identity_store_arn=identity_store_arn)
    return {
        "knowledge_base_id_present": bool(kb_id),
        "user_context_mode": kb.get("userContextModeForRetrieval"),
        "expected_user_context_mode": validate_user_context_mode(mode),
        "trusted_identity_source_count": len(kb.get("trustedIdentitySources") or []),
        "checks": checks,
        "ok": all(checks.values()),
        "verified_at": utc_now(),
    }


def provision_kb_identity(
    client,
    kb_id: str,
    *,
    mode: str,
    identity_store_arn: str,
    apply: bool = False,
    state_path: Path = IDENTITY_STATE_PATH,
    sleep: Callable[[float], None] = time.sleep,
    poll_interval: float = 5.0,
    timeout: float = 300.0,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Update KB identity settings when needed; record sanitized state."""

    def say(msg: str) -> None:
        if log:
            log(redact_aws_text(msg))

    mode = validate_user_context_mode(mode)
    arn = validate_identity_store_arn(identity_store_arn)
    kb = client.get_knowledge_base(knowledgeBaseId=kb_id).get("knowledgeBase") or {}
    current = kb_identity_state(kb, mode=mode, identity_store_arn=arn)
    state = load_identity_state(state_path)
    state["region"] = state.get("region") or "us-east-1"
    state["kb_user_context_mode"] = mode
    state["identity_store_arn_present"] = True

    if current["mode_matches"] and current["trusted_sources_match"]:
        result = {
            "status": "UNCHANGED",
            "mode": mode,
            "trusted_identity_source_count": len(kb.get("trustedIdentitySources") or []),
            "recorded_at": utc_now(),
        }
        state["kb_identity"] = result
        save_identity_state(state, state_path)
        say(f"KB identity settings already match (mode={mode}, trusted sources={result['trusted_identity_source_count']})")
        return result

    if not apply:
        result = {
            "dry_run": True,
            "would_update": True,
            "mode": mode,
            "current_mode_matches": current["mode_matches"],
            "current_trusted_sources_match": current["trusted_sources_match"],
        }
        say(f"DRY RUN: would update KB userContextModeForRetrieval={mode} and one trusted identity source")
        return result

    request = build_update_request(kb, mode=mode, identity_store_arn=arn)
    client.update_knowledge_base(**request)
    updated = wait_kb_active(client, kb_id, timeout=timeout, interval=poll_interval, sleep=sleep)
    after = kb_identity_state(updated, mode=mode, identity_store_arn=arn)
    result = {
        "status": "UPDATED" if all(after.values()) else "UPDATED_PENDING",
        "mode": mode,
        "trusted_identity_source_count": len(updated.get("trustedIdentitySources") or []),
        "checks": after,
        "recorded_at": utc_now(),
    }
    state["kb_identity"] = result
    state["kb_identity_updated_at"] = utc_now()
    save_identity_state(state, state_path)
    say(
        f"KB identity update finished: status={result['status']} mode={mode} "
        f"trusted sources={result['trusted_identity_source_count']}"
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Apply/verify Managed KB identity-aware retrieval settings (Phase 4)")
    parser.add_argument("--apply", action="store_true", help="actually mutate AWS (default: dry run)")
    parser.add_argument("--stage", default="all", choices=["kb-identity", "verify", "all"])
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--mode", default=None, help="userContextModeForRetrieval (default: local config or IDENTITY_ENHANCED_SESSION_ELSE_API_INPUT)")
    parser.add_argument("--identity-store-arn", default=None, help="override identity store ARN (otherwise env/local config or read-only discovery)")
    parser.add_argument("--kb-id", default=None, help="override knowledge base id (default: artifacts/stack-outputs.json)")
    parser.add_argument("--state-path", default=str(IDENTITY_STATE_PATH))
    parser.add_argument("--poll-interval", type=float, default=5.0)
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--wait-seconds", type=float, default=0.0, help="optional settle wait after update for mode propagation")
    parser.add_argument("--optional", action="store_true", help="skip with a warning if no IAM Identity Center identity store is resolvable")
    args = parser.parse_args(argv)

    mode = resolve_kb_user_context_mode(args.mode)
    state_path = Path(args.state_path)

    if not args.apply:
        offline_arn = args.identity_store_arn or resolve_identity_store_arn(
            region=args.region, profile=args.profile, offline=True
        )
        print("identity_provision: DRY RUN - no AWS calls performed.")
        print(f"  stage={args.stage} mode={mode}")
        print(
            "  identity store ARN: "
            + ("configured (value hidden)" if offline_arn else "will be discovered read-only via sso-admin ListInstances at --apply")
        )
        print("  default action: UpdateKnowledgeBase(userContextModeForRetrieval, trustedIdentitySources=[identityStore]) and wait ACTIVE")
        if args.wait_seconds:
            print(f"  would wait {args.wait_seconds}s after update for identity-mode propagation")
        return 0

    resolved_profile = resolve_aws_profile(args.profile)
    if resolved_profile:
        import os

        os.environ["AWS_PROFILE"] = resolved_profile
    session = make_boto3_session(args.region, args.profile)
    bedrock_agent = session.client("bedrock-agent")

    kb_id = args.kb_id
    if not kb_id:
        outputs = fetch_and_save_stack_outputs(session, STACK_NAME)
        try:
            require_outputs(outputs, ("KnowledgeBaseId",))
        except KeyError as exc:
            print(f"identity_provision: {exc}")
            return 2
        kb_id = outputs.get("KnowledgeBaseId")
    if not kb_id:
        print("identity_provision: missing KnowledgeBaseId in stack outputs; deploy the stack or pass --kb-id")
        return 2

    identity_store_arn = args.identity_store_arn
    if identity_store_arn:
        identity_store_arn = validate_identity_store_arn(identity_store_arn)
    else:
        try:
            identity_store_arn = resolve_identity_store_arn(
                region=args.region, profile=args.profile, session=session, required=True
            )
        except RuntimeError:
            if args.optional:
                print("identity_provision: skipped (no IAM Identity Center identity store resolved; Phase 4 ACLs unavailable).")
                return 0
            raise

    rc = 0
    if args.stage in ("kb-identity", "all"):
        result = provision_kb_identity(
            bedrock_agent,
            kb_id,
            mode=mode,
            identity_store_arn=identity_store_arn,
            apply=True,
            state_path=state_path,
            poll_interval=args.poll_interval,
            timeout=args.timeout,
            log=print,
        )
        if result.get("status") not in ("UNCHANGED", "UPDATED", "UPDATED_PENDING"):
            rc = 1
        if args.wait_seconds > 0:
            print(f"Waiting {args.wait_seconds}s for KB identity-mode propagation...")
            time.sleep(args.wait_seconds)

    if args.stage in ("verify", "all"):
        verification = verify_kb_identity(
            bedrock_agent, kb_id, mode=mode, identity_store_arn=identity_store_arn
        )
        state = load_identity_state(state_path)
        state["kb_identity_verification"] = verification
        state["region"] = args.region
        save_identity_state(state, state_path)
        print(
            "KB identity verification: "
            f"ok={verification['ok']} mode={verification['user_context_mode']} "
            f"trusted_sources={verification['trusted_identity_source_count']} checks={verification['checks']}"
        )
        if not verification["ok"]:
            rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
