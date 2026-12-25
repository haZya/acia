"""Human-readable terminal rendering for the ACIA CLI."""
from __future__ import annotations

import shutil
import textwrap
from typing import Any


def _fmt_ms(ms: Any) -> str:
    try:
        value = int(ms or 0)
    except (TypeError, ValueError):
        return "n/a"
    if value >= 1000:
        return f"{value / 1000:.1f}s"
    return f"{value}ms"


def _fmt_tokens(tokens: dict[str, Any] | None) -> str:
    t = tokens or {}
    return f"in {int(t.get('input') or 0):,} / out {int(t.get('output') or 0):,} / total {int(t.get('total') or 0):,}"


def _fmt_tool_calls(result: dict[str, Any]) -> str:
    count = int(result.get("tool_call_count") or 0)
    names = result.get("tool_calls") or []
    if not count:
        return "0"
    if names:
        return f"{count} ({', '.join(str(n) for n in names)})"
    return str(count)


def _fmt_error(error: Any) -> str:
    if not error:
        return ""
    if isinstance(error, dict):
        code = f" [{error.get('code')}]" if error.get("code") else ""
        return f"{error.get('type') or 'Error'}{code}: {error.get('message') or ''}".strip()
    return str(error)


def _citation_line(citation: dict[str, Any]) -> str:
    kind = str(citation.get("kind") or "source")
    title = str(citation.get("title") or "").strip()
    url = citation.get("url")
    verified = citation.get("verified")
    parts = [f"{title}"]
    if kind in ("table", "concept", "reference"):
        parts.append(f"({kind})")
    if url:
        parts.append(f"- {url}")
    if verified is False:
        parts.append("(unverified)")
    return " ".join(parts)


def render_result(result: dict[str, Any], *, snapshot_id: str | None = None, show_question: bool = False) -> str:
    lines: list[str] = []
    if show_question and result.get("question"):
        lines.append(f"Question: {result['question']}")
        lines.append("")
    lines.append(
        f"Arm: {result.get('arm_label') or result.get('arm')} "
        f"| Model: {result.get('model_id')} "
        f"| Snapshot: {snapshot_id or 'n/a'}"
    )
    status = "complete" if result.get("ok") else ("timed out" if result.get("timed_out") else "failed")
    lines.append(
        f"Status: {status} "
        f"| Latency: {_fmt_ms(result.get('latency_ms'))} "
        f"| Tokens: {_fmt_tokens(result.get('tokens'))} "
        f"| Tool calls: {_fmt_tool_calls(result)}"
    )
    if result.get("abstention_suspected"):
        lines.append("Note: answer appears to abstain or note a limitation; verify sources.")
    if result.get("error"):
        lines.append(f"Error: {_fmt_error(result['error'])}")
    lines.append("")
    answer = str(result.get("answer") or "").strip()
    lines.append(answer if answer else "(no answer text)")
    citations = result.get("citations") or []
    lines.append("")
    if citations:
        lines.append(f"Sources ({len(citations)}):")
        for idx, citation in enumerate(citations, start=1):
            lines.append(f"  {idx}. {_citation_line(citation)}")
    else:
        lines.append("Sources: none returned")
    return "\n".join(lines)


def render_summary_table(results: list[dict[str, Any]]) -> str:
    headers = ["Arm", "Status", "Latency", "Tokens (in/out/total)", "Tools", "Sources", "Model"]
    rows: list[list[str]] = []
    for r in results:
        status = "ok" if r.get("ok") else ("timeout" if r.get("timed_out") else "error")
        if r.get("abstention_suspected") and r.get("ok"):
            status += "/abstain?"
        t = r.get("tokens") or {}
        rows.append(
            [
                str(r.get("arm_label") or r.get("arm")),
                status,
                _fmt_ms(r.get("latency_ms")),
                f"{int(t.get('input') or 0):,}/{int(t.get('output') or 0):,}/{int(t.get('total') or 0):,}",
                str(int(r.get("tool_call_count") or 0)),
                str(len(r.get("citations") or [])),
                str(r.get("model_id") or ""),
            ]
        )
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    def fmt(row: list[str]) -> str:
        return " | ".join(cell.ljust(widths[i]) for i, cell in enumerate(row))
    out = [fmt(headers), "-+-".join("-" * w for w in widths)]
    out.extend(fmt(row) for row in rows)
    return "\n".join(out)


def _wrap_cell(text: str, width: int) -> list[str]:
    lines: list[str] = []
    for raw_line in str(text or "").splitlines():
        if not raw_line.strip():
            lines.append("")
            continue
        wrapped = textwrap.wrap(
            raw_line,
            width=max(12, width),
            replace_whitespace=False,
            drop_whitespace=True,
            break_long_words=True,
            break_on_hyphens=False,
        )
        lines.extend(wrapped or [""])
    return lines or [""]


def render_columns(results: list[dict[str, Any]], *, width: int | None = None, snapshot_id: str | None = None) -> str:
    terminal_width = width or shutil.get_terminal_size((160, 40)).columns
    n = max(1, len(results))
    separator = " | "
    col_width = max(24, (terminal_width - len(separator) * (n - 1)) // n)
    cells: list[list[str]] = []
    for r in results:
        header = [
            f"=== {r.get('arm_label') or r.get('arm')} ===",
            f"model: {r.get('model_id')}",
            f"status: {'ok' if r.get('ok') else 'error'} | {_fmt_ms(r.get('latency_ms'))} | tokens {int((r.get('tokens') or {}).get('total') or 0):,} | tools {int(r.get('tool_call_count') or 0)}",
        ]
        if r.get("abstention_suspected"):
            header.append("note: possible abstention/limitation")
        if r.get("error"):
            header.append(f"error: {_fmt_error(r['error'])}")
        header.append("")
        body = str(r.get("answer") or "(no answer text)")
        src = [""]
        cites = r.get("citations") or []
        if cites:
            src.append(f"Sources ({len(cites)}):")
            for i, c in enumerate(cites, start=1):
                src.append(f" {i}. {_citation_line(c)}")
        else:
            src.append("Sources: none returned")
        cell_text = "\n".join(header) + "\n" + body + "\n" + "\n".join(src)
        cells.append(_wrap_cell(cell_text, col_width))
    height = max((len(c) for c in cells), default=1)
    out_lines: list[str] = []
    for row_idx in range(height):
        parts = []
        for cell in cells:
            line = cell[row_idx] if row_idx < len(cell) else ""
            parts.append(line.ljust(col_width))
        out_lines.append(separator.join(parts).rstrip())
    return "\n".join(out_lines)


def render_compare(response: dict[str, Any], *, layout: str = "columns", width: int | None = None) -> str:
    results = response.get("results") or []
    lines = [
        f"Question: {response.get('question')}",
        f"Snapshot: {response.get('snapshot_id')} (as of {response.get('as_of_date')}) | Default model: {response.get('default_model')}",
        "",
        render_summary_table(results),
        "",
    ]
    if layout == "stacked":
        for r in results:
            lines.append("=" * 72)
            lines.append(render_result(r, snapshot_id=response.get("snapshot_id")))
            lines.append("")
    else:
        lines.append(render_columns(results, width=width, snapshot_id=response.get("snapshot_id")))
    return "\n".join(lines)


def render_status(status: dict[str, Any]) -> str:
    lines = [
        "ACIA local status (from untracked artifacts; no AWS calls made)",
        f"  deployed: {status.get('deployed')}",
        f"  snapshot: {status.get('snapshot_id')} (as of {status.get('as_of_date')})",
        f"  default model: {status.get('default_model')}",
        f"  region: {status.get('region')}",
    ]
    if status.get("missing"):
        lines.append("  missing: " + "; ".join(str(m) for m in status["missing"]))
    stack = status.get("stack") or {}
    if stack.get("name") or stack.get("status"):
        lines.append(f"  stack: {stack.get('name')} ({stack.get('status')}) outputs={len(stack.get('output_keys') or [])}")
    kb = status.get("kb") or {}
    if kb:
        lines.append(f"  knowledge base id: {kb.get('id') or kb.get('present')}")
        sync = status.get("kb_sync") or {}
        for name, info in sync.items():
            lines.append(
                f"    kb sync {name}: status={info.get('status')} indexed={info.get('indexed_documents')} "
                f"expected={info.get('expected_documents')} failed={info.get('failed_documents')}"
            )
    ctx = status.get("agent_context") or {}
    if ctx:
        lines.append(f"  agent context: id={ctx.get('id')} status={ctx.get('status')}")
    for name, h in (status.get("harnesses") or {}).items():
        lines.append(
            f"  harness {name}: status={h.get('status')} version={h.get('version')} "
            f"arn={h.get('arn') or h.get('id')}"
        )
    for name, g in (status.get("gateways") or {}).items():
        lines.append(f"  gateway {name}: status={g.get('status')} targets={g.get('targets')} arn={g.get('arn')}")
    for name, e in (status.get("policy_engines") or {}).items():
        lines.append(f"  policy engine {name}: status={e.get('status')} policies={e.get('policies')}")
    lines.append("  arms:")
    for arm in status.get("arms") or []:
        lines.append(
            f"    {arm.get('key')}: {arm.get('label')} harness={arm.get('harness')} "
            f"ready={arm.get('harness_ready')} default={arm.get('default')}"
        )
    lines.append("  models:")
    for m in status.get("models") or []:
        if isinstance(m, dict):
            lines.append(f"    {m.get('id')} ({m.get('routing') or 'n/a'}){' [default]' if m.get('default') else ''}")
        else:
            lines.append(f"    {m}")
    return "\n".join(lines)
