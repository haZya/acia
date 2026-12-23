#!/usr/bin/env python3
"""Phase 4 Lake Formation lite spike for S3 Tables (structured data).

Default mode is a DRY RUN. Pass --apply only after explicit approval:
  setup   register the S3 Tables bucket data location with Lake Formation
          using the stack's LakeFormationS3TablesRoleArn and switch the
          s3tablescatalog federated catalog to Lake Formation access control
          (empty database/table default permissions).
  grants  grant table-level SELECT/DESCRIBE in Lake Formation to the two IAM
          Identity Center test users (enhanced TIP user principals), one
          different S3 Tables table per user. The Context data-access role
          receives no table grants, so non-TIP structured calls return no data
          while the spike is active.
  all     setup then grants (default).
  cleanup revoke the recorded grants, restore the catalog's IAM default
          permissions, and deregister the data location. Called automatically
          by scripts/teardown.py before stack deletion.

Real account IDs, ARNs, emails, usernames and profile names are never printed
or stored in reports; untracked state lives in artifacts/phase4/lf-state.json.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable

from aws_state import load_stack_outputs
from common import (
    PROJECT_ROOT,
    load_acl_roles,
    make_boto3_session,
    redact_aws_text,
    scrub_emails,
    utc_now,
    write_json,
)
from context_provision import (
    S3TABLES_GLUE_CATALOG_NAME,
    build_s3tables_federated_catalog_input,
    parse_s3tables_identity,
)
from identity_config import resolve_identity_store_arn

PHASE4_ARTIFACTS = PROJECT_ROOT / "artifacts" / "phase4"
LF_STATE_PATH = PHASE4_ARTIFACTS / "lf-state.json"
NAMESPACE = "corp_intel"

# Demonstration matrix: one table per test user. Each user is denied on the
# other table; the shared Context data-access role is intentionally granted
# nothing, so only the identity-enhanced session sees its own user grants.
LF_GRANTS: dict[str, str] = {
    "analyst": "segment_quarterly",
    "lead": "financial_facts",
}
LF_TABLES: tuple[str, ...] = ("financial_facts", "segment_quarterly")
LF_PERMISSIONS: tuple[str, ...] = ("SELECT", "DESCRIBE")

_NOT_FOUND_CODES = ("InvalidInputException", "EntityNotFoundException", "ResourceNotFoundException")


def _err_code(exc: Exception) -> str:
    return str(getattr(exc, "response", {}).get("Error", {}).get("Code") or type(exc).__name__)


def _say(log: Callable[[str], None] | None, msg: str) -> None:
    if log:
        log(scrub_emails(redact_aws_text(msg)))


def load_lf_state(path: Path = LF_STATE_PATH) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_lf_state(state: dict[str, Any], path: Path = LF_STATE_PATH) -> Path:
    state["updated_at"] = utc_now()
    return write_json(Path(path), state)


# ---------------------------------------------------------------------------
# Pure builders
# ---------------------------------------------------------------------------
def build_resource_arn(outputs: dict[str, str], region: str) -> str:
    """Lake Formation data location ARN covering the S3 Tables bucket."""
    account, _bucket = parse_s3tables_identity(outputs)
    return f"arn:aws:s3tables:{region}:{account}:bucket/*"


def build_lf_catalog_input(resource_arn: str) -> dict[str, Any]:
    """CatalogInput switching s3tablescatalog to Lake Formation access control."""
    return {
        "FederatedCatalog": {"Identifier": resource_arn, "ConnectionName": "aws:s3tables"},
        "CreateDatabaseDefaultPermissions": [],
        "CreateTableDefaultPermissions": [],
    }


def build_lf_restore_catalog_input(account_id: str, region: str) -> dict[str, Any]:
    """CatalogInput restoring IAM access control (and overwriting child defaults)."""
    data = build_s3tables_federated_catalog_input(account_id, region)
    data["OverwriteChildResourcePermissionsWithDefault"] = "Accept"
    return data


def build_table_resource(account_id: str, bucket_name: str, table: str) -> dict[str, Any]:
    """Lake Formation Table resource for an S3 Tables table in s3tablescatalog."""
    return {
        "Table": {
            "CatalogId": f"{account_id}:{S3TABLES_GLUE_CATALOG_NAME}/{bucket_name}",
            "DatabaseName": NAMESPACE,
            "Name": table,
        }
    }


def lf_user_principal(user_name: str) -> dict[str, str]:
    return {"DataLakePrincipalIdentifier": f"user:{user_name}"}


# ---------------------------------------------------------------------------
# Identity Center user resolution
# ---------------------------------------------------------------------------
def resolve_role_user_names(
    session: Any,
    *,
    acl_roles: dict[str, str] | None = None,
    identity_store_arn: str | None = None,
) -> dict[str, dict[str, str]]:
    """Map ACL roles to IAM Identity Center user names using primary emails.

    Only the logical role keys are returned to callers; real emails/user names
    are never logged here.
    """
    roles = acl_roles or load_acl_roles()
    arn = identity_store_arn or resolve_identity_store_arn(session=session, required=True)
    if not arn:
        raise RuntimeError("identity store ARN is not configured")
    store_id = arn.rsplit("/", 1)[-1]
    ids = session.client("identitystore")
    users: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        kw: dict[str, Any] = {"IdentityStoreId": store_id, "MaxResults": 100}
        if token:
            kw["NextToken"] = token
        resp = ids.list_users(**kw)
        users.extend(resp.get("Users") or [])
        token = resp.get("NextToken")
        if not token:
            break
    by_email: dict[str, dict[str, Any]] = {}
    for user in users:
        emails = user.get("Emails") or []
        primary = next((e.get("Value") for e in emails if e.get("Primary")), None)
        if not primary and emails:
            primary = emails[0].get("Value")
        if primary:
            by_email[str(primary).strip().lower()] = user
    out: dict[str, dict[str, str]] = {}
    for role, email in roles.items():
        user = by_email.get(str(email).strip().lower())
        if not user or not user.get("UserName"):
            raise RuntimeError(
                f"no IAM Identity Center user with a primary email matching role {role}; "
                "check config/local/acl-users.yaml"
            )
        out[role] = {"user_name": str(user["UserName"]), "user_id": str(user.get("UserId") or "")}
    return out


# ---------------------------------------------------------------------------
# Lake Formation operations
# ---------------------------------------------------------------------------
def describe_resource(lf: Any, resource_arn: str) -> dict[str, Any] | None:
    try:
        return lf.describe_resource(ResourceArn=resource_arn).get("ResourceInfo") or {}
    except Exception as exc:  # noqa: BLE001
        if _err_code(exc) in _NOT_FOUND_CODES:
            return None
        raise


def list_permissions(lf: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        kw: dict[str, Any] = {"MaxResults": 100}
        if token:
            kw["NextToken"] = token
        resp = lf.list_permissions(**kw)
        out.extend(resp.get("PrincipalResourcePermissions") or [])
        token = resp.get("NextToken")
        if not token:
            break
    return out


def clear_iam_allowed_principals_grants(lf: Any) -> int:
    """Remove legacy IAM_ALLOWED_PRINCIPALS ALL grants on s3tablescatalog resources.

    Existing federated-catalog resources created in IAM access-control mode carry
    these grants; leaving them would bypass per-user Lake Formation permissions.
    """
    entries = [
        p
        for p in list_permissions(lf)
        if (p.get("Principal") or {}).get("DataLakePrincipalIdentifier") == "IAM_ALLOWED_PRINCIPALS"
    ]
    removed = 0
    for p in entries:
        resource = p.get("Resource") or {}
        permissions = p.get("Permissions") or []
        if not resource or not permissions:
            continue
        lf.revoke_permissions(
            Principal={"DataLakePrincipalIdentifier": "IAM_ALLOWED_PRINCIPALS"},
            Resource=resource,
            Permissions=permissions,
        )
        removed += 1
    return removed


def catalog_defaults_are_lf(glue: Any) -> bool:
    cat = glue.get_catalog(CatalogId=S3TABLES_GLUE_CATALOG_NAME).get("Catalog") or {}
    return (cat.get("CreateDatabaseDefaultPermissions") or []) == [] and (
        cat.get("CreateTableDefaultPermissions") or []
    ) == []


def lf_setup(
    session: Any,
    outputs: dict[str, str],
    region: str,
    *,
    apply: bool = False,
    state_path: Path = LF_STATE_PATH,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Register the S3 Tables bucket with LF and enable LF access control."""
    account, bucket = parse_s3tables_identity(outputs)
    resource_arn = build_resource_arn(outputs, region)
    role_arn = str(outputs.get("LakeFormationS3TablesRoleArn") or "")
    if not role_arn:
        raise RuntimeError(
            "stack outputs missing LakeFormationS3TablesRoleArn; update the CDK stack and run make up"
        )
    if not apply:
        _say(log, "would register S3 Tables bucket location with Lake Formation using the stack LF role")
        _say(log, f"would switch {S3TABLES_GLUE_CATALOG_NAME} to Lake Formation access control (empty default permissions)")
        _say(log, f"would record setup state in {state_path.name}")
        return {"dry_run": True, "resource_arn": resource_arn, "role_present": True}

    glue = session.client("glue")
    lf = session.client("lakeformation")
    try:
        glue.get_catalog(CatalogId=S3TABLES_GLUE_CATALOG_NAME)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f"{S3TABLES_GLUE_CATALOG_NAME} catalog not found ({_err_code(exc)}); run make up first"
        ) from exc

    state = load_lf_state(state_path)
    state.update({"region": region, "resource_arn": resource_arn, "bucket_name": bucket, "account_id": account})

    info = describe_resource(lf, resource_arn)
    if info is not None:
        existing_role = str(info.get("RoleArn") or "")
        if existing_role and existing_role != role_arn:
            raise RuntimeError("S3 Tables location is already registered with a different Lake Formation role")
        _say(log, "S3 Tables bucket location already registered with Lake Formation")
        state["registered_by_script"] = bool(state.get("registered_by_script", False))
    else:
        lf.register_resource(
            ResourceArn=resource_arn,
            RoleArn=role_arn,
            WithFederation=True,
            WithPrivilegedAccess=True,
        )
        state["registered_by_script"] = True
        _say(log, "registered S3 Tables bucket location with Lake Formation")

    # Persist the registration before the catalog update so a later failure can
    # still be cleaned up (deregistered) by teardown/cleanup.
    state["registration_done"] = True
    save_lf_state(state, state_path)
    glue.update_catalog(
        CatalogId=S3TABLES_GLUE_CATALOG_NAME,
        CatalogInput=build_lf_catalog_input(resource_arn),
    )
    if not catalog_defaults_are_lf(glue):
        raise RuntimeError("catalog update did not clear database/table default permissions")
    removed = clear_iam_allowed_principals_grants(lf)
    if removed:
        _say(log, f"revoked {removed} legacy IAM_ALLOWED_PRINCIPALS grant(s) on s3tablescatalog resources")
    state["setup_done"] = True
    state["lf_catalog_defaults"] = True
    state["iam_allowed_grants_removed"] = removed
    save_lf_state(state, state_path)
    _say(log, f"{S3TABLES_GLUE_CATALOG_NAME} now uses Lake Formation access control")
    return {
        "dry_run": False,
        "ok": True,
        "resource_registered": True,
        "catalog_lf_defaults": True,
        "iam_allowed_grants_removed": removed,
    }


def lf_grants(
    session: Any,
    outputs: dict[str, str],
    region: str,
    *,
    apply: bool = False,
    state_path: Path = LF_STATE_PATH,
    acl_roles: dict[str, str] | None = None,
    identity_store_arn: str | None = None,
    idc_session: Any | None = None,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Grant table-level LF SELECT/DESCRIBE to the IdC test users."""
    account, bucket = parse_s3tables_identity(outputs)
    if not apply:
        for role, table in LF_GRANTS.items():
            _say(log, f"would grant Lake Formation {','.join(LF_PERMISSIONS)} on {table} to identity-enhanced role {role}")
        return {"dry_run": True, "grants": [{"role": r, "table": t} for r, t in LF_GRANTS.items()]}

    users = resolve_role_user_names(idc_session or session, acl_roles=acl_roles, identity_store_arn=identity_store_arn)
    lf = session.client("lakeformation")
    state = load_lf_state(state_path)
    grants: list[dict[str, str]] = []
    for role, table in LF_GRANTS.items():
        principal_id = lf_user_principal(users[role]["user_name"])["DataLakePrincipalIdentifier"]
        lf.grant_permissions(
            Principal={"DataLakePrincipalIdentifier": principal_id},
            Resource=build_table_resource(account, bucket, table),
            Permissions=list(LF_PERMISSIONS),
        )
        grants.append({"role": role, "table": table, "principal": principal_id})
        _say(log, f"granted Lake Formation {','.join(LF_PERMISSIONS)} on {table} to role {role} (IdC user principal)")
    state["grants_applied"] = grants
    state["grants_done"] = True
    save_lf_state(state, state_path)
    return {"dry_run": False, "ok": True, "grants": [{"role": g["role"], "table": g["table"]} for g in grants]}


def cleanup_lf(
    session: Any,
    region: str,
    *,
    outputs: dict[str, str] | None = None,
    state_path: Path = LF_STATE_PATH,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Revoke LF grants, restore IAM catalog defaults and deregister the resource.

    Safe to call when the spike was never configured (returns action=not-configured).
    Never raises for AWS errors; returns ok=False with sanitized error codes instead.
    """
    state = load_lf_state(state_path)
    if not (state.get("setup_done") or state.get("grants_done") or state.get("registration_done")):
        return {"action": "not-configured", "ok": True, "steps": []}

    steps: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        if outputs:
            account, bucket = parse_s3tables_identity(outputs)
            resource_arn = build_resource_arn(outputs, region)
        else:
            resource_arn = str(state.get("resource_arn") or "")
            account = str(state.get("account_id") or "")
            bucket = str(state.get("bucket_name") or "")
            if not (resource_arn and account and bucket):
                return {"action": "missing-state", "ok": False, "steps": steps}
    except Exception as exc:  # noqa: BLE001
        return {"action": "parse-failed", "ok": False, "code": _err_code(exc), "steps": steps}

    lf = session.client("lakeformation")
    glue = session.client("glue")

    # 1. Revoke demonstration grants (uses stored principal identifiers so cleanup
    #    does not depend on a live Identity Center SSO session).
    grants = state.get("grants_applied") or []
    revoked = 0
    for g in grants:
        principal = g.get("principal")
        table = g.get("table")
        if not principal or not table:
            continue
        try:
            lf.revoke_permissions(
                Principal={"DataLakePrincipalIdentifier": principal},
                Resource=build_table_resource(account, bucket, table),
                Permissions=list(LF_PERMISSIONS),
            )
            revoked += 1
        except Exception as exc:  # noqa: BLE001
            code = _err_code(exc)
            if code not in _NOT_FOUND_CODES:
                errors.append(f"revoke:{code}")
    steps.append({"action": "revoke_grants", "revoked": revoked, "recorded": len(grants)})

    # 2. Restore IAM catalog defaults (overwriting child-resource permissions).
    try:
        glue.update_catalog(
            CatalogId=S3TABLES_GLUE_CATALOG_NAME,
            CatalogInput=build_lf_restore_catalog_input(account, region),
        )
        steps.append({"action": "restore_catalog_iam_defaults", "ok": True})
    except Exception as exc:  # noqa: BLE001
        code = _err_code(exc)
        if code in _NOT_FOUND_CODES:
            steps.append({"action": "restore_catalog_iam_defaults", "ok": True, "already_absent": True})
        else:
            errors.append(f"restore_catalog:{code}")
            steps.append({"action": "restore_catalog_iam_defaults", "ok": False, "code": code})

    # 3. Deregister the S3 Tables data location from Lake Formation.
    try:
        if describe_resource(lf, resource_arn) is not None:
            lf.deregister_resource(ResourceArn=resource_arn)
            steps.append({"action": "deregister_resource", "ok": True})
        else:
            steps.append({"action": "deregister_resource", "ok": True, "already_absent": True})
        still = describe_resource(lf, resource_arn) is not None
    except Exception as exc:  # noqa: BLE001
        errors.append(f"deregister:{_err_code(exc)}")
        still = True
    steps.append({"action": "verify_deregistered", "ok": not still, "still_present": still})

    ok = not errors and not still
    if ok:
        state.update(
            {
                "setup_done": False,
                "grants_done": False,
                "registration_done": False,
                "lf_catalog_defaults": False,
                "grants_applied": [],
                "cleanup_done_at": utc_now(),
            }
        )
        save_lf_state(state, state_path)
    _say(log, f"Lake Formation cleanup ok={ok} revoked={revoked} errors={sorted(set(errors))}")
    return {"action": "cleanup", "ok": ok, "revoked": revoked, "steps": steps, "errors": sorted(set(errors))}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 4 Lake Formation S3 Tables lite spike provisioning")
    parser.add_argument("--apply", action="store_true", help="actually mutate AWS (default: dry run)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--idc-profile", default=None, help="optional separate profile for Identity Center user lookup")
    parser.add_argument("--stage", choices=("setup", "grants", "all", "cleanup"), default="all")
    parser.add_argument("--state-file", default=str(LF_STATE_PATH))
    args = parser.parse_args(argv)
    state_path = Path(args.state_file)

    if not args.apply:
        print("lf_provision: DRY RUN - no AWS calls performed.")
        if args.stage in ("setup", "all", "grants"):
            try:
                outputs = load_stack_outputs()
            except Exception:  # noqa: BLE001
                outputs = {}
            if args.stage in ("setup", "all"):
                if outputs.get("LakeFormationS3TablesRoleArn"):
                    print("  setup: would register S3 Tables bucket location with Lake Formation and clear catalog default permissions")
                else:
                    print("  setup: LakeFormationS3TablesRoleArn missing from local stack outputs (redeploy needed)")
            if args.stage in ("grants", "all"):
                for role, table in LF_GRANTS.items():
                    print(f"  grants: would grant {','.join(LF_PERMISSIONS)} on {table} to role {role} (enhanced TIP user principal)")
        if args.stage == "cleanup":
            state = load_lf_state(state_path)
            grants = state.get("grants_applied") or []
            print(f"  cleanup: would revoke {len(grants)} recorded grant(s), restore IAM catalog defaults and deregister the LF location")
            print(f"  cleanup configured={bool(state.get('setup_done') or state.get('grants_done'))}")
        print("Re-run with --apply after explicit approval.")
        return 0

    session = make_boto3_session(args.region, args.profile)
    try:
        outputs = load_stack_outputs()
    except Exception:  # noqa: BLE001
        outputs = {}

    result: dict[str, Any] = {"at": utc_now(), "region": args.region, "stage": args.stage, "steps": {}}
    if args.stage in ("setup", "all"):
        result["steps"]["setup"] = lf_setup(
            session, outputs, args.region, apply=True, state_path=state_path, log=print
        )
    if args.stage in ("grants", "all"):
        idc_session = make_boto3_session(args.region, args.idc_profile) if args.idc_profile else session
        store_arn = resolve_identity_store_arn(session=idc_session, required=True)
        result["steps"]["grants"] = lf_grants(
            session,
            outputs,
            args.region,
            apply=True,
            state_path=state_path,
            identity_store_arn=store_arn,
            idc_session=idc_session,
            log=print,
        )
    if args.stage == "cleanup":
        result["steps"]["cleanup"] = cleanup_lf(
            session, args.region, outputs=outputs or None, state_path=state_path, log=print
        )
    ok = all(v.get("ok", True) for v in result["steps"].values())
    result["ok"] = ok
    print(f"lf_provision complete stage={args.stage} ok={ok}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
