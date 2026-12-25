#!/usr/bin/env python3
"""Resolve local ACIA inputs and deployed AgentCore resource state.

The AgentCore CLI project lives in assistant/. Real IDs/ARNs/account IDs are
never committed: tracked config uses placeholders and the resolved values are
stored only in untracked artifacts/agentcore-state.json.

This helper is read-only with respect to AWS when refreshing deployed state.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from common import (
    PROJECT_ROOT,
    load_config,
    load_yaml,
    make_boto3_session,
    resolve_aws_profile,
    utc_now,
    write_json,
)

ASSISTANT_DIR = PROJECT_ROOT / "assistant"
AGENTCORE_PROJECT_DIR = ASSISTANT_DIR / "agentcore"
AGENTCORE_SPEC_PATH = AGENTCORE_PROJECT_DIR / "agentcore.json"
AGENTCORE_TARGETS_PATH = AGENTCORE_PROJECT_DIR / "aws-targets.json"
AGENTCORE_CDK_DIR = AGENTCORE_PROJECT_DIR / "cdk"
AGENTCORE_STATE_PATH = PROJECT_ROOT / "artifacts" / "agentcore-state.json"
CONTEXT_STATE_PATH = PROJECT_ROOT / "artifacts" / "context-state.json"
STACK_OUTPUTS_PATH = PROJECT_ROOT / "artifacts" / "stack-outputs.json"
AGENTCORE_ARTIFACTS = PROJECT_ROOT / "artifacts" / "agentcore"

PROJECT_NAME = "CorpIntelAssistant"
TARGET_NAME = "default"
STACK_NAME = f"AgentCore-{PROJECT_NAME}-{TARGET_NAME}"

GATEWAY_LOGICAL_NAMES = ("corp-intel-kb-gw", "corp-intel-context-gw")
HARNESS_LOGICAL_NAMES = ("model_only", "kb_only", "context_on")
POLICY_ENGINE_LOGICAL_NAMES = ("context_policy",)

# Expected gateway-exposed tool names (verified by scripts/agentcore_discover.py
# against the live tools/list response before harness smoke/eval runs).
EXPECTED_GATEWAY_TOOLS = {
    "corp-intel-kb-gw": ["kb___Retrieve", "kb___AgenticRetrieveStream"],
    "corp-intel-context-gw": [
        "context___context___AgenticRetrieve",
        "context___context___SearchAgentContext",
        "context___context___TraverseAgentContext",
        "context___context___ExecuteSql",
        "context___context___AgenticRetrieveStream",
        "context___context___RetrieveKnowledgeBase",
    ],
}


def load_agentcore_spec(path: Path = AGENTCORE_SPEC_PATH) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def physical_gateway_name(logical_name: str, project_name: str = PROJECT_NAME, target_name: str = TARGET_NAME) -> str:
    return f"{project_name}-{target_name}-{logical_name}"


def physical_harness_name(logical_name: str, project_name: str = PROJECT_NAME, target_name: str = TARGET_NAME) -> str:
    return f"{project_name}_{target_name}_{logical_name}"


def physical_policy_engine_name(logical_name: str, project_name: str = PROJECT_NAME, target_name: str = TARGET_NAME) -> str:
    return f"{project_name}_{target_name}_{logical_name}"


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def resolve_acia_inputs(root: Path = PROJECT_ROOT) -> dict[str, Any]:
    """Resolve KB ID, Agent Context ID/ARN, snapshot and model from untracked artifacts/config."""
    stack_outputs = _load_json(Path(root) / "artifacts" / "stack-outputs.json")
    outputs = stack_outputs.get("outputs", {}) if isinstance(stack_outputs, dict) else {}
    context_state = _load_json(Path(root) / "artifacts" / "context-state.json")
    agent_context = context_state.get("agent_context", {}) if isinstance(context_state, dict) else {}
    sources = load_yaml(Path(root) / "config" / "sources.yaml")
    models = load_config("models")

    kb_id = outputs.get("KnowledgeBaseId")
    agent_context_id = agent_context.get("id")
    agent_context_arn = agent_context.get("arn")
    missing = []
    if not kb_id:
        missing.append("KnowledgeBaseId (artifacts/stack-outputs.json; run make up)")
    if not agent_context_id:
        missing.append("agent_context.id (artifacts/context-state.json; run make context)")
    if missing:
        raise RuntimeError("missing local runtime inputs: " + ", ".join(missing))
    return {
        "region": str(sources.get("region") or "us-east-1"),
        "snapshot_id": str(sources.get("snapshot_id") or "2026-12-19"),
        "as_of_date": str(sources.get("as_of_date") or sources.get("snapshot_id") or "2026-12-19"),
        "default_model": str(models.get("default_model") or "global.amazon.ergo-1.0"),
        "kb_id": str(kb_id),
        "kb_arn": outputs.get("KnowledgeBaseArn"),
        "agent_context_id": str(agent_context_id),
        "agent_context_arn": str(agent_context_arn or ""),
    }


def ensure_agentcore_target_file(
    *,
    session,
    region: str,
    target_name: str = TARGET_NAME,
    path: Path = AGENTCORE_TARGETS_PATH,
) -> dict[str, Any]:
    """Write the gitignored local aws-targets.json for the current account/region (no secrets printed)."""
    account = session.client("sts").get_caller_identity()["Account"]
    target = {"name": target_name, "account": str(account), "region": region}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([target], indent=2) + "\n", encoding="utf-8")
    return target


def harness_runtime_info(harness_detail: dict[str, Any]) -> dict[str, Any]:
    environment = harness_detail.get("environment") or {}
    runtime = environment.get("agentCoreRuntimeEnvironment") or {}
    runtime_id = runtime.get("agentRuntimeId")
    runtime_name = runtime.get("agentRuntimeName")
    return {
        "runtime_id": runtime_id,
        "runtime_name": runtime_name,
        "runtime_arn": runtime.get("agentRuntimeArn"),
        "log_group": f"/aws/bedrock-agentcore/runtimes/{runtime_id}-DEFAULT" if runtime_id else None,
        "service_name": f"{runtime_name}.DEFAULT" if runtime_name else None,
    }


def _list_all(fn, key: str, **kwargs: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    token = None
    while True:
        kwargs_page: dict[str, Any] = dict(kwargs)
        if token:
            kwargs_page["nextToken"] = token
        resp = fn(**kwargs_page)
        items.extend(resp.get(key, []) or [])
        token = resp.get("nextToken")
        if not token:
            return items


def fetch_agentcore_state(
    session,
    *,
    region: str,
    stack_name: str = STACK_NAME,
    project_name: str = PROJECT_NAME,
    target_name: str = TARGET_NAME,
) -> dict[str, Any]:
    """Read-only snapshot of the deployed AgentCore stack resources."""
    cfn = session.client("cloudformation")
    outputs: dict[str, str] = {}
    stack_status = None
    try:
        stacks = cfn.describe_stacks(StackName=stack_name).get("Stacks", [])
        if stacks:
            stack_status = stacks[0].get("StackStatus")
            outputs = {o["OutputKey"]: o["OutputValue"] for o in stacks[0].get("Outputs", []) if "OutputKey" in o}
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code != "ValidationError" and "does not exist" not in str(exc):
            raise
        raise RuntimeError(
            f"AgentCore stack {stack_name} was not found. Deploy the AgentCore project first "
            "(scripts/agentcore_deploy.py --apply)."
        ) from exc

    control = session.client("bedrock-agentcore-control")
    gateways: dict[str, Any] = {}
    listed_gateways = _list_all(control.list_gateways, "items")
    for logical in GATEWAY_LOGICAL_NAMES:
        physical = physical_gateway_name(logical, project_name, target_name)
        item = next((g for g in listed_gateways if g.get("name") == physical), None)
        if not item:
            continue
        detail = control.get_gateway(gatewayIdentifier=item["gatewayId"])
        targets = _list_all(
            lambda **kw: control.list_gateway_targets(gatewayIdentifier=item["gatewayId"], **kw),
            "items",
        )
        gateways[logical] = {
            "id": detail.get("gatewayId") or item.get("gatewayId"),
            "name": detail.get("name") or physical,
            "arn": detail.get("gatewayArn"),
            "url": detail.get("gatewayUrl"),
            "status": detail.get("status"),
            "role_arn": detail.get("roleArn"),
            "authorizer_type": detail.get("authorizerType"),
            "policy_engine_configuration": detail.get("policyEngineConfiguration") or {},
            "targets": {
                t.get("name"): {"id": t.get("targetId"), "status": t.get("status"), "type": t.get("targetType")}
                for t in targets
            },
        }

    harnesses: dict[str, Any] = {}
    listed_harnesses = _list_all(control.list_harnesses, "harnesses")
    for logical in HARNESS_LOGICAL_NAMES:
        physical = physical_harness_name(logical, project_name, target_name)
        item = next((h for h in listed_harnesses if h.get("harnessName") == physical), None)
        if not item:
            continue
        detail = control.get_harness(harnessId=item["harnessId"]).get("harness", {})
        runtime = harness_runtime_info(detail)
        harnesses[logical] = {
            "id": detail.get("harnessId") or item.get("harnessId"),
            "arn": detail.get("arn") or item.get("arn"),
            "name": detail.get("harnessName") or physical,
            "version": detail.get("harnessVersion"),
            "status": detail.get("status"),
            "execution_role_arn": detail.get("executionRoleArn"),
            "allowed_tools": detail.get("allowedTools") or [],
            "tools": detail.get("tools") or [],
            "memory": detail.get("memory"),
            "max_iterations": detail.get("maxIterations"),
            "max_tokens": detail.get("maxTokens"),
            "timeout_seconds": detail.get("timeoutSeconds"),
            **runtime,
        }

    policy_engines: dict[str, Any] = {}
    listed_engines = _list_all(control.list_policy_engines, "policyEngines", maxResults=100)
    for logical in POLICY_ENGINE_LOGICAL_NAMES:
        physical = physical_policy_engine_name(logical, project_name, target_name)
        item = next((e for e in listed_engines if e.get("name") == physical), None)
        if not item:
            continue
        detail = control.get_policy_engine(policyEngineId=item["policyEngineId"])
        policies = _list_all(
            lambda **kw: control.list_policies(policyEngineId=item["policyEngineId"], **kw),
            "policies",
        )
        policy_engines[logical] = {
            "id": detail.get("policyEngineId") or item["policyEngineId"],
            "arn": detail.get("policyEngineArn") or item.get("policyEngineArn"),
            "name": detail.get("name") or physical,
            "status": detail.get("status"),
            "policies": {
                p.get("name"): {
                    "id": p.get("policyId"),
                    "status": p.get("status"),
                    "enforcement_mode": p.get("enforcementMode"),
                }
                for p in policies
            },
        }

    return {
        "stack_name": stack_name,
        "stack_status": stack_status,
        "region": region,
        "project_name": project_name,
        "target_name": target_name,
        "fetched_at": utc_now(),
        "outputs": outputs,
        "gateways": gateways,
        "harnesses": harnesses,
        "policy_engines": policy_engines,
    }


def refresh_agentcore_state(
    *,
    region: str,
    profile: str | None = None,
    state_path: Path = AGENTCORE_STATE_PATH,
) -> dict[str, Any]:
    session = make_boto3_session(region, profile)
    state = fetch_agentcore_state(session, region=region)
    existing = _load_json(state_path)
    # Preserve tool discovery results across refreshes; policy engine state is refreshed live.
    if existing.get("tools"):
        state["tools"] = existing["tools"]
    write_json(state_path, state)
    return state


def load_agentcore_state(path: Path = AGENTCORE_STATE_PATH) -> dict[str, Any]:
    state = _load_json(path)
    if not state:
        raise FileNotFoundError(
            f"missing {path}; deploy AgentCore first and run `python scripts/agentcore_state.py --refresh`"
        )
    return state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect or refresh local AgentCore deployment state")
    parser.add_argument("--refresh", action="store_true", help="read deployed resources (read-only AWS calls) and update artifacts/agentcore-state.json")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    args = parser.parse_args(argv)
    if not args.refresh:
        inputs = resolve_acia_inputs()
        print("Local ACIA inputs resolved (values redacted):")
        print(f"  region={inputs['region']} snapshot_id={inputs['snapshot_id']} as_of={inputs['as_of_date']}")
        print(f"  kb_id_present={bool(inputs['kb_id'])} agent_context_id_present={bool(inputs['agent_context_id'])}")
        if AGENTCORE_STATE_PATH.exists():
            state = load_agentcore_state()
            print(f"  deployed gateways: {sorted(state.get('gateways', {}))}")
            print(f"  deployed harnesses: {sorted(state.get('harnesses', {}))}")
        else:
            print("  no artifacts/agentcore-state.json yet")
        return 0
    state = refresh_agentcore_state(region=args.region, profile=args.profile)
    print(f"Refreshed {AGENTCORE_STATE_PATH}: gateways={sorted(state['gateways'])} harnesses={sorted(state['harnesses'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
