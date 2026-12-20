#!/usr/bin/env python3
"""Public-repository hygiene scanner for the ACIA project.

Scans files tracked by git for values that must never be published:
  * non-example 12-digit AWS account IDs (bare or inside ARNs)
  * non-example email addresses
  * AWS access key IDs, PEM private keys, JWTs, bearer tokens, secret assignments
  * AWS SSO start URLs
  * forbidden tracked paths (artifacts/, config/local/, raw/generated data,
    .env files, cdk.out/, node_modules/, keys, generated ACL files, ...)

Exit codes: 0 = clean, 1 = findings, 2 = operational error.

Usage:
    python scripts/check_public_hygiene.py [--root PATH] [--json]
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

# ---------------------------------------------------------------------------
# Allowlists (documentation examples only). Keep this list small and explicit.
# ---------------------------------------------------------------------------
ALLOWED_EXAMPLE_ACCOUNT_IDS = frozenset(
    {
        "111122223333",
        "123456789012",
        "012345678901",
        "210987654321",
    }
)
ALLOWED_EXAMPLE_ACCESS_KEYS = frozenset(
    {
        "AKIAIOSFODNN7EXAMPLE",
        "ASIAIOSFODNN7EXAMPLE",
    }
)
EXAMPLE_EMAIL_DOMAINS = ("example.com", "example.org", "example.net")

# ---------------------------------------------------------------------------
# Compiled patterns
# ---------------------------------------------------------------------------
ACCOUNT_ID_RE = re.compile(r"(?<![\d-])(\d{12})(?![\d-])")
ARN_ACCOUNT_RE = re.compile(r"arn:aws[a-z-]*:[a-z0-9-]+:[a-z0-9-]*:(\d{12}):")
# Long hex strings (git SHAs, sha256 digests, lockfile hashes) can contain
# incidental 12-digit runs; those are not account IDs.
HEX_HASH_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{24,}(?![0-9A-Za-z])")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
ACCESS_KEY_RE = re.compile(
    r"(?<![A-Z0-9])((?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA|ANVA|ASCA)[A-Z0-9]{16})(?![A-Z0-9])"
)
PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE" + r" KEY-----"
)
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
SSO_URL_RE = re.compile(r"https?://[a-z0-9][a-z0-9-]*\.awsapps\.com(?:/[^\s\"'<>)]*)?", re.I)
SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(aws_secret_access_key|aws_session_token|secret_access_key|client_secret|"
    r"refresh_token|access_token|session_token|api[_-]?key|password|private_key)\b"
    r"\s*[=:]\s*[\"']?([A-Za-z0-9_\-./+=]{16,})"
)
ACCESS_KEY_ASSIGN_RE = re.compile(
    r"(?i)\baws_access_key_id\b\s*[=:]\s*[\"']?([A-Z0-9]{16,})"
)
BEARER_RE = re.compile(r"(?i)\bauthorization\s*:\s*bearer\s+([A-Za-z0-9._~+/-]{16,}={0,2})")

FORBIDDEN_DIR_PREFIXES = (
    "artifacts/",
    "config/local/",
    "data/raw/",
    "data/snapshot/",
    "data/curated/",
    "data/plan/",
    "data/qa/",
    "data/kb/",
    "evals/runs/",
    ".aws/",
    ".venv/",
    "infra/cdk.out/",
)
FORBIDDEN_SEGMENTS = ("node_modules/", "cdk.out/", "__pycache__/", ".pytest_cache/", ".ruff_cache/")
FORBIDDEN_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".parquet", ".jsonl")
FORBIDDEN_BASENAMES = {"global-acl.json", "credentials", ".ds_store", "thumbs.db"}
ALLOWED_FORBIDDEN_EXCEPTIONS = {"config/local/.gitkeep"}
# Secrets in scanner-owned documentation examples are still flagged unless the
# value looks like a placeholder.
PLACEHOLDER_PREFIXES = (
    "<",
    "${",
    "{{",
    "%(",
    "your",
    "replace",
    "example",
    "placeholder",
    "redacted",
    "changeme",
    "xxxx",
)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    category: str
    detail: str


def _is_example_email(email: str) -> bool:
    domain = email.rsplit("@", 1)[-1].lower()
    return any(domain == d or domain.endswith("." + d) for d in EXAMPLE_EMAIL_DOMAINS)


def _looks_placeholder(value: str) -> bool:
    low = value.strip().strip("\"'").lower()
    if not low:
        return True
    if low in {k.lower() for k in ALLOWED_EXAMPLE_ACCESS_KEYS}:
        return True
    return low.startswith(PLACEHOLDER_PREFIXES)


def _mask_account(value: str) -> str:
    return f"{value[:2]}...{value[-2:]}"


def _mask_email(value: str) -> str:
    local, _, domain = value.partition("@")
    d0 = domain.split(".")[0]
    return f"{local[:1]}...@{d0[:1]}..."


def _inside_span(spans: list[tuple[int, int]], start: int, end: int) -> bool:
    return any(s <= start and end <= e for s, e in spans)


def is_forbidden_path(rel_path: str) -> str | None:
    """Return a reason if the tracked path must never be committed."""
    p = rel_path.replace("\\", "/")
    if p in ALLOWED_FORBIDDEN_EXCEPTIONS:
        return None
    name = p.rsplit("/", 1)[-1]
    low = name.lower()
    for prefix in FORBIDDEN_DIR_PREFIXES:
        if p.startswith(prefix):
            return f"path under generated/local directory '{prefix}'"
    for seg in FORBIDDEN_SEGMENTS:
        if seg in p:
            return f"path contains build/cache directory '{seg}'"
    if low in FORBIDDEN_BASENAMES:
        return f"forbidden filename '{name}'"
    if low.endswith(FORBIDDEN_SUFFIXES):
        return f"forbidden file type '{Path(name).suffix}'"
    if low == ".env" or (low.startswith(".env.") and low != ".env.example"):
        return ".env files must not be committed"
    if low.endswith(".env.local"):
        return "agentcore/local env files must not be committed"
    return None


def scan_text(rel_path: str, text: str) -> list[Finding]:
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        hex_spans = [(m.start(), m.end()) for m in HEX_HASH_RE.finditer(line)]

        # 12-digit account IDs (bare or inside ARNs)
        for m in ACCOUNT_ID_RE.finditer(line):
            value = m.group(1)
            if value in ALLOWED_EXAMPLE_ACCOUNT_IDS:
                continue
            if _inside_span(hex_spans, m.start(), m.end()):
                continue
            in_arn = bool(ARN_ACCOUNT_RE.search(line[max(0, m.start() - 60) : m.end() + 5]))
            category = "arn-account-id" if in_arn else "account-id"
            findings.append(
                Finding(rel_path, lineno, category, f"non-example account ID {_mask_account(value)}")
            )

        # Emails
        for m in EMAIL_RE.finditer(line):
            email = m.group(0)
            if _is_example_email(email):
                continue
            findings.append(Finding(rel_path, lineno, "email", f"non-example email {_mask_email(email)}"))

        # AWS access key IDs
        for m in ACCESS_KEY_RE.finditer(line):
            key = m.group(1)
            if key in ALLOWED_EXAMPLE_ACCESS_KEYS:
                continue
            findings.append(Finding(rel_path, lineno, "access-key-id", f"{key[:4]}... (redacted)"))

        # PEM private key header
        if PRIVATE_KEY_RE.search(line):
            findings.append(Finding(rel_path, lineno, "private-key", "PEM private key block header"))

        # JWTs
        for _ in JWT_RE.finditer(line):
            findings.append(Finding(rel_path, lineno, "jwt", "JWT-like token (redacted)"))

        # AWS SSO start URLs
        for _ in SSO_URL_RE.finditer(line):
            findings.append(Finding(rel_path, lineno, "sso-url", "AWS SSO start URL (redacted)"))

        # Secret assignments
        for m in SECRET_ASSIGN_RE.finditer(line):
            var, value = m.group(1), m.group(2)
            if _looks_placeholder(value):
                continue
            findings.append(Finding(rel_path, lineno, "secret-assignment", f"{var} = <redacted>"))

        for m in ACCESS_KEY_ASSIGN_RE.finditer(line):
            value = m.group(1)
            if _looks_placeholder(value) or value in ALLOWED_EXAMPLE_ACCESS_KEYS:
                continue
            findings.append(
                Finding(rel_path, lineno, "secret-assignment", "aws_access_key_id = <redacted>")
            )

        for m in BEARER_RE.finditer(line):
            value = m.group(1)
            if _looks_placeholder(value):
                continue
            findings.append(Finding(rel_path, lineno, "bearer-token", "Authorization bearer token (redacted)"))
    return findings


def scan_repository(root: Path) -> list[Finding]:
    root = root.resolve()
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            check=True,
        )
    except FileNotFoundError as exc:  # git not installed
        raise RuntimeError("git executable not found") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"'{root}' is not a git work tree (git ls-files failed): "
            f"{exc.stderr.decode('utf-8', 'replace').strip()}"
        ) from exc

    files = [p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p]
    findings: list[Finding] = []
    for rel in files:
        reason = is_forbidden_path(rel)
        if reason:
            findings.append(Finding(rel, 0, "forbidden-path", reason))
        full = root / rel
        if not full.is_file():
            continue
        try:
            data = full.read_bytes()
        except OSError as exc:
            findings.append(Finding(rel, 0, "unreadable", f"could not read file ({type(exc).__name__})"))
            continue
        # Skip binary files (NUL byte in the first 8 KiB)
        if b"\x00" in data[:8192]:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("utf-8", "replace")
        findings.extend(scan_text(rel, text))
    return findings


def format_findings(findings: list[Finding]) -> str:
    if not findings:
        return "hygiene: OK - no sensitive identifiers, secrets, or forbidden paths in tracked files"
    lines = [f"hygiene: FAILED - {len(findings)} finding(s):"]
    for f in findings:
        loc = f"{f.path}:{f.line}" if f.line else f.path
        lines.append(f"  {loc}: [{f.category}] {f.detail}")
    lines.append("Remove the values/files from tracking, rotate any real secret, and notify the requester.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--root",
        default=str(Path(__file__).resolve().parent.parent),
        help="git repository root to scan (default: acia project root)",
    )
    parser.add_argument("--json", action="store_true", help="emit findings as JSON")
    args = parser.parse_args(argv)
    try:
        findings = scan_repository(Path(args.root))
    except RuntimeError as exc:
        print(f"hygiene: ERROR - {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([asdict(f) for f in findings], indent=2))
    else:
        print(format_findings(findings))
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
