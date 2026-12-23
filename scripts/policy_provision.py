#!/usr/bin/env python3
"""Provision ACIA Gateway policy engine policies and enforcement mode (Phase 4).

Why this is a script instead of inline CDK policies: AgentCore Policy requires each
policy statement to name a specific gateway ARN, and a policy resource that refers
to a gateway in the same CloudFormation stack creates a dependency cycle. The
documented workflow is to deploy the gateway/engine first, then create policies
referencing the deployed gateway ARN. Policy files stay commit-safe with a
<CONTEXT_GATEWAY_ARN> placeholder; the real ARN is read from local untracked
artifacts/agentcore-state.json and only substituted at apply time.

Default mode is a DRY RUN. Pass --apply only after explicit approval (mutating
AgentCore Policy/Control calls). Never prints real gateway ARNs/account IDs.
"""
from __future__ import annotations

import argparse
import re
import time
from pathlib import Path
from typing import Any, Callable

from agentcore_state import (
    AGENTCORE_STATE_PATH,
    load_agentcore_state,
    physical_policy_engine_name,
    physical_gateway_name,
)
from common import (
    PROJECT_ROOT,
    load_yaml,
    make_boto3_session,
    redact_aws_text,
    resolve_aws_profile,
    utc_now,
    write_json,
)

POLICY_DIR = PROJECT_ROOT / "assistant" / "policies"
POLICY_MANIFEST_PATH = POLICY_DIR / "policies.yaml"
PHASE4_ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase4"
GATEWAY_PLACEHOLDER = "<CONTEXT_GATEWAY_ARN>"
_GATEWAY_ARN_RE = re.compile(r"^arn:aws:bedrock-agentcore:[a-z0-9-]+:\d{12}:gateway/[a-z0-9-]+$")
_MODES = ("LOG_ONLY", "ENFORCE")
_VALIDATION_MODES = ("FAIL_ON_ANY_FINDINGS", "IGNORE_ALL_FINDINGS")
_POLICY_MODES = ("ACTIVE", "LOG_ONLY")


def load_policy_manifest(path: Path = POLICY_MANIFEST_PATH) -> dict[str, Any]:
    data = load_yaml(Path(path))
    if not isinstance(data, dict):
        raise ValueError(f"invalid policy manifest {path}")
    engine = data.get("policy_engine")
    gateway = data.get("gateway")
    if not isinstance(engine, str) or not engine:
        raise ValueError("policy manifest missing policy_engine")
    if not isinstance(gateway, str) or not gateway:
        raise ValueError("policy manifest missing gateway")
    policies = data.get("policies")
    if not isinstance(policies, list) or not policies:
        raise ValueError("policy manifest missing policies")
    base_dir = Path(path).parent
    seen: set[str] = set()
    out = []
    for item in policies:
        if not isinstance(item, dict):
            raise ValueError("policy manifest entry must be a mapping")
        name = item.get("name")
        file = item.get("file")
        if not isinstance(name, str) or not re.match(r"^[A-Za-z][A-Za-z0-9_]{0,47}$", name):
            raise ValueError(f"invalid policy name: {name!r}")
        if name in seen:
            raise ValueError(f"duplicate policy name: {name}")
        seen.add(name)
        if not isinstance(file, str) or not file:
            raise ValueError(f"policy {name} missing file")
        policy_path = (base_dir / file).resolve()
        if not policy_path.exists():
            raise FileNotFoundError(f"policy file for {name} not found: {file}")
        validation_mode = str(item.get("validation_mode", "FAIL_ON_ANY_FINDINGS"))
        enforcement_mode = str(item.get("enforcement_mode", "ACTIVE"))
        if validation_mode not in _VALIDATION_MODES:
            raise ValueError(f"policy {name} invalid validation_mode {validation_mode}")
        if enforcement_mode not in _POLICY_MODES:
            raise ValueError(f"policy {name} invalid enforcement_mode {enforcement_mode}")
        out.append(
            {
                "name": name,
                "description": str(item.get("description", ""))[:4096],
                "file": str(policy_path),
                "template": policy_path.read_text(encoding="utf-8").strip(),
                "validation_mode": validation_mode,
                "enforcement_mode": enforcement_mode,
            }
        )
    return {"policy_engine": engine, "gateway": gateway, "policies": out}


def validate_gateway_arn(gateway_arn: str) -> str:
    value = str(gateway_arn).strip()
    if not _GATEWAY_ARN_RE.match(value):
        raise ValueError("gateway ARN must look like arn:aws:bedrock-agentcore:<region>:<account>:gateway/<id>")
    return value


def render_policy_statement(template: str, gateway_arn: str) -> str:
    arn = validate_gateway_arn(gateway_arn)
    count = template.count(GATEWAY_PLACEHOLDER)
    if count != 1:
        raise ValueError(f"policy template must contain exactly one {GATEWAY_PLACEHOLDER} placeholder (found {count})")
    rendered = template.replace(GATEWAY_PLACEHOLDER, arn)
    if len(rendered) > 10000:
        raise ValueError("rendered policy statement exceeds 10,000 characters")
    return rendered


def _list_all(fn, key: str, **kwargs: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    token = None
    while True:
        kw = dict(kwargs)
        if token:
            kw["nextToken"] = token
        resp = fn(**kw)
        items.extend(resp.get(key, []) or [])
        token = resp.get("nextToken")
        if not token:
            return items


def find_policy_engine(control, logical_name: str, *, project_name: str, target_name: str) -> dict[str, Any]:
    physical = physical_policy_engine_name(logical_name, project_name, target_name)
    engines = _list_all(control.list_policy_engines, "policyEngines", maxResults=100)
    for item in engines:
        if item.get("name") == physical:
            detail = control.get_policy_engine(policyEngineId=item["policyEngineId"])
            return {
                "id": detail.get("policyEngineId") or item["policyEngineId"],
                "arn": detail.get("policyEngineArn") or item.get("policyEngineArn"),
                "name": detail.get("name") or physical,
                "status": detail.get("status"),
            }
    raise RuntimeError(f"policy engine {physical} not found; deploy the AgentCore project first")


def find_gateway(control, logical_name: str, *, project_name: str, target_name: str) -> dict[str, Any]:
    physical = physical_gateway_name(logical_name, project_name, target_name)
    gateways = _list_all(control.list_gateways, "items", maxResults=100)
    for item in gateways:
        if item.get("name") == physical or item.get("gatewayName") == physical:
            detail = control.get_gateway(gatewayIdentifier=item["gatewayId"])
            return {
                "id": detail.get("gatewayId") or item["gatewayId"],
                "arn": detail.get("gatewayArn") or item.get("gatewayArn"),
                "name": detail.get("name") or physical,
                "status": detail.get("status"),
                "authorizer_type": detail.get("authorizerType"),
                "policy_engine_configuration": detail.get("policyEngineConfiguration"),
                "detail": detail,
            }
    raise RuntimeError(f"gateway {physical} not found; deploy the AgentCore project first")


def _existing_statement(policy: dict[str, Any]) -> str:
    definition = policy.get("definition") or {}
    for key in ("policy", "cedar"):
        sub = definition.get(key)
        if isinstance(sub, dict) and isinstance(sub.get("statement"), str):
            return sub["statement"]
    return ""


def policy_matches(existing: dict[str, Any], desired: dict[str, Any], rendered_statement: str) -> bool:
    return (
        existing.get("status") == "ACTIVE"
        and existing.get("enforcementMode", "ACTIVE") == desired["enforcement_mode"]
        and _existing_statement(existing).strip() == rendered_statement.strip()
        and (desired.get("description") or "") == (existing.get("description") or "")
    )


def wait_policy_active(
    control,
    engine_id: str,
    policy_id: str,
    *,
    timeout: float = 180.0,
    interval: float = 4.0,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        policy = control.get_policy(policyEngineId=engine_id, policyId=policy_id)
        status = policy.get("status")
        if status == "ACTIVE":
            return policy
        if status in ("CREATE_FAILED", "UPDATE_FAILED", "FAILED"):
            reasons = policy.get("statusReasons") or []
            reason_text = redact_aws_text("; ".join(str(r) for r in reasons)[:800])
            raise RuntimeError(f"policy {policy.get('name')} {status}: {reason_text}")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"policy {policy.get('name')} not ACTIVE after {timeout}s (last status {status})")
        sleep(interval)


def provision_policies(
    control,
    engine_id: str,
    gateway_arn: str,
    manifest: dict[str, Any],
    *,
    apply: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    poll_interval: float = 4.0,
    timeout: float = 180.0,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    def say(msg: str) -> None:
        if log:
            log(redact_aws_text(msg))

    desired_list = []
    for spec in manifest["policies"]:
        rendered = render_policy_statement(spec["template"], gateway_arn)
        desired_list.append({**spec, "statement": rendered})

    existing = _list_all(control.list_policies, "policies", policyEngineId=engine_id, maxResults=100)
    by_name = {p.get("name"): p for p in existing}
    results: list[dict[str, Any]] = []
    ok = True

    for desired in desired_list:
        name = desired["name"]
        existing_policy = by_name.get(name)
        if existing_policy is not None:
            # ListPolicies may omit definition/status reasons; use GetPolicy for an exact comparison.
            details = control.get_policy(policyEngineId=engine_id, policyId=existing_policy["policyId"]) if apply else existing_policy
            if existing_policy is not None and "definition" not in details and apply:
                details = {**existing_policy, **details}
            if policy_matches(details, desired, desired["statement"]):
                results.append({"name": name, "action": "UNCHANGED", "status": "ACTIVE", "enforcement_mode": desired["enforcement_mode"]})
                say(f"policy {name}: unchanged")
                continue
            if not apply:
                results.append({"name": name, "action": "would_update", "enforcement_mode": desired["enforcement_mode"]})
                say(f"DRY RUN policy {name}: would update")
                continue
            try:
                control.update_policy(
                    policyEngineId=engine_id,
                    policyId=existing_policy["policyId"],
                    description={"optionalValue": desired["description"]},
                    definition={"policy": {"statement": desired["statement"]}},
                    validationMode=desired["validation_mode"],
                    enforcementMode=desired["enforcement_mode"],
                )
                details = wait_policy_active(
                    control, engine_id, existing_policy["policyId"], timeout=timeout, interval=poll_interval, sleep=sleep
                )
                results.append(
                    {
                        "name": name,
                        "action": "UPDATED",
                        "status": details.get("status"),
                        "enforcement_mode": details.get("enforcementMode"),
                    }
                )
                say(f"policy {name}: updated ({details.get('status')}, mode={details.get('enforcementMode')})")
            except Exception as exc:  # noqa: BLE001
                ok = False
                results.append({"name": name, "action": "UPDATE_FAILED", "error": redact_aws_text(str(exc))[:500]})
                say(f"policy {name}: UPDATE FAILED: {redact_aws_text(str(exc))[:300]}")
            continue

        if not apply:
            results.append({"name": name, "action": "would_create", "enforcement_mode": desired["enforcement_mode"]})
            say(f"DRY RUN policy {name}: would create")
            continue
        try:
            resp = control.create_policy(
                policyEngineId=engine_id,
                name=name,
                description=desired["description"],
                definition={"policy": {"statement": desired["statement"]}},
                validationMode=desired["validation_mode"],
                enforcementMode=desired["enforcement_mode"],
            )
            policy_id = resp["policyId"]
            details = wait_policy_active(
                control, engine_id, policy_id, timeout=timeout, interval=poll_interval, sleep=sleep
            )
            results.append(
                {
                    "name": name,
                    "action": "CREATED",
                    "status": details.get("status"),
                    "enforcement_mode": details.get("enforcementMode"),
                }
            )
            say(f"policy {name}: created ({details.get('status')}, mode={details.get('enforcementMode')})")
        except Exception as exc:  # noqa: BLE001
            ok = False
            results.append({"name": name, "action": "CREATE_FAILED", "error": redact_aws_text(str(exc))[:500]})
            say(f"policy {name}: CREATE FAILED: {redact_aws_text(str(exc))[:300]}")

    return {
        "at": utc_now(),
        "policy_count": len(desired_list),
        "results": results,
        "ok": ok,
        "dry_run": not apply,
    }


def delete_policies(
    control,
    engine_id: str,
    *,
    names: list[str] | None = None,
    apply: bool = False,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    def say(msg: str) -> None:
        if log:
            log(redact_aws_text(msg))

    existing = _list_all(control.list_policies, "policies", policyEngineId=engine_id, maxResults=100)
    targets = [p for p in existing if names is None or p.get("name") in set(names)]
    results = []
    for policy in targets:
        name = policy.get("name")
        if not apply:
            results.append({"name": name, "action": "would_delete"})
            say(f"DRY RUN policy {name}: would delete")
            continue
        try:
            control.delete_policy(policyEngineId=engine_id, policyId=policy["policyId"])
            results.append({"name": name, "action": "DELETED"})
            say(f"policy {name}: deleted")
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
            if code in ("ResourceNotFoundException", "NotFoundException"):
                results.append({"name": name, "action": "ALREADY_ABSENT"})
            else:
                results.append({"name": name, "action": "DELETE_FAILED", "error": redact_aws_text(str(exc))[:400]})
                say(f"policy {name}: DELETE FAILED: {redact_aws_text(str(exc))[:300]}")
    return {"at": utc_now(), "results": results, "ok": all(r["action"] != "DELETE_FAILED" for r in results), "dry_run": not apply}


_GATEWAY_UPDATE_FIELDS = (
    "description",
    "protocolType",
    "protocolConfiguration",
    "authorizerType",
    "authorizerConfiguration",
    "kmsKeyArn",
    "customTransformConfiguration",
    "interceptorConfigurations",
    "exceptionLevel",
    "wafConfiguration",
    "domainOverride",
    "workloadIdentityTemplateArn",
)


def build_gateway_mode_update(detail: dict[str, Any], mode: str) -> dict[str, Any]:
    if mode not in _MODES:
        raise ValueError(f"invalid policy engine mode {mode!r}")
    gateway_identifier = detail.get("gatewayIdentifier") or detail.get("gatewayId")
    if not gateway_identifier:
        raise ValueError("gateway detail missing required field gatewayIdentifier/gatewayId")
    for field in ("name", "roleArn", "authorizerType"):
        if not detail.get(field):
            raise ValueError(f"gateway detail missing required field {field}")
    policy_cfg = dict(detail.get("policyEngineConfiguration") or {})
    if not policy_cfg.get("arn"):
        raise ValueError("gateway has no attached policy engine ARN")
    kwargs: dict[str, Any] = {
        "gatewayIdentifier": gateway_identifier,
        "name": detail["name"],
        "roleArn": detail["roleArn"],
        "authorizerType": detail["authorizerType"],
        "policyEngineConfiguration": {"arn": policy_cfg["arn"], "mode": mode},
    }
    for field in _GATEWAY_UPDATE_FIELDS:
        if field in detail and detail[field] is not None and field not in ("authorizerType",):
            kwargs[field] = detail[field]
    return kwargs


def set_gateway_mode(
    control,
    gateway_id: str,
    mode: str,
    *,
    apply: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    poll_interval: float = 4.0,
    timeout: float = 180.0,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    def say(msg: str) -> None:
        if log:
            log(redact_aws_text(msg))

    if mode not in _MODES:
        raise ValueError(f"invalid mode {mode!r}")
    detail = control.get_gateway(gatewayIdentifier=gateway_id)
    current = (detail.get("policyEngineConfiguration") or {}).get("mode")
    if current == mode and detail.get("status") in ("READY", "ACTIVE"):
        return {"action": "UNCHANGED", "mode": mode, "status": detail.get("status"), "dry_run": not apply}
    if not apply:
        return {"action": "would_update", "previous_mode": current, "mode": mode, "dry_run": True}
    kwargs = build_gateway_mode_update(detail, mode)
    control.update_gateway(**kwargs)
    deadline = time.monotonic() + timeout
    while True:
        latest = control.get_gateway(gatewayIdentifier=gateway_id)
        status = latest.get("status")
        if status in ("READY", "ACTIVE"):
            configured = (latest.get("policyEngineConfiguration") or {}).get("mode")
            if configured != mode:
                raise RuntimeError(f"gateway policy engine mode is {configured}, expected {mode}")
            say(f"gateway policy engine mode set to {mode}")
            return {"action": "UPDATED", "previous_mode": current, "mode": mode, "status": status, "dry_run": False}
        if status == "FAILED":
            raise RuntimeError("gateway update failed while setting policy engine mode")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"gateway not READY after {timeout}s (last status {status})")
        sleep(poll_interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provision ACIA Gateway policy engine policies/mode (Phase 4)")
    parser.add_argument("--apply", action="store_true", help="actually mutate AgentCore Policy (default: dry run)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--manifest", default=str(POLICY_MANIFEST_PATH))
    parser.add_argument("--state-path", default=str(AGENTCORE_STATE_PATH))
    parser.add_argument("--gateway-mode", choices=list(_MODES), default=None, help="ensure the gateway policy engine mode")
    parser.add_argument("--skip-provision", action="store_true", help="do not create/update policies")
    parser.add_argument("--delete", action="store_true", help="delete policies from the engine (for teardown/cleanup)")
    parser.add_argument("--only-managed", action="store_true", help="with --delete: delete only policies named in the manifest")
    parser.add_argument("--poll-interval", type=float, default=4.0)
    parser.add_argument("--timeout", type=float, default=180.0)
    args = parser.parse_args(argv)

    manifest = load_policy_manifest(Path(args.manifest))
    names = [p["name"] for p in manifest["policies"]]

    if not args.apply:
        print("policy_provision: DRY RUN - no AWS calls performed.")
        print(f"  engine={manifest['policy_engine']} gateway={manifest['gateway']} policies={names}")
        if args.delete:
            print("  would delete policies from the engine")
        elif not args.skip_provision:
            print("  would create/update each policy with <CONTEXT_GATEWAY_ARN> rendered from the deployed gateway ARN")
        if args.gateway_mode:
            print(f"  would ensure gateway policy engine mode={args.gateway_mode}")
        return 0

    resolved_profile = resolve_aws_profile(args.profile)
    if resolved_profile:
        import os

        os.environ["AWS_PROFILE"] = resolved_profile
    session = make_boto3_session(args.region, args.profile)
    control = session.client("bedrock-agentcore-control")
    state_path = Path(args.state_path)
    state = load_agentcore_state(state_path)
    project_name = state.get("project_name", "CorpIntelAssistant")
    target_name = state.get("target_name", "default")

    try:
        engine = find_policy_engine(
            control, manifest["policy_engine"], project_name=project_name, target_name=target_name
        )
    except RuntimeError as exc:
        if args.delete:
            report = {"at": utc_now(), "region": args.region, "delete": {"results": [], "ok": True, "action": "policy_engine_absent"}}
            print(f"policy_provision: delete skipped ({redact_aws_text(str(exc))})")
            PHASE4_ARTIFACTS.mkdir(parents=True, exist_ok=True)
            write_json(PHASE4_ARTIFACTS / "policy_provision.json", report)
            return 0
        raise
    gateway = find_gateway(control, manifest["gateway"], project_name=project_name, target_name=target_name)
    report: dict[str, Any] = {
        "at": utc_now(),
        "region": args.region,
        "policy_engine_name": engine["name"],
        "gateway_logical_name": manifest["gateway"],
        "gateway_policy_mode": (gateway.get("policy_engine_configuration") or {}).get("mode"),
    }

    rc = 0
    if args.delete:
        report["delete"] = delete_policies(
            control, engine["id"], names=None if not args.only_managed else names, apply=True, log=print
        )
        if not report["delete"]["ok"]:
            rc = 1
    elif not args.skip_provision:
        if not gateway.get("arn"):
            raise RuntimeError("could not resolve deployed gateway ARN")
        report["policies"] = provision_policies(
            control,
            engine["id"],
            gateway["arn"],
            manifest,
            apply=True,
            poll_interval=args.poll_interval,
            timeout=args.timeout,
            log=print,
        )
        if not report["policies"]["ok"]:
            rc = 1

    if args.gateway_mode:
        report["gateway_mode"] = set_gateway_mode(
            control,
            gateway["id"],
            args.gateway_mode,
            apply=True,
            poll_interval=args.poll_interval,
            timeout=args.timeout,
            log=print,
        )

    # Update local state summary (no ARNs/emails printed); include policy engine metadata.
    gateways = state.setdefault("gateways", {})
    if manifest["gateway"] in gateways:
        gateways[manifest["gateway"]]["policy_engine_configuration"] = {
            "mode": (report.get("gateway_mode") or {}).get("mode") or report.get("gateway_policy_mode"),
        }
    engines_state = state.setdefault("policy_engines", {})
    engine_entry = dict(engines_state.get(manifest["policy_engine"]) or {})
    engine_entry.update(
        {
            "id": engine["id"],
            "arn": engine["arn"],
            "name": engine["name"],
            "status": engine.get("status"),
            "updated_at": utc_now(),
        }
    )
    engines_state[manifest["policy_engine"]] = engine_entry
    write_json(state_path, state)
    PHASE4_ARTIFACTS.mkdir(parents=True, exist_ok=True)
    write_json(PHASE4_ARTIFACTS / "policy_provision.json", report)
    print(f"policy_provision complete (ok={rc == 0}); report artifacts/phase4/policy_provision.json")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
