"""Unit tests for the Phase 4 Lake Formation S3 Tables lite spike (no live AWS)."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from lf_provision import (
    LF_GRANTS,
    LF_PERMISSIONS,
    NAMESPACE,
    build_lf_catalog_input,
    build_lf_restore_catalog_input,
    build_resource_arn,
    build_table_resource,
    cleanup_lf,
    lf_grants,
    lf_setup,
    lf_user_principal,
    load_lf_state,
    resolve_role_user_names,
)

ACCOUNT = "111122223333"
REGION = "us-east-1"
BUCKET = f"corp-intel-poc-tables-{ACCOUNT}-{REGION}"
IDENTITY_STORE_ARN = "arn:aws:identitystore::111122223333:identitystore/d-example123"
OUTPUTS = {
    "TableBucketName": BUCKET,
    "TableBucketArn": f"arn:aws:s3tables:{REGION}:{ACCOUNT}:bucket/{BUCKET}",
    "GlueS3TablesCatalogArn": f"arn:aws:glue:{REGION}:{ACCOUNT}:catalog/s3tablescatalog/{BUCKET}",
    "NamespaceName": NAMESPACE,
    "LakeFormationS3TablesRoleArn": f"arn:aws:iam::{ACCOUNT}:role/corp-intel-poc-lf-s3tables-role",
}
ACL_ROLES = {"analyst": "analyst@example.com", "lead": "ir-lead@example.com"}
USERS = [
    {
        "UserName": "user-analyst",
        "UserId": "u-1",
        "Emails": [{"Value": "analyst@example.com", "Primary": True}],
    },
    {
        "UserName": "user-lead",
        "UserId": "u-2",
        "Emails": [{"Value": "ir-lead@example.com", "Primary": True}],
    },
]


class FakeClientError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": code}}


class FakeGlue:
    def __init__(self) -> None:
        self.catalogs = {
            "s3tablescatalog": {
                "Name": "s3tablescatalog",
                "CreateDatabaseDefaultPermissions": [
                    {"Principal": {"DataLakePrincipalIdentifier": "IAM_ALLOWED_PRINCIPALS"}, "Permissions": ["ALL"]}
                ],
                "CreateTableDefaultPermissions": [
                    {"Principal": {"DataLakePrincipalIdentifier": "IAM_ALLOWED_PRINCIPALS"}, "Permissions": ["ALL"]}
                ],
            }
        }
        self.updates: list[dict[str, Any]] = []

    def get_catalog(self, CatalogId: str):
        if CatalogId not in self.catalogs:
            raise FakeClientError("EntityNotFoundException")
        return {"Catalog": copy.deepcopy(self.catalogs[CatalogId])}

    def update_catalog(self, CatalogId: str, CatalogInput: dict[str, Any]):
        self.updates.append({"CatalogId": CatalogId, "CatalogInput": copy.deepcopy(CatalogInput)})
        self.catalogs[CatalogId].update(copy.deepcopy(CatalogInput))
        return {}


class FakeLakeFormation:
    def __init__(self) -> None:
        self.resources: dict[str, dict[str, Any]] = {}
        self.permissions: list[dict[str, Any]] = []
        self.register_calls: list[dict[str, Any]] = []

    def describe_resource(self, ResourceArn: str):
        if ResourceArn not in self.resources:
            raise FakeClientError("InvalidInputException")
        return {"ResourceInfo": copy.deepcopy(self.resources[ResourceArn])}

    def register_resource(self, **kw: Any):
        self.register_calls.append(copy.deepcopy(kw))
        self.resources[kw["ResourceArn"]] = {"RoleArn": kw["RoleArn"]}
        return {}

    def deregister_resource(self, ResourceArn: str):
        if ResourceArn not in self.resources:
            raise FakeClientError("InvalidInputException")
        del self.resources[ResourceArn]
        return {}

    def grant_permissions(self, **kw: Any):
        self.permissions = [
            p for p in self.permissions if not (p["Principal"] == kw["Principal"] and p["Resource"] == kw["Resource"])
        ]
        self.permissions.append(copy.deepcopy(kw))
        return {}

    def list_permissions(self, **kw: Any):
        assert "NextToken" not in kw
        return {"PrincipalResourcePermissions": copy.deepcopy(self.permissions)}

    def revoke_permissions(self, **kw: Any):
        before = len(self.permissions)
        self.permissions = [
            p
            for p in self.permissions
            if not (
                p["Principal"] == kw["Principal"]
                and p["Resource"] == kw["Resource"]
                and set(p.get("Permissions") or []) == set(kw.get("Permissions") or [])
            )
        ]
        if len(self.permissions) == before:
            raise FakeClientError("InvalidInputException")
        return {}


class FakeIdentityStore:
    def __init__(self, users: list[dict[str, Any]]):
        self.users = copy.deepcopy(users)

    def list_users(self, **kw: Any):
        assert kw["IdentityStoreId"] == "d-example123"
        return {"Users": copy.deepcopy(self.users)}


class FakeSession:
    def __init__(self, *, users: list[dict[str, Any]] | None = None):
        self.glue = FakeGlue()
        self.lf = FakeLakeFormation()
        self.ids = FakeIdentityStore(users or USERS)

    def client(self, name: str):
        return {"glue": self.glue, "lakeformation": self.lf, "identitystore": self.ids}[name]


def test_builders_for_lf_objects():
    assert build_resource_arn(OUTPUTS, REGION) == f"arn:aws:s3tables:{REGION}:{ACCOUNT}:bucket/*"
    lf_input = build_lf_catalog_input(build_resource_arn(OUTPUTS, REGION))
    assert lf_input["FederatedCatalog"]["ConnectionName"] == "aws:s3tables"
    assert lf_input["FederatedCatalog"]["Identifier"] == f"arn:aws:s3tables:{REGION}:{ACCOUNT}:bucket/*"
    assert lf_input["CreateDatabaseDefaultPermissions"] == []
    assert lf_input["CreateTableDefaultPermissions"] == []
    assert "AllowFullTableExternalDataAccess" not in lf_input

    restore = build_lf_restore_catalog_input(ACCOUNT, REGION)
    assert restore["CreateDatabaseDefaultPermissions"][0]["Principal"]["DataLakePrincipalIdentifier"] == "IAM_ALLOWED_PRINCIPALS"
    assert restore["CreateTableDefaultPermissions"][0]["Permissions"] == ["ALL"]
    assert restore["OverwriteChildResourcePermissionsWithDefault"] == "Accept"

    resource = build_table_resource(ACCOUNT, BUCKET, "segment_quarterly")
    assert resource == {
        "Table": {
            "CatalogId": f"{ACCOUNT}:s3tablescatalog/{BUCKET}",
            "DatabaseName": NAMESPACE,
            "Name": "segment_quarterly",
        }
    }
    assert lf_user_principal("mary") == {"DataLakePrincipalIdentifier": "user:mary"}


def test_resolve_role_user_names_matches_primary_email_only():
    session = FakeSession(
        users=[
            USERS[0],
            {
                "UserName": "user-lead",
                "UserId": "u-2",
                "Emails": [
                    {"Value": "other@example.com", "Primary": False},
                    {"Value": "ir-lead@example.com", "Primary": True},
                ],
            },
        ]
    )
    out = resolve_role_user_names(session, acl_roles=ACL_ROLES, identity_store_arn=IDENTITY_STORE_ARN)
    assert out == {"analyst": {"user_name": "user-analyst", "user_id": "u-1"}, "lead": {"user_name": "user-lead", "user_id": "u-2"}}
    with pytest.raises(RuntimeError) as exc:
        resolve_role_user_names(session, acl_roles={"analyst": "missing@example.com"}, identity_store_arn=IDENTITY_STORE_ARN)
    assert "missing@example.com" not in str(exc.value)


def test_setup_grants_cleanup_lifecycle(tmp_path: Path):
    state_path = tmp_path / "lf-state.json"
    session = FakeSession()

    # Legacy IAM_ALLOWED_PRINCIPALS grants from the IAM-mode federated catalog.
    legacy_principal = {"DataLakePrincipalIdentifier": "IAM_ALLOWED_PRINCIPALS"}
    session.lf.permissions.extend(
        [
            {
                "Principal": legacy_principal,
                "Resource": {"Catalog": {"Id": f"{ACCOUNT}:s3tablescatalog"}},
                "Permissions": ["ALL"],
            },
            {
                "Principal": legacy_principal,
                "Resource": {"Database": {"CatalogId": f"{ACCOUNT}:s3tablescatalog", "Name": NAMESPACE}},
                "Permissions": ["ALL"],
            },
        ]
    )
    # An unrelated user grant must survive the legacy-grant cleanup.
    session.lf.permissions.append(
        {
            "Principal": {"DataLakePrincipalIdentifier": "user:existing"},
            "Resource": build_table_resource(ACCOUNT, BUCKET, "filings_index"),
            "Permissions": ["DESCRIBE"],
        }
    )

    dry = lf_setup(session, OUTPUTS, REGION, apply=False, state_path=state_path)
    assert dry["dry_run"] is True
    assert session.lf.register_calls == [] and session.glue.updates == []
    assert not state_path.exists()

    setup = lf_setup(session, OUTPUTS, REGION, apply=True, state_path=state_path)
    assert setup["ok"] is True
    assert setup["iam_allowed_grants_removed"] == 2
    assert all(
        (p.get("Principal") or {}).get("DataLakePrincipalIdentifier") != "IAM_ALLOWED_PRINCIPALS"
        for p in session.lf.permissions
    )
    assert any(
        (p.get("Principal") or {}).get("DataLakePrincipalIdentifier") == "user:existing"
        for p in session.lf.permissions
    )
    assert len(session.lf.register_calls) == 1
    call = session.lf.register_calls[0]
    assert call["ResourceArn"] == f"arn:aws:s3tables:{REGION}:{ACCOUNT}:bucket/*"
    assert call["RoleArn"] == OUTPUTS["LakeFormationS3TablesRoleArn"]
    assert call["WithFederation"] is True and call["WithPrivilegedAccess"] is True
    assert session.glue.catalogs["s3tablescatalog"]["CreateDatabaseDefaultPermissions"] == []
    assert session.glue.catalogs["s3tablescatalog"]["CreateTableDefaultPermissions"] == []
    state = load_lf_state(state_path)
    assert state["setup_done"] is True and state["lf_catalog_defaults"] is True
    assert "s3tables" in state["resource_arn"]

    # Second setup is idempotent (no duplicate registration).
    setup2 = lf_setup(session, OUTPUTS, REGION, apply=True, state_path=state_path)
    assert setup2["ok"] is True and len(session.lf.register_calls) == 1

    grants = lf_grants(
        session,
        OUTPUTS,
        REGION,
        apply=True,
        state_path=state_path,
        acl_roles=ACL_ROLES,
        identity_store_arn=IDENTITY_STORE_ARN,
    )
    assert grants["ok"] is True
    assert grants["grants"] == [{"role": r, "table": t} for r, t in LF_GRANTS.items()]
    user_grants = [
        p
        for p in session.lf.permissions
        if str((p.get("Principal") or {}).get("DataLakePrincipalIdentifier", "")).startswith("user:user-")
    ]
    by_table = {p["Resource"]["Table"]["Name"]: p for p in user_grants}
    assert set(by_table) == set(LF_GRANTS.values())
    assert by_table["segment_quarterly"]["Principal"]["DataLakePrincipalIdentifier"] == "user:user-analyst"
    assert by_table["financial_facts"]["Principal"]["DataLakePrincipalIdentifier"] == "user:user-lead"
    for p in user_grants:
        assert p["Permissions"] == list(LF_PERMISSIONS)
        assert p["Resource"]["Table"]["DatabaseName"] == NAMESPACE
        assert p["Resource"]["Table"]["CatalogId"] == f"{ACCOUNT}:s3tablescatalog/{BUCKET}"
    state = load_lf_state(state_path)
    assert state["grants_done"] is True and len(state["grants_applied"]) == 2

    cleanup = cleanup_lf(session, REGION, outputs=OUTPUTS, state_path=state_path)
    assert cleanup["ok"] is True
    assert cleanup["revoked"] == 2
    # Only the unrelated pre-existing user grant remains.
    assert len(session.lf.permissions) == 1
    assert session.lf.permissions[0]["Principal"]["DataLakePrincipalIdentifier"] == "user:existing"
    assert session.lf.resources == {}
    restore = session.glue.catalogs["s3tablescatalog"]
    assert restore["CreateDatabaseDefaultPermissions"][0]["Principal"]["DataLakePrincipalIdentifier"] == "IAM_ALLOWED_PRINCIPALS"
    assert session.glue.updates[-1]["CatalogInput"]["OverwriteChildResourcePermissionsWithDefault"] == "Accept"
    state = load_lf_state(state_path)
    assert state["setup_done"] is False and state["grants_done"] is False and state["grants_applied"] == []

    # Cleanup with nothing configured is a safe no-op.
    noop = cleanup_lf(session, REGION, outputs=OUTPUTS, state_path=state_path)
    assert noop == {"action": "not-configured", "ok": True, "steps": []}


def test_grants_use_idc_session_only_for_user_lookup(tmp_path: Path):
    state_path = tmp_path / "lf-state.json"
    target = FakeSession()
    idc_users = FakeIdentityStore(USERS)

    class IdcOnlySession:
        def client(self, name: str):
            assert name == "identitystore"
            return idc_users

    grants = lf_grants(
        target,
        OUTPUTS,
        REGION,
        apply=True,
        state_path=state_path,
        acl_roles=ACL_ROLES,
        identity_store_arn=IDENTITY_STORE_ARN,
        idc_session=IdcOnlySession(),
    )
    assert grants["ok"] is True
    # Lake Formation mutations happened in the target (operator) session, not the IdC session.
    assert len(target.lf.permissions) == 2


def test_cleanup_can_revoke_with_stored_principals_without_identity_store(tmp_path: Path):
    state_path = tmp_path / "lf-state.json"
    state_path.write_text(
        json.dumps(
            {
                "setup_done": True,
                "grants_done": True,
                "resource_arn": f"arn:aws:s3tables:{REGION}:{ACCOUNT}:bucket/*",
                "account_id": ACCOUNT,
                "bucket_name": BUCKET,
                "grants_applied": [
                    {
                        "role": "analyst",
                        "table": "segment_quarterly",
                        "principal": "user:user-analyst",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    session = FakeSession()
    session.lf.resources[f"arn:aws:s3tables:{REGION}:{ACCOUNT}:bucket/*"] = {"RoleArn": OUTPUTS["LakeFormationS3TablesRoleArn"]}
    session.lf.permissions.append(
        {
            "Principal": {"DataLakePrincipalIdentifier": "user:user-analyst"},
            "Resource": build_table_resource(ACCOUNT, BUCKET, "segment_quarterly"),
            "Permissions": list(LF_PERMISSIONS),
        }
    )

    # No outputs passed: cleanup relies on stored resource fields.
    class NoIdcSession:
        def __init__(self) -> None:
            self.glue = session.glue
            self.lf = session.lf

        def client(self, name: str):
            return {"glue": self.glue, "lakeformation": self.lf}[name]

    cleanup = cleanup_lf(NoIdcSession(), REGION, outputs=None, state_path=state_path)
    assert cleanup["ok"] is True and cleanup["revoked"] == 1
    assert session.lf.permissions == [] and session.lf.resources == {}
