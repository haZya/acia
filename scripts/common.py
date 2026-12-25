"""Shared helpers for ACIA data-pipeline scripts.

Local-only values (SEC contact email, AWS profile, ACL role->email mapping) are
read from environment variables or the gitignored ``config/local/`` directory and
are never written to tracked files or printed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

import requests
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"
LOCAL_DIR = CONFIG_DIR / "local"
DEPLOYMENT_STATUS_REL = Path("artifacts") / "deployment-status.json"

EXAMPLE_EMAIL_DOMAINS = ("example.com", "example.org", "example.net")
_SECRET_PATTERNS = (
    re.compile(r"(?i)(aws_secret_access_key|aws_session_token|secret_access_key|password|private_key)\s*[=:]\s*\S+"),
)


# ---------------------------------------------------------------------------
# Time / hashing / JSON helpers
# ---------------------------------------------------------------------------
def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_utc() -> date:
    return datetime.now(timezone.utc).date()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def write_json(path: Path, obj: Any, *, indent: int = 2) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=indent, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def write_text(path: Path, text: str) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(path)
    return path


def load_yaml(path: Path) -> Any:
    with Path(path).open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def load_config(name: str) -> Any:
    """Load config/<name> (with or without .yaml)."""
    filename = name if name.endswith((".yaml", ".yml")) else f"{name}.yaml"
    return load_yaml(CONFIG_DIR / filename)


def load_local_config() -> dict[str, Any]:
    """Load gitignored config/local/aciaconfig.yaml if present."""
    path = LOCAL_DIR / "aciaconfig.yaml"
    if not path.exists():
        return {}
    data = load_yaml(path)
    return data if isinstance(data, dict) else {}


def read_deployment_status(root: Path = PROJECT_ROOT) -> dict[str, Any]:
    """Read local deployment marker written by up/teardown/agentcore_deploy.

    Missing marker (legacy artifacts) returns an empty dict; callers fall back
    to inspecting artifacts/agentcore-state.json.
    """
    path = Path(root) / DEPLOYMENT_STATUS_REL
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def write_deployment_status(root: Path = PROJECT_ROOT, **updates: Any) -> dict[str, Any]:
    """Merge fields into the local deployment marker (untracked artifacts/)."""
    current = read_deployment_status(root)
    current.update(updates)
    current["updated_at"] = utc_now()
    write_json(Path(root) / DEPLOYMENT_STATUS_REL, current)
    return current


def mark_deployment_active(root: Path = PROJECT_ROOT, **updates: Any) -> dict[str, Any]:
    status = read_deployment_status(root)
    status.update(updates)
    status["deployed"] = True
    status.pop("torn_down_at", None)
    return write_deployment_status(root, **status)


def mark_deployment_torn_down(root: Path = PROJECT_ROOT, **updates: Any) -> dict[str, Any]:
    status = read_deployment_status(root)
    status.update(updates)
    status["deployed"] = False
    status["agentcore"] = False
    status["hosted_ui"] = False
    status["torn_down_at"] = utc_now()
    return write_deployment_status(root, **status)


# ---------------------------------------------------------------------------
# Local-only values (never logged / committed)
# ---------------------------------------------------------------------------
def get_sec_contact_email() -> str:
    """Return the SEC contact email from env or gitignored local config."""
    email = os.environ.get("ACIA_SEC_CONTACT_EMAIL")
    if not email:
        local = load_local_config()
        email = local.get("sec_contact_email")
    if not email:
        legacy = LOCAL_DIR / "sec-contact.txt"
        if legacy.exists():
            email = legacy.read_text(encoding="utf-8").strip()
    if not email:
        raise RuntimeError(
            "SEC contact email is not configured. Set ACIA_SEC_CONTACT_EMAIL or add "
            "sec_contact_email to gitignored config/local/aciaconfig.yaml."
        )
    email = str(email).strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", email):
        raise RuntimeError("SEC contact email does not look like a valid email address.")
    return email


def sec_user_agent() -> str:
    return f"ACIA-PoC-Research {get_sec_contact_email()}"


def resolve_aws_profile(cli_profile: str | None = None) -> str | None:
    """Resolve the AWS profile without ever logging its value."""
    if cli_profile:
        return cli_profile
    env = os.environ.get("AWS_PROFILE")
    if env:
        return env
    local = load_local_config()
    profile = local.get("aws_profile")
    if profile:
        return str(profile)
    path = LOCAL_DIR / "aws-operator-profile"
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    return None


def make_boto3_session(region: str, profile: str | None = None):
    import boto3

    resolved = resolve_aws_profile(profile)
    if resolved:
        return boto3.Session(profile_name=resolved, region_name=region)
    return boto3.Session(region_name=region)


def is_example_email(email: str) -> bool:
    domain = email.rsplit("@", 1)[-1].lower()
    return any(domain == d or domain.endswith("." + d) for d in EXAMPLE_EMAIL_DOMAINS)


def load_acl_roles(path: Path | None = None) -> dict[str, str]:
    """Load the untracked logical role -> email mapping.

    Accepted YAML shapes:
        roles: {analyst: ..., lead: ...}
    or flat {analyst: ..., lead: ...}.
    """
    mapping_path = Path(path) if path else LOCAL_DIR / "acl-users.yaml"
    if not mapping_path.exists():
        raise FileNotFoundError(
            f"missing ACL role mapping {mapping_path}; copy config/acl-users.example.yaml "
            "to config/local/acl-users.yaml (gitignored) and fill in local values"
        )
    data = load_yaml(mapping_path) or {}
    roles = data.get("roles", data) if isinstance(data, dict) else {}
    out: dict[str, str] = {}
    for role in ("analyst", "lead"):
        email = roles.get(role) if isinstance(roles, dict) else None
        if not email or not isinstance(email, str):
            raise ValueError(f"ACL role '{role}' is missing an email in the local mapping")
        out[role] = email.strip()
    return out


def scrub_emails(text: str) -> str:
    """Replace any email-looking token with <email> for safe logs."""
    return re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "<email>", text)


def scrub_secrets(text: str) -> str:
    text = scrub_emails(text)
    for pat in _SECRET_PATTERNS:
        text = pat.sub(lambda m: m.group(0).split("=")[0].split(":")[0] + "=<redacted>", text)
    return text


def redact_aws_text(text: str) -> str:
    """Redact ARNs and non-example 12-digit account IDs from console/log text."""
    allowed = {"111122223333", "123456789012", "012345678901", "210987654321"}
    text = re.sub(r"arn:aws[a-z-]*:[^\s\"'`,;)\]]+", "<arn>", text)

    def _acct(m):
        value = m.group(1)
        return value if value in allowed else "<account-id>"

    # Match a standalone 12-digit run, including inside hyphenated names such
    # as corp-intel-poc-kb-<account>-us-east-1, but not inside alphanumeric
    # hex IDs or hashes.
    text = re.sub(r"(?<![0-9A-Za-z])(\d{12})(?![0-9A-Za-z])", _acct, text)
    return scrub_secrets(text)


def assert_no_real_emails(obj: Any, *, allow_examples: bool = False) -> None:
    """Defensive check for objects about to be written to tracked/sanitized files."""
    blob = json.dumps(obj) if not isinstance(obj, str) else obj
    for match in re.finditer(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", blob):
        email = match.group(0)
        if allow_examples and is_example_email(email):
            continue
        raise ValueError(f"refusing to write object containing an email address ({email[:1]}...)")


# ---------------------------------------------------------------------------
# HTTP with rate limiting and retries
# ---------------------------------------------------------------------------
class RateLimiter:
    def __init__(self, max_per_second: float):
        if max_per_second <= 0:
            raise ValueError("max_per_second must be positive")
        self.min_interval = 1.0 / float(max_per_second)
        self._last = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        delta = now - self._last
        if delta < self.min_interval:
            time.sleep(self.min_interval - delta)
        self._last = time.monotonic()


@dataclass
class HttpResult:
    url: str
    status_code: int
    content: bytes
    content_type: str
    retrieved_at: str

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    @property
    def sha256(self) -> str:
        return sha256_bytes(self.content)


class PoliteHttpClient:
    """Small requests wrapper: rate limit, descriptive UA, retry/backoff."""

    def __init__(
        self,
        *,
        user_agent: str,
        max_per_second: float = 8.0,
        retry_attempts: int = 3,
        backoff_seconds: float = 1.5,
        timeout: float = 45.0,
        accept: str = "*/*",
    ):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": user_agent, "Accept": accept})
        self.limiter = RateLimiter(max_per_second)
        self.retry_attempts = max(1, int(retry_attempts))
        self.backoff_seconds = float(backoff_seconds)
        self.timeout = timeout
        self.request_log: list[dict[str, Any]] = []

    def get(self, url: str, *, allow_status: Iterable[int] = (200,)) -> HttpResult:
        allow = set(allow_status)
        last_exc: Exception | None = None
        for attempt in range(1, self.retry_attempts + 1):
            self.limiter.wait()
            try:
                resp = self.session.get(url, timeout=self.timeout)
            except requests.RequestException as exc:  # network error -> retry
                last_exc = exc
                self.request_log.append({"url": url, "attempt": attempt, "error": type(exc).__name__})
                if attempt < self.retry_attempts:
                    time.sleep(self.backoff_seconds * (2 ** (attempt - 1)))
                    continue
                raise
            self.request_log.append({"url": url, "attempt": attempt, "status": resp.status_code})
            if resp.status_code in allow:
                return HttpResult(
                    url=url,
                    status_code=resp.status_code,
                    content=resp.content,
                    content_type=resp.headers.get("Content-Type", ""),
                    retrieved_at=utc_now(),
                )
            retryable = resp.status_code == 429 or 500 <= resp.status_code < 600
            if retryable and attempt < self.retry_attempts:
                retry_after = resp.headers.get("Retry-After")
                delay = self.backoff_seconds * (2 ** (attempt - 1))
                if retry_after and retry_after.isdigit():
                    delay = max(delay, float(retry_after))
                time.sleep(delay)
                continue
            # Non-retryable or exhausted: return result so caller can log status/hash.
            return HttpResult(
                url=url,
                status_code=resp.status_code,
                content=resp.content,
                content_type=resp.headers.get("Content-Type", ""),
                retrieved_at=utc_now(),
            )
        if last_exc:
            raise last_exc
        raise RuntimeError("unreachable")


# ---------------------------------------------------------------------------
# Misc parsing helpers
# ---------------------------------------------------------------------------
def accession_no_dashes(accession: str) -> str:
    return accession.replace("-", "")


def sec_archive_url(cik: str, accession: str, filename: str) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession_no_dashes(accession)}/{filename}"


def slugify(text: str, max_len: int = 80) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:max_len].rstrip("-")


def kb_slug(slug: str, max_len: int = 72) -> str:
    """Shorten long URL slugs deterministically for KB document filenames."""
    if len(slug) <= max_len:
        return slug
    digest = hashlib.sha1(slug.encode("utf-8")).hexdigest()[:8]
    base = slug[: max_len - 9].rstrip("-")
    return f"{base}-{digest}"


def kb_doc_id_for_press(*, source_system: str, published_date: str, slug: str) -> str:
    kind = "press" if source_system == "PRESS" else "news"
    return f"public/{kind}/{published_date[:4]}/{published_date}_{kb_slug(slug)}.md"


def url_section(url: str) -> str:
    parsed = urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]
    return parts[0] if parts else ""


def parse_iso_date(value: str) -> date:
    return date.fromisoformat(value)


def ensure_utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
