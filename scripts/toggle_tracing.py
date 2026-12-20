#!/usr/bin/env python3
"""CloudWatch Transaction Search toggle for the ACIA PoC.

Transaction Search is an ACCOUNT- and REGION-wide setting that switches X-Ray
span ingestion to CloudWatch Logs collection mode. The PoC records its
pre-state in artifacts/phase0/tracing-pre-state.json and:

  * `on`  only enables it when the recorded pre-state was NOT already
          CloudWatchLogs. If it was already on, the account setting is left
          untouched (reported as "leave-account-setting").
  * `off` turns the destination back to XRay only when the PoC enabled it
          (pre-state was XRay). If pre-state was already CloudWatchLogs, the
          account setting is left untouched. It also removes the
          TransactionSearchXRayAccess Logs resource policy only if this PoC
          created it, and deletes Transaction Search log groups only when
          --delete-owned-log-groups is passed and the state proves the PoC
          created them.

Every command defaults to a DRY RUN; pass --apply to mutate.
Run this script only after explicit approval (it changes account-wide settings
when it applies changes).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PRE_STATE_REL = Path("artifacts/phase0/tracing-pre-state.json")
STATE_REL = Path("artifacts/tracing-state.json")
POLICY_NAME = "TransactionSearchXRayAccess"
# Verified against the AWS docs (Enable-TransactionSearch.html, checked 2026-12-20):
# the spans log group is named `aws/spans` (no leading slash); the Application
# Signals data log group is `/aws/application-signals/data`.
SPANS_LOG_GROUP = "aws/spans"
APP_SIGNALS_LOG_GROUP = "/aws/application-signals/data"
OWNED_LOG_GROUPS = (SPANS_LOG_GROUP, APP_SIGNALS_LOG_GROUP)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_pre_state(root: Path = PROJECT_ROOT) -> dict[str, Any]:
    path = Path(root) / PRE_STATE_REL
    if not path.exists():
        raise FileNotFoundError(
            f"missing pre-state file {path}; record it read-only with "
            "`aws xray get-trace-segment-destination --region <region>` first"
        )
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    dest = data.get("destination") or data.get("Destination")
    if dest not in ("XRay", "CloudWatchLogs"):
        raise ValueError(f"unrecognised destination in pre-state: {dest!r}")
    return data


def pre_state_destination(pre_state: dict[str, Any]) -> str:
    return pre_state.get("destination") or pre_state["Destination"]


def load_state(root: Path = PROJECT_ROOT) -> dict[str, Any]:
    path = Path(root) / STATE_REL
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save_state(state: dict[str, Any], root: Path = PROJECT_ROOT) -> Path:
    path = Path(root) / STATE_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def plan_on(pre_dest: str, current_dest: str) -> str:
    """Decide what `on` should do given recorded pre-state and live destination."""
    if pre_dest == "CloudWatchLogs":
        return "leave-account-setting"
    if current_dest == "CloudWatchLogs":
        return "noop-already-enabled"
    return "enable"


def plan_off(pre_dest: str, current_dest: str) -> str:
    """Decide what `off` should do given recorded pre-state and live destination."""
    if pre_dest == "CloudWatchLogs":
        return "leave-account-setting"
    if current_dest == "XRay":
        return "noop-already-off"
    return "disable"


def build_resource_policy(region: str, account_id: str) -> dict[str, Any]:
    """Logs resource policy that lets X-Ray write spans (docs: Enable-TransactionSearch)."""
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "TransactionSearchXRayAccess",
                "Effect": "Allow",
                "Principal": {"Service": "xray.amazonaws.com"},
                "Action": "logs:PutLogEvents",
                "Resource": [
                    f"arn:aws:logs:{region}:{account_id}:log-group:{SPANS_LOG_GROUP}:*",
                    f"arn:aws:logs:{region}:{account_id}:log-group:{APP_SIGNALS_LOG_GROUP}:*",
                ],
                "Condition": {
                    "ArnLike": {"aws:SourceArn": f"arn:aws:xray:{region}:{account_id}:*"},
                    "StringEquals": {"aws:SourceAccount": account_id},
                },
            }
        ],
    }


def _resource_policy_names(logs_client) -> list[str]:
    names: list[str] = []
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {}
        if token:
            kwargs["nextToken"] = token
        resp = logs_client.describe_resource_policies(**kwargs)
        names.extend(p.get("policyName", "") for p in resp.get("resourcePolicies", []))
        token = resp.get("nextToken")
        if not token:
            break
    return names


def _preexisting_log_groups(logs_client) -> list[str]:
    existing: list[str] = []
    for name in OWNED_LOG_GROUPS:
        resp = logs_client.describe_log_groups(logGroupNamePrefix=name)
        if any(g.get("logGroupName") == name for g in resp.get("logGroups", [])):
            existing.append(name)
    return existing


def _wait_for_destination(xray_client, expected: str, wait_seconds: int, sleep=time.sleep) -> bool:
    deadline = time.monotonic() + max(0, wait_seconds)
    while True:
        current = xray_client.get_trace_segment_destination().get("Destination")
        if current == expected:
            return True
        if time.monotonic() >= deadline:
            return False
        sleep(min(5, max(0.0, deadline - time.monotonic())))


def apply_on(
    *,
    logs_client,
    xray_client,
    account_id: str,
    region: str,
    pre_dest: str,
    apply: bool,
    wait_seconds: int,
    root: Path,
    sleep=time.sleep,
) -> tuple[int, dict[str, Any]]:
    current = xray_client.get_trace_segment_destination().get("Destination", "XRay")
    action = plan_on(pre_dest, current)
    state = load_state(root)
    state.update(
        {
            "region": region,
            "pre_state_destination": pre_dest,
            "last_on_checked_at": _now(),
            "last_on_current_before": current,
            "last_on_action": action,
        }
    )
    if action != "enable":
        print(f"tracing-on: {action} (region={region}); no changes.")
        save_state(state, root)
        return 0, state

    policy_exists = POLICY_NAME in _resource_policy_names(logs_client)
    preexisting_groups = _preexisting_log_groups(logs_client)
    steps = [
        f"create Logs resource policy {POLICY_NAME}" if not policy_exists else f"reuse existing {POLICY_NAME}",
        "set X-Ray trace segment destination to CloudWatchLogs",
        "wait for get_trace_segment_destination to report CloudWatchLogs",
        "record state in artifacts/tracing-state.json",
    ]
    if not apply:
        print("tracing-on: DRY RUN — would " + "; ".join(steps) + ".")
        return 0, state

    if not policy_exists:
        logs_client.put_resource_policy(
            policyName=POLICY_NAME,
            policyDocument=json.dumps(build_resource_policy(region, account_id)),
        )
    xray_client.update_trace_segment_destination(Destination="CloudWatchLogs")
    state.update(
        {
            "enabled_by_poc": True,
            "created_resource_policy": (not policy_exists),
            "preexisting_log_groups": preexisting_groups,
            "enabled_at": _now(),
        }
    )
    save_state(state, root)
    ok = _wait_for_destination(xray_client, "CloudWatchLogs", wait_seconds, sleep=sleep)
    state["last_on_verified_at"] = _now()
    state["last_on_verified"] = ok
    save_state(state, root)
    if ok:
        print("tracing-on: destination is CloudWatchLogs (Transaction Search enabled by PoC).")
        return 0, state
    print(
        "tracing-on: destination update submitted but not yet reported CloudWatchLogs "
        f"after {wait_seconds}s; state saved so `off` can still restore XRay.",
        file=sys.stderr,
    )
    return 1, state


def apply_off(
    *,
    logs_client,
    xray_client,
    region: str,
    pre_dest: str,
    apply: bool,
    wait_seconds: int,
    root: Path,
    delete_owned_log_groups: bool = False,
    sleep=time.sleep,
) -> tuple[int, dict[str, Any]]:
    current = xray_client.get_trace_segment_destination().get("Destination", "XRay")
    action = plan_off(pre_dest, current)
    state = load_state(root)
    state.update(
        {
            "region": region,
            "pre_state_destination": pre_dest,
            "last_off_checked_at": _now(),
            "last_off_current_before": current,
            "last_off_action": action,
        }
    )
    if action == "leave-account-setting":
        print(
            "tracing-off: Transaction Search was already CloudWatchLogs before Phase 0; "
            "leaving the account setting untouched (only PoC-owned resources are cleaned by make down)."
        )
        save_state(state, root)
        return 0, state

    created_policy = bool(state.get("created_resource_policy"))
    policy_names = _resource_policy_names(logs_client) if created_policy else []
    policy_to_delete = created_policy and POLICY_NAME in policy_names
    owned_groups: list[str] = []
    if delete_owned_log_groups and state.get("enabled_by_poc"):
        preexisting = set(state.get("preexisting_log_groups", []))
        owned_groups = [g for g in OWNED_LOG_GROUPS if g not in preexisting]

    steps: list[str] = []
    if action == "disable":
        steps.append("set X-Ray trace segment destination to XRay and wait until reported")
    else:
        steps.append("destination already XRay (no destination change)")
    if policy_to_delete:
        steps.append(f"delete Logs resource policy {POLICY_NAME} (created by PoC)")
    if owned_groups:
        steps.append("delete PoC-created log groups: " + ", ".join(owned_groups))
    if not steps:
        steps.append("nothing to clean up")

    if not apply:
        print("tracing-off: DRY RUN — would " + "; ".join(steps) + ".")
        return 0, state

    rc = 0
    if action == "disable":
        xray_client.update_trace_segment_destination(Destination="XRay")
        ok = _wait_for_destination(xray_client, "XRay", wait_seconds, sleep=sleep)
        state["last_off_verified_at"] = _now()
        state["last_off_verified"] = ok
        if not ok:
            print(
                f"tracing-off: destination did not report XRay within {wait_seconds}s",
                file=sys.stderr,
            )
            rc = 1
    if policy_to_delete:
        logs_client.delete_resource_policy(policyName=POLICY_NAME)
        state["created_resource_policy"] = False
        state["resource_policy_deleted_at"] = _now()
    if owned_groups:
        deleted: list[str] = []
        for group in owned_groups:
            try:
                logs_client.delete_log_group(logGroupName=group)
                deleted.append(group)
            except Exception as exc:  # noqa: BLE001 - report but continue
                code = getattr(exc, "response", {}).get("Error", {}).get("Code")
                if code != "ResourceNotFoundException":
                    print(f"tracing-off: could not delete log group {group}: {code or type(exc).__name__}", file=sys.stderr)
                    rc = 1
                    continue
                deleted.append(group)
        state["deleted_owned_log_groups"] = deleted
    state["completed_at"] = _now()
    save_state(state, root)
    print("tracing-off: " + "; ".join(steps) + " — done.")
    return rc, state


def _make_clients(region: str, profile: str | None):
    import boto3

    session = boto3.Session(profile_name=profile, region_name=region)
    return session, session.client("logs"), session.client("xray")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Toggle/inspect CloudWatch Transaction Search for the PoC")
    parser.add_argument("command", choices=["status", "on", "off"])
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None, help="AWS profile (defaults to environment; never commit)")
    parser.add_argument("--root", default=str(PROJECT_ROOT), help="project root holding artifacts/")
    parser.add_argument("--apply", action="store_true", help="actually mutate AWS (default is dry run)")
    parser.add_argument("--wait-seconds", type=int, default=300)
    parser.add_argument(
        "--delete-owned-log-groups",
        action="store_true",
        help="on `off`: also delete spans log groups created by this PoC (state-verified)",
    )
    args = parser.parse_args(argv)
    root = Path(args.root)

    if args.command == "status":
        pre = load_pre_state(root)
        state = load_state(root)
        print(
            json.dumps(
                {"pre_state_destination": pre_state_destination(pre), "state": state},
                indent=2,
            )
        )
        return 0

    try:
        pre_dest = pre_state_destination(load_pre_state(root))
    except (FileNotFoundError, ValueError) as exc:
        print(f"tracing: {exc}", file=sys.stderr)
        return 2

    session, logs_client, xray_client = _make_clients(args.region, args.profile)
    if args.command == "on":
        account_id = session.client("sts").get_caller_identity()["Account"]
        rc, _ = apply_on(
            logs_client=logs_client,
            xray_client=xray_client,
            account_id=account_id,
            region=args.region,
            pre_dest=pre_dest,
            apply=args.apply,
            wait_seconds=args.wait_seconds,
            root=root,
        )
        return rc

    rc, _ = apply_off(
        logs_client=logs_client,
        xray_client=xray_client,
        region=args.region,
        pre_dest=pre_dest,
        apply=args.apply,
        wait_seconds=args.wait_seconds,
        root=root,
        delete_owned_log_groups=args.delete_owned_log_groups,
    )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
