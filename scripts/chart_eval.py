#!/usr/bin/env python3
"""Render sanitized evaluation charts from evals/reports/<run_id>/summary.json.

Reads the same sanitized aggregate summary as scripts/report.py and writes
SVG/PNG charts under evals/reports/<run_id>/charts/ for embedding in README
and docs. No raw answers, prompts, session IDs, ARNs, account IDs or emails
are read or plotted.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import numpy as np
from common import PROJECT_ROOT, redact_aws_text
from matplotlib.ticker import FixedLocator, FuncFormatter

REPORTS_ROOT = PROJECT_ROOT / "evals" / "reports"
DEFAULT_FORMATS = ("svg", "png")
DEFAULT_DPI = 160

ARM_ORDER = ("context", "kb", "model")
ARM_COLORS = {
    "context": "#0072B2",
    "kb": "#E69F00",
    "model": "#8A8F98",
}
FALLBACK_COLORS = ("#009E73", "#CC79A7", "#D55E00", "#56B4E9")
TEXT = "#111827"
MUTED = "#4B5563"
FOOTER = "#6B7280"

# Metric keys in summary.json all_attempts blocks, in display order.
HEADLINE_METRICS = (
    ("correctness_gt", "Correctness (GT)"),
    ("goal_success", "Goal success"),
    ("faithfulness", "Faithfulness"),
    ("numeric_pass_rate", "Numeric pass"),
    ("source_hit_rate", "Source hit"),
    ("citation_validity", "Citation validity"),
)

STYLE = {
    "font.family": "DejaVu Sans",
    "font.size": 10.5,
    "axes.titlesize": 13.5,
    "axes.titleweight": "bold",
    "axes.labelsize": 10,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "axes.edgecolor": "#C4C9D0",
    "axes.labelcolor": TEXT,
    "text.color": TEXT,
    "xtick.color": "#374151",
    "ytick.color": "#374151",
    "xtick.labelsize": 9.5,
    "ytick.labelsize": 9.5,
    "grid.color": "#E5E7EB",
    "grid.linewidth": 0.8,
    "figure.facecolor": "white",
    "axes.facecolor": "white",
    "savefig.facecolor": "white",
    "legend.frameon": False,
    "legend.fontsize": 9.5,
    "svg.hashsalt": "acia-eval-charts",
}

FIGURE_FOOTNOTE = (
    "All-attempts view; failed/timeout runs count as 0; "
    "n/a = no applicable runs or judge scores."
)


def _ordered_arms(summary: dict[str, Any]) -> list[str]:
    arms = [str(a) for a in (summary.get("arms") or [])]
    if not arms:
        arms = [str(a) for a in (summary.get("headline") or {})]
    ordered = [arm for arm in ARM_ORDER if arm in arms]
    ordered.extend(arm for arm in arms if arm not in ordered)
    return ordered


def _arm_color(arm: str, index: int) -> str:
    if arm in ARM_COLORS:
        return ARM_COLORS[arm]
    return FALLBACK_COLORS[index % len(FALLBACK_COLORS)]


def _arm_colors(arms: list[str]) -> dict[str, str]:
    return {arm: _arm_color(arm, i) for i, arm in enumerate(arms)}


def _headline(summary: dict[str, Any], arm: str, view: str = "all_attempts") -> dict[str, Any]:
    return (((summary.get("headline") or {}).get(arm) or {}).get(view)) or {}


def _category_cell(summary: dict[str, Any], category: str, arm: str) -> dict[str, Any]:
    return ((((summary.get("by_category") or {}).get(category) or {}).get(arm) or {}).get("all_attempts")) or {}


def _pct(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value) * 100.0
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _add_footer(fig: plt.Figure, summary: dict[str, Any], run_id: str, note: str | None = None) -> None:
    meta = summary.get("run_metadata") or {}
    coverage = []
    for arm in _ordered_arms(summary):
        h = _headline(summary, arm)
        if h:
            coverage.append(f"{arm} {h.get('runs_completed', 0)}/{h.get('runs_total', 0)}")
    label = meta.get("label") or "n/a"
    line1 = note or FIGURE_FOOTNOTE
    line2 = (
        f"Run: {run_id} (label: {label})  |  Completed runs: {', '.join(coverage) if coverage else 'n/a'}"
        f"  |  Source: evals/reports/{run_id}/summary.json"
    )
    fig.text(0.012, 0.030, redact_aws_text(line1), fontsize=8.0, color=FOOTER, ha="left", va="bottom")
    fig.text(0.012, 0.011, redact_aws_text(line2), fontsize=7.5, color="#9CA3AF", ha="left", va="bottom")


def _percent_axis(axis: Any, limit: float = 108.0) -> None:
    axis.set_xlim(0, limit)
    axis.xaxis.set_major_formatter(FuncFormatter(lambda x, _pos: f"{x:.0f}%"))


def _charts_headline_metrics(summary: dict[str, Any], run_id: str) -> plt.Figure:
    arms = _ordered_arms(summary)
    colors = _arm_colors(arms)
    metrics = HEADLINE_METRICS
    width = 0.78 / max(len(arms), 1)
    fig, ax = plt.subplots(figsize=(9.8, 5.8))
    fig.subplots_adjust(left=0.155, right=0.975, top=0.79, bottom=0.17)

    any_bar = False
    for i, (key, label) in enumerate(metrics):
        for j, arm in enumerate(arms):
            value = _pct(_headline(summary, arm).get(key))
            offset = (j - (len(arms) - 1) / 2.0) * width
            y = i + offset
            if value is None:
                ax.text(1.0, y, "n/a", va="center", ha="left", fontsize=8.5, color="#9CA3AF")
                continue
            any_bar = True
            ax.barh(
                y,
                value,
                height=width * 0.86,
                color=colors[arm],
                edgecolor="white",
                linewidth=0.6,
                label=arm if i == 0 else None,
                zorder=3,
            )
            ax.text(
                value + 1.4,
                y,
                f"{value:.1f}%",
                va="center",
                ha="left",
                fontsize=8.5,
                color=TEXT,
            )

    ax.set_yticks(range(len(metrics)), [label for _key, label in metrics])
    ax.invert_yaxis()
    _percent_axis(ax)
    if not any_bar:
        ax.set_xlim(0, 100)
    ax.xaxis.grid(True, zorder=0)
    ax.yaxis.grid(False)
    ax.tick_params(axis="y", length=0, pad=6)
    handles, labels = ax.get_legend_handles_labels()
    if handles:
        ax.legend(handles, labels, ncol=len(arms), loc="lower left", bbox_to_anchor=(0.0, 1.005), frameon=False)
    fig.text(0.012, 0.965, "Headline metrics by arm", fontsize=14, fontweight="bold", ha="left", va="top")
    fig.text(
        0.012,
        0.922,
        "All-attempts view; higher is better. Empty rows mean no applicable runs or judge scores.",
        fontsize=9,
        color=MUTED,
        ha="left",
        va="top",
    )
    _add_footer(fig, summary, run_id)
    return fig


def _charts_category_correctness(summary: dict[str, Any], run_id: str) -> plt.Figure:
    arms = _ordered_arms(summary)
    by_category = summary.get("by_category") or {}
    categories = list(by_category.keys())
    if not categories:
        categories = ["(no categories)"]

    values = np.full((len(categories), len(arms)), np.nan, dtype=float)
    row_labels: list[str] = []
    for i, category in enumerate(categories):
        runs_total = 0
        for j, arm in enumerate(arms):
            cell = _category_cell(summary, category, arm)
            values[i, j] = np.nan if _pct(cell.get("correctness_gt")) is None else _pct(cell.get("correctness_gt"))
            runs_total = max(runs_total, int(cell.get("runs_total") or 0))
        row_labels.append(f"{category} (n={runs_total})" if runs_total else category)

    cmap = plt.get_cmap("Blues").with_extremes(bad="#F1F3F5")
    fig, ax = plt.subplots(figsize=(9.2, max(4.6, 0.58 * len(categories) + 2.2)))
    fig.subplots_adjust(left=0.235, right=0.985, top=0.83, bottom=0.17)
    im = ax.imshow(np.ma.masked_invalid(values), cmap=cmap, vmin=0, vmax=100, aspect="auto")

    ax.set_xticks(range(len(arms)), arms)
    ax.set_yticks(range(len(categories)), row_labels)
    ax.set_xticks(np.arange(len(arms) + 1) - 0.5, minor=True)
    ax.set_yticks(np.arange(len(categories) + 1) - 0.5, minor=True)
    ax.grid(which="minor", color="white", linewidth=2.5)
    ax.tick_params(which="minor", bottom=False, left=False)
    ax.tick_params(axis="both", length=0, pad=6)

    for i in range(len(categories)):
        for j in range(len(arms)):
            value = values[i, j]
            if np.isnan(value):
                ax.text(j, i, "n/a", ha="center", va="center", fontsize=9, color="#6B7280")
            else:
                color = "white" if value >= 55 else TEXT
                ax.text(j, i, f"{value:.1f}%", ha="center", va="center", fontsize=9.5, color=color, fontweight="bold")

    cbar = fig.colorbar(im, ax=ax, fraction=0.04, pad=0.025)
    cbar.set_label("Correctness (GT), %", fontsize=9.5)
    cbar.set_ticks([0, 25, 50, 75, 100])
    cbar.ax.yaxis.set_major_formatter(FuncFormatter(lambda x, _pos: f"{x:.0f}%"))
    cbar.outline.set_visible(False)

    ax.set_title("Correctness (GT) by category and arm", loc="left", pad=24)
    ax.text(
        0.0,
        1.012,
        "All-attempts view; cells show % correct; n = CQs in category; n/a = no applicable runs or judge scores.",
        transform=ax.transAxes,
        fontsize=9,
        color=MUTED,
        va="bottom",
    )
    _add_footer(fig, summary, run_id)
    return fig


def _charts_cost_accuracy(summary: dict[str, Any], run_id: str) -> plt.Figure:
    arms = _ordered_arms(summary)
    colors = _arm_colors(arms)
    fig, ax = plt.subplots(figsize=(9.2, 5.6))
    fig.subplots_adjust(left=0.10, right=0.975, top=0.83, bottom=0.17)

    points: list[tuple[str, float, float]] = []
    for arm in arms:
        h = _headline(summary, arm)
        cost = _float(h.get("avg_est_cost_usd"))
        correctness = _pct(h.get("correctness_gt"))
        if cost is None or correctness is None or cost <= 0:
            continue
        points.append((arm, cost, correctness))
        ax.scatter([cost], [correctness], s=170, color=colors[arm], edgecolor="white", linewidth=1.4, zorder=4)
        ax.annotate(
            f"{arm}\n{correctness:.1f}% at ${cost:.3f}/CQ",
            xy=(cost, correctness),
            xytext=(10, 8),
            textcoords="offset points",
            fontsize=9,
            color=TEXT,
            ha="left",
            va="bottom",
            zorder=5,
        )

    if points:
        costs = [p[1] for p in points]
        ax.set_xscale("log")
        low = min(costs) / 1.6
        high = max(costs) * 1.9
        ax.set_xlim(low, high)
        ticks = [t for t in (0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0) if low <= t <= high]
        if ticks:
            ax.xaxis.set_major_locator(FixedLocator(ticks))
        ax.xaxis.set_major_formatter(FuncFormatter(lambda x, _pos: f"${x:g}"))
        ax.xaxis.set_minor_formatter(FuncFormatter(lambda _x, _pos: ""))
        ax.grid(True, which="major", axis="both", zorder=0)
    else:
        ax.text(0.5, 0.5, "No cost/correctness data", ha="center", va="center", transform=ax.transAxes, color=MUTED)

    ax.set_xlabel("Average estimated cost per CQ (USD, log scale)")
    ax.set_ylabel("Correctness (GT), %")
    ax.set_ylim(0, 112)
    ax.yaxis.set_major_formatter(FuncFormatter(lambda y, _pos: f"{y:.0f}%"))
    ax.set_axisbelow(True)
    ax.set_title("Accuracy vs. estimated cost per CQ", loc="left", pad=24)
    ax.text(
        0.0,
        1.012,
        "All-attempts view; upper-left is better. Costs are estimates from config/pricing.yaml, not invoices.",
        transform=ax.transAxes,
        fontsize=9,
        color=MUTED,
        va="bottom",
    )
    _add_footer(fig, summary, run_id)
    return fig


def _charts_latency_tools(summary: dict[str, Any], run_id: str) -> plt.Figure:
    arms = _ordered_arms(summary)
    colors = _arm_colors(arms)
    fig, (ax_lat, ax_tools) = plt.subplots(
        1,
        2,
        figsize=(10.6, 4.8),
        gridspec_kw={"width_ratios": [1.35, 1.0], "wspace": 0.42},
    )
    fig.subplots_adjust(left=0.095, right=0.975, top=0.79, bottom=0.20)

    y = np.arange(len(arms))
    height = 0.34
    p50 = [_float(_headline(summary, arm).get("p50_latency_ms")) for arm in arms]
    p95 = [_float(_headline(summary, arm).get("p95_latency_ms")) for arm in arms]

    p50_s = [None if v is None else v / 1000.0 for v in p50]
    p95_s = [None if v is None else v / 1000.0 for v in p95]
    max_lat = max([v for v in p50_s + p95_s if v is not None] or [1.0])

    for i, arm in enumerate(arms):
        base = colors[arm]
        if p50_s[i] is not None:
            ax_lat.barh(i - height / 2, p50_s[i], height=height, color=base, alpha=0.45, zorder=3, edgecolor="white")
            ax_lat.text(
                p50_s[i] + max_lat * 0.012,
                i - height / 2,
                f"p50 {p50_s[i]:.1f}s",
                va="center",
                fontsize=8.5,
                color=TEXT,
            )
        if p95_s[i] is not None:
            ax_lat.barh(i + height / 2, p95_s[i], height=height, color=base, zorder=3, edgecolor="white")
            ax_lat.text(
                p95_s[i] + max_lat * 0.012,
                i + height / 2,
                f"p95 {p95_s[i]:.1f}s",
                va="center",
                fontsize=8.5,
                color=TEXT,
            )

    ax_lat.set_yticks(y, arms)
    ax_lat.invert_yaxis()
    ax_lat.set_xlim(0, max_lat * 1.3)
    ax_lat.xaxis.set_major_formatter(FuncFormatter(lambda x, _pos: f"{x:.0f}s"))
    ax_lat.set_xlabel("Latency (seconds)")
    ax_lat.xaxis.grid(True, zorder=0)
    ax_lat.yaxis.grid(False)
    ax_lat.tick_params(axis="y", length=0, pad=6)
    ax_lat.set_title("Latency by arm", loc="left", fontsize=11.5, pad=18)

    tool_calls = [_float(_headline(summary, arm).get("avg_tool_calls")) for arm in arms]
    max_tools = max([v for v in tool_calls if v is not None] or [1.0])
    for i, arm in enumerate(arms):
        value = tool_calls[i]
        if value is None:
            ax_tools.text(0.02, i, "n/a", va="center", fontsize=8.5, color="#9CA3AF")
            continue
        ax_tools.barh(i, value, height=0.56, color=colors[arm], zorder=3, edgecolor="white")
        ax_tools.text(value + max_tools * 0.025, i, f"{value:.1f}", va="center", fontsize=8.5, color=TEXT)
    ax_tools.set_yticks(y, arms)
    ax_tools.invert_yaxis()
    ax_tools.set_xlim(0, max_tools * 1.2 if max_tools > 0 else 1)
    ax_tools.set_xlabel("Average tool calls per run")
    ax_tools.xaxis.grid(True, zorder=0)
    ax_tools.yaxis.grid(False)
    ax_tools.tick_params(axis="y", length=0, pad=6)
    ax_tools.set_title("Tool calls by arm", loc="left", fontsize=11.5, pad=18)

    fig.text(0.012, 0.955, "Latency and tool use by arm", fontsize=14, fontweight="bold", ha="left", va="top")
    fig.text(
        0.012,
        0.912,
        "All-attempts view; latency in seconds; lower is better.",
        fontsize=9,
        color=MUTED,
        ha="left",
        va="top",
    )
    _add_footer(fig, summary, run_id)
    return fig


CHART_BUILDERS: dict[str, Callable[[dict[str, Any], str], plt.Figure]] = {
    "headline_metrics": _charts_headline_metrics,
    "category_correctness": _charts_category_correctness,
    "cost_accuracy": _charts_cost_accuracy,
    "latency_and_tool_calls": _charts_latency_tools,
}


def _save_figure(fig: plt.Figure, path: Path, fmt: str, dpi: int) -> None:
    kwargs: dict[str, Any] = {"bbox_inches": "tight", "pad_inches": 0.18, "facecolor": "white"}
    if fmt == "svg":
        kwargs["metadata"] = {"Date": None}
    elif fmt == "png":
        kwargs["metadata"] = {"Software": None}
    fig.savefig(path, format=fmt, dpi=dpi, **kwargs)


def render_charts(
    summary: dict[str, Any],
    run_id: str,
    out_dir: Path,
    *,
    formats: tuple[str, ...] = DEFAULT_FORMATS,
    dpi: int = DEFAULT_DPI,
) -> list[Path]:
    """Render all evaluation charts and return the written file paths."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    with plt.rc_context(STYLE):
        for name, builder in CHART_BUILDERS.items():
            fig = builder(summary, run_id)
            try:
                for fmt in formats:
                    path = out_dir / f"{name}.{fmt}"
                    _save_figure(fig, path, fmt, dpi)
                    written.append(path)
            finally:
                plt.close(fig)
    return written


def _latest_run_id(root: Path) -> str | None:
    if not root.exists():
        return None
    candidates = sorted(p.name for p in root.iterdir() if (p / "summary.json").exists())
    return candidates[-1] if candidates else None


def _parse_formats(raw: str) -> tuple[str, ...]:
    formats = tuple(dict.fromkeys(fmt.strip().lower() for fmt in raw.split(",") if fmt.strip()))
    invalid = sorted(set(formats) - set(DEFAULT_FORMATS))
    if invalid:
        raise ValueError(f"unsupported format(s): {', '.join(invalid)} (supported: svg, png)")
    if not formats:
        raise ValueError("at least one format is required (svg, png)")
    return formats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render sanitized ACIA evaluation charts (SVG/PNG)")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--reports-root", default=str(REPORTS_ROOT))
    parser.add_argument("--out-dir", default=None, help="Output directory (default: <reports-root>/<run_id>/charts)")
    parser.add_argument("--formats", default=",".join(DEFAULT_FORMATS), help="Comma-separated output formats: svg,png")
    parser.add_argument("--dpi", type=int, default=DEFAULT_DPI)
    args = parser.parse_args(argv)

    try:
        formats = _parse_formats(args.formats)
    except ValueError as exc:
        print(f"Invalid --formats: {exc}", file=sys.stderr)
        return 2
    if args.dpi <= 0:
        print("Invalid --dpi: must be a positive integer", file=sys.stderr)
        return 2

    root = Path(args.reports_root)
    run_id = args.run_id
    if not run_id:
        # Accept a direct run directory (containing summary.json) as well as a parent of runs.
        run_id = root.name if (root / "summary.json").exists() else _latest_run_id(root)
    if not run_id:
        print(f"No scored runs found under {root}; run scripts/score_runs.py first.", file=sys.stderr)
        return 2
    summary_path = root / run_id / "summary.json"
    report_dir = root / run_id
    if not summary_path.exists() and (root / "summary.json").exists():
        # --reports-root was a direct run directory (not a run-id parent); accept it directly.
        summary_path = root / "summary.json"
        report_dir = root
    if not summary_path.exists():
        print(f"Missing {summary_path}; run scripts/score_runs.py --run-id {run_id} first.", file=sys.stderr)
        return 2

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    out_dir = Path(args.out_dir) if args.out_dir else report_dir / "charts"
    written = render_charts(summary, run_id, out_dir, formats=formats, dpi=args.dpi)
    print(f"Wrote {len(written)} chart file(s) to {out_dir}")
    for path in written:
        print(f"  {path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
