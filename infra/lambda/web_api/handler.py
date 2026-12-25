"""Hosted demo API for the optional ACIA PocWebStack (public-corpus demo only).

Invoked through a private AWS_IAM Lambda Function URL fronted by CloudFront OAC.
No restricted documents and no per-user ACL enforcement are exposed here; the
role can only invoke the three deployed harnesses. Configuration (snapshot
metadata, labels, demo questions, citation map) is bundled next to this file;
harness ARNs are passed via the ACIA_HARNESS_ARNS_JSON environment variable.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import boto3
from botocore.config import Config

CONFIG_PATH = Path(__file__).with_name("hosted_config.json")
MAX_QUESTION_CHARS = 2000
ARM_ALIASES = {
    "a": "model",
    "model": "model",
    "model-only": "model",
    "model_only": "model",
    "b": "kb",
    "kb": "kb",
    "kb-only": "kb",
    "kb_only": "kb",
    "c": "context",
    "context": "context",
    "context-on": "context",
    "context_on": "context",
}
TABLE_NAMES = ("financial_facts", "filings_index", "segment_quarterly", "corporate_events")
HOSTED_BANNER = (
    "Research PoC only - not investment advice. Hosted public-corpus demo mode: "
    "no restricted docs and no per-user ACL enforcement."
)
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
URL_RE = re.compile(r"https?://[^\s<>()\[\]\"']+")
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
S3_RE = re.compile(r"s3://[^\s<>()\[\]\"']+")
DOC_PATH_RE = re.compile(r"(?:public|restricted)/[A-Za-z0-9_./-]+\.md", re.I)
DOC_FILE_RE = re.compile(r"\b[A-Za-z0-9_][A-Za-z0-9_.-]*\.md\b")
TABLE_RE = re.compile(r"\b(?:corp_intel\.)?(financial_facts|filings_index|segment_quarterly|corporate_events)\b", re.I)
S3_KB_URL_RE = re.compile(r"https?://corp-intel-poc-kb-[A-Za-z0-9-]+\.s3[^\s/]*\.amazonaws\.com/([^\s)\]<>\"']+)")
S3_KB_URI_RE = re.compile(r"s3://corp-intel-poc-kb-[A-Za-z0-9-]+/([^\s)\]<>\"']+)")
ARN_RE = re.compile(r"arn:aws[a-z-]*:[^\s\"'`,;)\]]+")
ACCOUNT_RE = re.compile(r"(?<![0-9A-Za-z])(\d{12})(?![0-9A-Za-z])")
ALLOWED_ACCOUNTS = {"111122223333", "123456789012", "012345678901", "210987654321"}

_CFG_CACHE: dict[str, Any] | None = None


def _load_config() -> dict[str, Any]:
    global _CFG_CACHE
    if _CFG_CACHE is None:
        data: dict[str, Any] = {}
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        _CFG_CACHE = data if isinstance(data, dict) else {}
    return _CFG_CACHE


def _redact(text: str) -> str:
    text = ARN_RE.sub("<arn>", str(text or ""))

    def acct(m: re.Match[str]) -> str:
        return m.group(1) if m.group(1) in ALLOWED_ACCOUNTS else "<account-id>"

    text = ACCOUNT_RE.sub(acct, text)
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "<email>", text)
    return text


def normalize_arm(value: Any, arms: list[dict[str, Any]], default_arm: str = "context") -> str:
    token = str(value or default_arm).strip().lower()
    key = ARM_ALIASES.get(token, token)
    valid = {a.get("key") for a in arms}
    if key not in valid:
        raise ValueError(f"unknown arm '{value}'; available: {', '.join(sorted(str(v) for v in valid))}")
    return key


def normalize_model(model: Any, default_model: str) -> str | None:
    if model is None:
        return None
    text = str(model).strip()
    if not text:
        return None
    if not MODEL_ID_RE.fullmatch(text):
        raise ValueError("model override contains unsupported characters or is too long")
    return None if text == default_model else text


def _norm_url(url: str) -> str:
    url = str(url or "").strip().rstrip(".,;:)")
    try:
        parsed = urlsplit(url)
    except ValueError:
        return url.lower()
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return f"{host}{unquote(parsed.path or '').lower().rstrip('/')}"


class _Index:
    def __init__(self, cfg: dict[str, Any]):
        self.docs: dict[str, dict[str, Any]] = {}
        self.basenames: dict[str, dict[str, Any]] = {}
        self.urls: set[str] = set()
        for doc_id, item in (cfg.get("docs") or {}).items():
            if not isinstance(item, dict):
                continue
            key = str(doc_id).lower()
            entry = {"doc_id": key, "url": item.get("url"), "title": item.get("title") or key.rsplit("/", 1)[-1]}
            self.docs[key] = entry
            self.basenames[key.rsplit("/", 1)[-1]] = entry
            if entry["url"]:
                self.urls.add(_norm_url(entry["url"]))
        self.tables = {str(t).lower() for t in (cfg.get("tables") or TABLE_NAMES)}

    @staticmethod
    def _doc_path(value: str) -> str:
        text = str(value or "")
        if text.startswith("s3://"):
            parts = text.split("/", 3)
            if len(parts) >= 4:
                text = parts[3]
        elif text.startswith(("http://", "https://")):
            text = unquote(urlsplit(text).path or "").lstrip("/")
            if text.startswith("corp-intel-poc-kb-") and "/" in text:
                text = text.split("/", 1)[1]
        m = DOC_PATH_RE.search(text)
        return m.group(0).lower() if m else ""

    def lookup(self, value: str) -> dict[str, Any] | None:
        key = self._doc_path(value) or _doc_path_simple(value)
        if key in self.docs:
            return self.docs[key]
        base = key.rsplit("/", 1)[-1].lower()
        if base in self.basenames:
            return self.basenames[base]
        if value:
            return None
        return None


def _doc_path_simple(value: str) -> str:
    text = str(value or "").strip()
    if text.startswith("s3://"):
        parts = text.split("/", 3)
        if len(parts) >= 4:
            text = parts[3]
    elif text.startswith(("http://", "https://")):
        text = unquote(urlsplit(text).path or "").lstrip("/")
        if text.startswith("corp-intel-poc-kb-") and "/" in text:
            text = text.split("/", 1)[1]
    m = DOC_PATH_RE.search(text)
    if m:
        return m.group(0).lower()
    return text.lstrip("/").lower()


class _Citations:
    def __init__(self, index: _Index):
        self.index = index
        self.items: list[dict[str, Any]] = []
        self.seen: set[tuple[str, str]] = set()

    def add(self, *, kind: str, title: str | None = None, url: str | None = None, doc_id: str | None = None,
            source: str = "tool", verified: bool | None = None, snippet: str | None = None) -> None:
        if kind == "concept" and not _is_meaningful_concept(str(title or "")):
            return
        clean_url = str(url or "").strip() or None
        lookup = self.index.lookup(doc_id or clean_url or "") if (doc_id or clean_url) else None
        if lookup and kind == "document":
            doc_id = lookup["doc_id"]
            clean_url = clean_url or lookup.get("url")
            title = title or lookup["title"]
            if verified is None:
                verified = bool(lookup.get("url"))
        if verified is None:
            if kind == "table":
                verified = str(title or "").lower().split(".")[-1] in self.index.tables
            elif kind == "url":
                verified = bool(clean_url) and _norm_url(clean_url) in self.index.urls
            elif kind == "document":
                verified = bool(lookup and lookup.get("url"))
            else:
                verified = source == "tool"
        if not title:
            title = (lookup or {}).get("title") or (doc_id.rsplit("/", 1)[-1] if doc_id else None) or clean_url or kind
        key_value = (clean_url or doc_id or str(title)).lower()
        dedupe = (kind, key_value)
        if dedupe in self.seen:
            return
        self.seen.add(dedupe)
        item: dict[str, Any] = {
            "kind": kind,
            "title": _redact(str(title))[:300],
            "url": clean_url if clean_url and clean_url.lower().startswith(("http://", "https://")) else None,
            "doc_id": doc_id,
            "source": source,
            "verified": bool(verified),
        }
        if snippet:
            item["snippet"] = _redact(str(snippet))[:240]
        self.items.append(item)

    def finalize(self) -> list[dict[str, Any]]:
        counts: dict[str, int] = {}
        out: list[dict[str, Any]] = []
        for item in self.items:
            kind = str(item.get("kind") or "reference")
            if counts.get(kind, 0) >= int(_CITATION_LIMITS.get(kind, 4)):
                continue
            counts[kind] = counts.get(kind, 0) + 1
            out.append(item)
        return out


def _walk(obj: Any):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def _decode_node(value: str) -> str:
    text = unquote(str(value or ""))
    for prefix in ("ontology-schema:", "concept:", "class:", "iri:"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    if "#" in text:
        text = text.rsplit("#", 1)[1]
    return text.strip() or "concept"


def _parse_json_blobs(content: str) -> list[Any]:
    text = (content or "").strip()
    if not text:
        return []
    candidates = [text]
    if not text.startswith(("{", "[")):
        indices = [i for i in (text.find("{"), text.find("[")) if i >= 0]
        if indices:
            start = min(indices)
            end = max(text.rfind("}"), text.rfind("]"))
            if end > start:
                candidates.append(text[start:end + 1])
    for cand in candidates:
        try:
            return [json.loads(cand)]
        except ValueError:
            continue
    return []


def extract_citations(answer: str, tool_results: list[str], index: _Index, *, include_tool: bool = True) -> list[dict[str, Any]]:
    c = _Citations(index)
    text = answer or ""
    link_spans: list[tuple[int, int]] = []
    for m in MD_LINK_RE.finditer(text):
        label, url = m.group(1).strip(), m.group(2).strip()
        doc = index.lookup(url)
        if doc:
            c.add(kind="document", title=label or doc["title"], url=doc.get("url") or url, doc_id=doc["doc_id"], source="answer", verified=True)
        else:
            c.add(kind="url", title=label or url, url=url, source="answer")
        link_spans.append((m.start(), m.end()))
    for m in URL_RE.finditer(text):
        if any(s <= m.start() and m.end() <= e for s, e in link_spans):
            continue
        url = m.group(0).rstrip(".,;:)")
        doc = index.lookup(url)
        if doc:
            c.add(kind="document", title=doc["title"], url=doc.get("url") or url, doc_id=doc["doc_id"], source="answer", verified=True)
        else:
            c.add(kind="url", title=url, url=url, source="answer")
    for m in DOC_PATH_RE.finditer(text):
        doc = index.lookup(m.group(0))
        if doc:
            c.add(kind="document", title=doc["title"], url=doc.get("url"), doc_id=doc["doc_id"], source="answer", verified=True)
    for m in DOC_FILE_RE.finditer(text):
        doc = index.lookup(m.group(0))
        if doc:
            c.add(kind="document", title=doc["title"], url=doc.get("url"), doc_id=doc["doc_id"], source="answer", verified=True)
    for m in TABLE_RE.finditer(text):
        name = m.group(1).lower()
        c.add(kind="table", title=f"corp_intel.{name}", source="answer", verified=name in index.tables)
    if not include_tool:
        return c.finalize()
    for content in tool_results:
        for root in _parse_json_blobs(content):
            for obj in _walk(root):
                meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
                candidates: list[str] = []
                for key in ("documentId", "document_id", "doc_id"):
                    if isinstance(obj.get(key), str):
                        candidates.append(obj[key])
                loc = obj.get("location")
                if isinstance(loc, dict) and isinstance(loc.get("s3Location"), dict) and loc["s3Location"].get("uri"):
                    candidates.append(str(loc["s3Location"]["uri"]))
                if isinstance(obj.get("source_url"), str):
                    candidates.append(obj["source_url"])
                if isinstance(meta.get("_source_uri"), str):
                    candidates.append(str(meta["_source_uri"]))
                for cand in candidates:
                    doc = index.lookup(cand)
                    if doc:
                        content_obj = obj.get("content")
                        snippet = None
                        if isinstance(content_obj, dict) and isinstance(content_obj.get("text"), str):
                            snippet = content_obj["text"][:200]
                        c.add(kind="document", title=str(meta.get("_document_title") or doc["title"]),
                              url=doc.get("url") or (obj.get("source_url") if str(obj.get("source_url") or "").startswith("http") else None),
                              doc_id=doc["doc_id"], source="tool", verified=bool(doc.get("url")), snippet=snippet)
                        break
                for key in ("nodeId", "node_id"):
                    val = obj.get(key)
                    if isinstance(val, str) and val and not val.startswith(("arn:", "<")):
                        c.add(kind="concept", title=_decode_node(val), source="tool", verified=True)
                for key in ("edgeId", "codeId"):
                    val = obj.get(key)
                    if isinstance(val, str) and val and not val.startswith(("arn:", "<")):
                        m = TABLE_RE.search(val)
                        if m:
                            c.add(kind="table", title=f"corp_intel.{m.group(1).lower()}", source="tool")
                        elif key == "codeId":
                            c.add(kind="reference", title=unquote(val).rsplit("/", 1)[-1][:120], source="tool", verified=True)
        for m in DOC_PATH_RE.finditer(content):
            doc = index.lookup(m.group(0))
            if doc:
                c.add(kind="document", title=doc["title"], url=doc.get("url"), doc_id=doc["doc_id"], source="tool")
    return c.finalize()


def sanitize_answer(answer: str, index: _Index) -> str:
    def repl(match: re.Match[str]) -> str:
        key = unquote(match.group(1))
        doc = index.lookup(key)
        if doc and doc.get("url"):
            return doc["url"]
        return f"<kb-doc>/{key}"

    text = S3_KB_URL_RE.sub(repl, str(answer or ""))
    text = S3_KB_URI_RE.sub(repl, text)
    return _redact(text)


def _tool_result_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif "content" in item:
                    parts.append(_tool_result_text(item["content"]))
        return "".join(parts)
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        if "content" in content:
            return _tool_result_text(content["content"])
        return json.dumps(content)
    return str(content)


def parse_stream(stream, started: float) -> dict[str, Any]:
    text_parts: list[str] = []
    tool_results: dict[int, list[str]] = {}
    tool_calls: list[dict[str, Any]] = []
    by_block: dict[int, dict[str, Any]] = {}
    stop_reasons: list[str] = []
    usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    runtime_errors: list[dict[str, Any]] = []
    harness_latency_ms = 0
    for event in stream:
        if not isinstance(event, dict):
            continue
        for key, value in event.items():
            if key == "contentBlockStart":
                block = value or {}
                idx = block.get("contentBlockIndex")
                start = block.get("start") or {}
                if isinstance(start, dict) and "toolUse" in start:
                    tu = start.get("toolUse") or {}
                    call = {"name": tu.get("name"), "toolUseId": tu.get("toolUseId"), "contentBlockIndex": idx, "parts": []}
                    tool_calls.append(call)
                    if isinstance(idx, int):
                        by_block[idx] = call
                elif isinstance(start, dict) and "toolResult" in start:
                    tr = start.get("toolResult") or {}
                    if isinstance(idx, int):
                        tool_results.setdefault(idx, []).append(_tool_result_text(tr.get("content")))
            elif key == "contentBlockDelta":
                block = value or {}
                idx = block.get("contentBlockIndex")
                delta = block.get("delta") or {}
                if isinstance(delta, dict):
                    if delta.get("text"):
                        text_parts.append(str(delta["text"]))
                    if "toolUse" in delta and isinstance(idx, int) and idx in by_block:
                        by_block[idx]["parts"].append(str((delta.get("toolUse") or {}).get("input") or ""))
                    if "toolResult" in delta and isinstance(idx, int):
                        tool_results.setdefault(idx, []).append(_tool_result_text(delta.get("toolResult")))
            elif key == "messageStop":
                stop_reasons.append((value or {}).get("stopReason"))
            elif key == "metadata":
                u = (value or {}).get("usage") or {}
                usage["input_tokens"] += int(u.get("inputTokens") or 0)
                usage["output_tokens"] += int(u.get("outputTokens") or 0)
                usage["total_tokens"] += int(u.get("totalTokens") or 0)
                harness_latency_ms += int(((value or {}).get("metrics") or {}).get("latencyMs") or 0)
            elif key in ("runtimeClientError", "internalServerException", "validationException"):
                runtime_errors.append({"kind": key, "detail": _redact(str(value))[:400]})
    for call in tool_calls:
        raw = "".join(call.pop("parts", []))
        try:
            call["input"] = json.loads(raw) if raw.strip() else {}
        except ValueError:
            call["input"] = None
    answer = "".join(text_parts)
    fatal = any(s in ("timeout_exceeded", "max_iterations_exceeded") for s in stop_reasons)
    completed = bool(answer.strip()) and not runtime_errors and not fatal
    return {
        "text": answer,
        "tool_calls": tool_calls,
        "tool_results": ["".join(parts) for _idx, parts in sorted(tool_results.items())],
        "stop_reasons": stop_reasons,
        "usage": usage,
        "harness_latency_ms": harness_latency_ms,
        "runtime_errors": runtime_errors,
        "completed": completed,
        "timed_out": fatal,
        "latency_ms": int((time.time() - started) * 1000),
    }


def _response(status: int, payload: Any) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json; charset=utf-8", "cache-control": "no-store"},
        "body": json.dumps(payload, ensure_ascii=False),
    }


def _body(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        import base64

        raw = base64.b64decode(raw).decode("utf-8", "replace")
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _harness_arns() -> dict[str, str]:
    try:
        data = json.loads(_env("ACIA_HARNESS_ARNS_JSON", "{}"))
    except ValueError:
        data = {}
    return {str(k): str(v) for k, v in data.items() if k and v} if isinstance(data, dict) else {}


_ABSTAIN_PATTERNS = (
    "not available",
    "not in the snapshot",
    "not in the corpus",
    "not included",
    "cannot",
    "can't",
    "can not",
    "unable to",
    "not disclosed",
    "does not disclose",
    "does not provide",
    "do not have access",
    "don't have access",
    "out of scope",
    "outside the scope",
    "not part of the snapshot",
    "not in the available",
    "no stock price",
    "no closing",
    "can't verify",
    "cannot verify",
    "can't provide",
    "cannot provide",
    "contains no",
    "no information",
)
_STRONG_ABSTAIN_PATTERNS = {
    "not available",
    "not in the snapshot",
    "not in the corpus",
    "not included",
    "not disclosed",
    "does not disclose",
    "do not have access",
    "don't have access",
    "out of scope",
    "outside the scope",
    "not part of the snapshot",
    "not in the available",
    "no stock price",
    "no closing",
    "contains no",
    "no information",
}


def _looks_like_abstention(answer: str, *, has_citations: bool = False) -> bool:
    low = (answer or "").lower().replace("\u2019", "'").replace("\u2018", "'")
    matched = [p for p in _ABSTAIN_PATTERNS if p in low]
    if not matched:
        return False
    if any(p in _STRONG_ABSTAIN_PATTERNS for p in matched):
        return True
    return not has_citations


def _is_meaningful_concept(title: str) -> bool:
    text = str(title or "").strip()
    if not text or len(text) < 3 or len(text) > 80:
        return False
    if text.startswith(("corp-intel-", "<", "http")) or text.lower().endswith(".md"):
        return False
    if any(ch in text for ch in (":", "/", "\\", "\n", "\t")):
        return False
    if re.search(r"[0-9a-f]{8,}", text.lower()) and "_" not in text:
        return False
    if "_" in text and "." in text:
        return False
    if not text[0].isalpha():
        return False
    if text.islower() and " " not in text:
        return False
    return True


_CITATION_LIMITS = {"document": 6, "table": 4, "concept": 3, "url": 4, "reference": 2}


def _env(name: str, default: str = "") -> str:
    import os

    return os.environ.get(name, default)


def _invoke(arn: str, question: str, model_override: str | None, region: str) -> dict[str, Any]:
    client = boto3.client(
        "bedrock-agentcore",
        region_name=region,
        config=Config(read_timeout=105, connect_timeout=5, retries={"max_attempts": 1}),
    )
    kwargs: dict[str, Any] = {
        "harnessArn": arn,
        "runtimeSessionId": str(uuid.uuid4()),
        "messages": [{"role": "user", "content": [{"text": question}]}],
    }
    if model_override:
        kwargs["model"] = {"bedrockModelConfig": {"modelId": model_override}}
    started = time.time()
    try:
        resp = client.invoke_harness(**kwargs)
        return parse_stream(resp["stream"], started)
    except Exception as exc:  # noqa: BLE001 - record a sanitized error for the UI
        return {
            "text": "",
            "tool_calls": [],
            "tool_results": [],
            "stop_reasons": [],
            "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            "harness_latency_ms": 0,
            "runtime_errors": [],
            "completed": False,
            "timed_out": "Timeout" in type(exc).__name__ or "timeout" in str(exc).lower(),
            "latency_ms": int((time.time() - started) * 1000),
            "error": {"type": type(exc).__name__, "message": _redact(str(exc))[:500]},
        }


def _result_for_arm(
    *,
    cfg: dict[str, Any],
    index: _Index,
    arm_key: str,
    arm: dict[str, Any],
    question: str,
    model_override: str | None,
    default_model: str,
    parsed: dict[str, Any],
    arn: str | None,
) -> dict[str, Any]:
    answer = sanitize_answer(parsed.get("text") or "", index)
    answer_citations = extract_citations(answer, [], index, include_tool=False) if answer else []
    abstention = _looks_like_abstention(answer, has_citations=bool(answer_citations)) if answer else False
    if not answer:
        citations = []
    elif abstention:
        citations = answer_citations
    else:
        citations = extract_citations(answer, parsed.get("tool_results") or [], index)
    calls = parsed.get("tool_calls") or []
    names: list[str] = []
    for call in calls:
        name = call.get("name")
        if name and name not in names:
            names.append(str(name))
    usage = parsed.get("usage") or {}
    error = parsed.get("error")
    return {
        "arm": arm_key,
        "arm_label": arm.get("label") or arm_key,
        "harness": arm.get("harness"),
        "harness_version": None,
        "model_id": model_override or default_model,
        "model_override": bool(model_override),
        "question": question,
        "answer": answer,
        "citations": citations,
        "latency_ms": int(parsed.get("latency_ms") or 0),
        "harness_latency_ms": int(parsed.get("harness_latency_ms") or 0),
        "tokens": {
            "input": int(usage.get("input_tokens") or 0),
            "output": int(usage.get("output_tokens") or 0),
            "total": int(usage.get("total_tokens") or 0),
            "cache_read": 0,
            "cache_write": 0,
        },
        "tool_calls": names,
        "tool_call_count": len(calls),
        "stop_reasons": parsed.get("stop_reasons") or [],
        "completed": bool(parsed.get("completed")),
        "ok": bool(parsed.get("completed")) and not error,
        "timed_out": bool(parsed.get("timed_out")),
        "abstention_suspected": abstention,
        "error": error,
        "attempt_count": 1,
        "harness_arn": None if arn is None else "configured",
    }


def _clean_cfg() -> dict[str, Any]:
    cfg = _load_config()
    arms = cfg.get("arms") if isinstance(cfg.get("arms"), list) else []
    models = cfg.get("models") if isinstance(cfg.get("models"), list) else []
    default_model = str(cfg.get("default_model") or "global.amazon.ergo-1.0")
    default_arm = str(cfg.get("default_arm") or "context")
    return {
        "snapshot_id": str(cfg.get("snapshot_id") or "2026-12-19"),
        "as_of_date": str(cfg.get("as_of_date") or "2026-12-19"),
        "default_model": default_model,
        "default_arm": default_arm,
        "models": models,
        "arms": arms,
        "demo_questions": cfg.get("demo_questions") or [],
    }


def status_payload() -> dict[str, Any]:
    cfg = _clean_cfg()
    arns = _harness_arns()
    return {
        "deployed": all(str(a.get("key")) in arns for a in cfg["arms"]) and bool(cfg["arms"]),
        "snapshot_id": cfg["snapshot_id"],
        "as_of_date": cfg["as_of_date"],
        "region": _env("ACIA_REGION", "us-east-1"),
        "default_model": cfg["default_model"],
        "models": cfg["models"],
        "arms": [{"key": a.get("key"), "label": a.get("label"), "harness": a.get("harness"), "default": a.get("key") == cfg["default_arm"]} for a in cfg["arms"]],
        "default_arm": cfg["default_arm"],
        "banner": HOSTED_BANNER,
        "auth_mode": "hosted-public-corpus-demo-no-acl",
        "hosted": True,
        "demo_questions": cfg["demo_questions"],
        "missing": [] if arns else ["harness ARNs"],
        "kb_sync": {},
        "max_question_chars": MAX_QUESTION_CHARS,
    }


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:  # noqa: ARG001
    ctx = (event.get("requestContext") or {}).get("http") or {}
    method = str(ctx.get("method") or "GET").upper()
    path = str(event.get("rawPath") or event.get("path") or "/")
    if method == "GET" and path == "/api/health":
        return _response(200, {"ok": True, "hosted": True})
    if method == "GET" and path == "/api/status":
        return _response(200, status_payload())
    if method == "POST" and path in ("/api/ask", "/api/compare"):
        return _handle_ask(path, _body(event))
    return _response(404, {"detail": "not found"})


def _handle_ask(path: str, body: dict[str, Any]) -> dict[str, Any]:
    cfg = _clean_cfg()
    index = _Index(_load_config())
    arms_by_key = {str(a.get("key")): a for a in cfg["arms"] if isinstance(a, dict)}
    question = str(body.get("question") or "").strip()
    if not question:
        return _response(400, {"detail": "question must not be empty"})
    if len(question) > MAX_QUESTION_CHARS:
        return _response(400, {"detail": f"question is too long (max {MAX_QUESTION_CHARS} characters)"})
    try:
        if path == "/api/ask":
            arm_key = normalize_arm(body.get("arm"), cfg["arms"], cfg["default_arm"])
            arm_keys = [arm_key]
        else:
            raw = body.get("arms")
            if raw is None or raw == "all":
                arm_keys = [str(a.get("key")) for a in cfg["arms"]]
            elif isinstance(raw, str):
                arm_keys = [normalize_arm(p, cfg["arms"], cfg["default_arm"]) for p in raw.split(",") if p.strip()]
            elif isinstance(raw, list):
                arm_keys = [normalize_arm(p, cfg["arms"], cfg["default_arm"]) for p in raw]
            else:
                raise ValueError("arms must be a list, comma string, or all")
            seen: list[str] = []
            for key in arm_keys:
                if key not in seen:
                    seen.append(key)
            arm_keys = seen
            if not arm_keys:
                raise ValueError("at least one arm is required")
        model_override = normalize_model(body.get("model"), cfg["default_model"])
    except ValueError as exc:
        return _response(400, {"detail": str(exc)})
    arns = _harness_arns()
    missing = [k for k in arm_keys if not arns.get(k)]
    if missing:
        return _response(503, {"detail": f"harness ARN not configured for arm(s): {', '.join(missing)}"})
    region = _env("ACIA_REGION", "us-east-1")
    results: list[dict[str, Any]] = []
    for key in arm_keys:
        arm = arms_by_key.get(key) or {"key": key, "label": key}
        parsed = _invoke(str(arns[key]), question, model_override, region)
        result = _result_for_arm(
            cfg=_load_config(),
            index=index,
            arm_key=key,
            arm=arm,
            question=question,
            model_override=model_override,
            default_model=cfg["default_model"],
            parsed=parsed,
            arn=arns[key],
        )
        result.pop("harness_arn", None)
        results.append(result)
    if path == "/api/ask":
        return _response(200, {"question": question, "snapshot_id": cfg["snapshot_id"], "as_of_date": cfg["as_of_date"], "result": results[0], "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    return _response(200, {
        "question": question,
        "arms": arm_keys,
        "snapshot_id": cfg["snapshot_id"],
        "as_of_date": cfg["as_of_date"],
        "default_model": cfg["default_model"],
        "results": results,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
