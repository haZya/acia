from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
import preflight_checks as p0  # noqa: E402


def test_scrub_text_removes_identifiers_but_keeps_examples() -> None:
    account = "98765" + "4321098"
    fake_principal = "AIDA" + "ABCDEFGHIJKLMNOP"
    raw = (
        f"account {account} arn:aws:iam::{account}:role/SomeRole "
        f"user {fake_principal} email someone@" + "realcorp" + ".com "
        "example 111122223333"
    )
    out = p0.scrub_text(raw)
    assert account not in out
    assert "arn:aws" not in out
    assert fake_principal not in out
    assert "someone@" not in out
    assert "111122223333" in out


def test_principal_kind_from_arn() -> None:
    assert p0.principal_kind_from_arn("arn:aws:sts::111122223333:assumed-role/SomeRole/session") == "assumed role"
    assert p0.principal_kind_from_arn("arn:aws:iam::111122223333:user/SomeUser") == "IAM user"
    assert p0.principal_kind_from_arn("arn:aws:iam::111122223333:role/SomeRole") == "IAM role"
    assert p0.principal_kind_from_arn("arn:aws:iam::111122223333:root") == "account root"


def test_assert_scrubbed_rejects_sensitive_values() -> None:
    with pytest.raises(ValueError):
        p0._assert_scrubbed({"x": "arn:aws:iam::111122223333:role/X"})
    with pytest.raises(ValueError):
        p0._assert_scrubbed({"x": "acct " + "98765" + "4321098"})
    with pytest.raises(ValueError):
        p0._assert_scrubbed({"x": "user@" + "realcorp" + ".com"})
    p0._assert_scrubbed({"x": "example 111122223333", "date": "2026-12-20T07:09:15Z"})
