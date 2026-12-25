from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCANNER = PROJECT_ROOT / "scripts" / "check_public_hygiene.py"
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
import check_public_hygiene as hygiene  # noqa: E402


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "builder@example.com")
    _git(repo, "config", "user.name", "Test Builder")
    return repo


def _commit(repo: Path, files: dict[str, str | bytes], force: bool = False) -> None:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    if force:
        for rel in files:
            _git(repo, "add", "-f", rel)
    _git(repo, "commit", "-q", "-m", "test commit")


def _run_scanner(repo: Path) -> tuple[int, list[dict], str]:
    proc = subprocess.run(
        [sys.executable, str(SCANNER), "--root", str(repo), "--json"],
        capture_output=True,
        text=True,
    )
    findings = json.loads(proc.stdout) if proc.stdout.strip().startswith("[") else []
    return proc.returncode, findings, proc.stdout + proc.stderr


def _categories(findings: list[dict]) -> set[str]:
    return {f["category"] for f in findings}


def test_clean_repo_with_placeholders_passes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit(
        repo,
        {
            "README.md": (
                "# Demo\nAccount: <ACCOUNT_ID>; profile: <LOCAL_PROFILE>; "
                "example id 111122223333; role arn:aws:iam::111122223333:role/ExampleRole\n"
                "Contact: analyst@example.com, ir-lead@example.com\n"
                "aws_secret_access_key = <AWS_SECRET_ACCESS_KEY>\n"
                ".env.example content with AWS_PROFILE=<LOCAL_PROFILE>\n"
            ),
            ".env.example": "AWS_PROFILE=<LOCAL_PROFILE>\nAWS_REGION=us-east-1\n",
            "data/synthetic/restricted/SYNTHETIC_board_update.md": "# SYNTHETIC board update\n",
            "config/local/.gitkeep": "",
            "evals/reports/demo/report.md": "sanitized summary\n",
        },
    )
    rc, findings, raw = _run_scanner(repo)
    assert rc == 0, raw
    assert findings == []


def test_flags_non_example_account_id_and_arn_without_leaking_value(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    account = "98765" + "4321098"
    _commit(
        repo,
        {
            "docs/leak.md": f"account {account}\nrole arn:aws:iam::{account}:role/SomeRole\n",
        },
    )
    rc, findings, raw = _run_scanner(repo)
    assert rc == 1
    assert {"account-id", "arn-account-id"} <= _categories(findings)
    assert account not in raw


def test_flags_non_example_email_and_masks_it(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    email = "alice" + "@" + "realcorp" + ".com"
    _commit(repo, {"docs/contact.md": f"Reach {email} for details.\n"})
    rc, findings, raw = _run_scanner(repo)
    assert rc == 1
    assert "email" in _categories(findings)
    assert email not in raw


def test_flags_access_key_private_key_jwt_sso_and_secret_assignment(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    access_key = "AKIA" + "ABCDEFGHIJKLMNOP"
    private_header = "-----BEGIN " + "RSA PRIVATE " + "KEY-----"
    jwt = "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0" + "." + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    sso_url = "https://" + "d-1234567890" + ".awsapps.com/start/#/something"
    secret_value = "abcd1234" * 5
    _commit(
        repo,
        {
            "leak.txt": "\n".join(
                [
                    f"key {access_key}",
                    private_header,
                    f"jwt {jwt}",
                    f"sso {sso_url}",
                    f"aws_secret_access_key = {secret_value}",
                ]
            )
        },
    )
    rc, findings, raw = _run_scanner(repo)
    assert rc == 1
    cats = _categories(findings)
    assert {"access-key-id", "private-key", "jwt", "sso-url", "secret-assignment"} <= cats
    for value in (access_key, private_header, jwt, sso_url, secret_value):
        assert value not in raw


def test_hash_digests_with_incidental_12_digit_runs_are_not_flagged(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    digest = "ab12" + "98765" + "4321098" + "cd" + "0123456789abcdef" * 2
    epoch = "1766215625.123456789"
    _commit(
        repo,
        {
            "uv.lock": f'hash = "sha256:{digest}"\nversion = "{epoch}"\n',
        },
    )
    rc, findings, raw = _run_scanner(repo)
    assert rc == 0, raw
    assert findings == []


def test_allows_aws_documentation_access_key_example(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit(repo, {"docs/example.md": "Example key: AKIAIOSFODNN7EXAMPLE\n"})
    rc, findings, raw = _run_scanner(repo)
    assert rc == 0, raw


def test_forbidden_paths_are_flagged(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit(
        repo,
        {
            "artifacts/preflight/out.json": "{}\n",
            "config/local/acl-users.yaml": "roles: {}\n",
            "infra/cdk.out/manifest.json": "{}\n",
            "data/kb/restricted/global-acl.json": "[]\n",
            "data/curated/secret.parquet": b"PAR1\x00\x00",
            "assistant/agentcore/.env.local": "X=1\n",
            ".env": "X=1\n",
        },
        force=True,
    )
    rc, findings, raw = _run_scanner(repo)
    assert rc == 1
    flagged = {f["path"] for f in findings if f["category"] == "forbidden-path"}
    assert {
        "artifacts/preflight/out.json",
        "config/local/acl-users.yaml",
        "infra/cdk.out/manifest.json",
        "data/kb/restricted/global-acl.json",
        "data/curated/secret.parquet",
        "assistant/agentcore/.env.local",
        ".env",
    } <= flagged


@pytest.mark.parametrize(
    ("path", "forbidden"),
    [
        ("artifacts/x.json", True),
        ("config/local/roster.yaml", True),
        ("config/local/.gitkeep", False),
        ("data/synthetic/restricted/SYNTHETIC_a.md", False),
        ("data/raw/sec/file.html", True),
        ("evals/reports/r1/report.md", False),
        ("evals/runs/r1/raw.json", True),
        ("assistant/agentcore/.env.local", True),
        (".env.example", False),
        (".env.production", True),
        ("infra/cdk.out/stack.template.json", True),
        ("docs/runbooks/deploy.md", False),
        ("keys/server.pem", True),
    ],
)
def test_is_forbidden_path(path: str, forbidden: bool) -> None:
    assert bool(hygiene.is_forbidden_path(path)) is forbidden


def test_binary_files_are_skipped_for_content(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    repo.joinpath("image.bin").write_bytes(b"\x89PNG\x00" + ("98765" + "4321098").encode())
    # git add may ignore nothing here; force to track binary
    _git(repo, "add", "image.bin")
    _git(repo, "commit", "-q", "-m", "binary")
    rc, findings, raw = _run_scanner(repo)
    assert rc == 0, raw


def test_project_repository_is_hygienic() -> None:
    if not (PROJECT_ROOT / ".git").exists():
        pytest.skip("acia project is not a git work tree yet")
    findings = hygiene.scan_repository(PROJECT_ROOT)
    assert findings == [], hygiene.format_findings(findings)
