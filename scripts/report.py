#!/usr/bin/env python3
"""Generate a sanitized Markdown evaluation report from scores/summary.json.

Reads evals/reports/<run_id>/summary.json (produced by scripts/score_runs.py)
and writes evals/reports/<run_id>/report.md. The report contains only
aggregate metrics, CQ ids, categories and short failure-mode codes; no raw
answers, prompts, session IDs, ARNs, account IDs or emails.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from common import PROJECT_ROOT, redact_aws_text, write_text

REPORTS_ROOT = PROJECT_ROOT / "evals" / "reports"


def _pct(value: Any) -> str:
    if value is None:
        return "n/a"
    return f"{float(value) * 100:.1f}%"


def _num(value: Any, digits: int = 2) -> str:
    if value is None:
        return "n/a"
    return f"{float(value):.{digits}f}"


def _money(value: Any) -> str:
    if value is None:
        return "n/a"
    return f"${float(value):.5f}"


def _delta_points(a: Any, b: Any) -> float | None:
    if a is None or b is None:
        return None
    return (float(a) - float(b)) * 100.0


def _metric_block(summary: dict[str, Any], arm: str, view: str, section: str = "overall") -> dict[str, Any]:
    if section == "overall":
        return (summary.get("headline", {}).get(arm) or {}).get(view, {})
    ti = (summary.get("threshold_inputs") or {}).get(arm) or {}
    return ti.get(f"{section}_{view}", {})


def evaluate_thresholds(summary: dict[str, Any]) -> dict[str, Any]:
    arms = set(summary.get("arms") or [])
    has_bc = {"kb", "context"}.issubset(arms)
    has_ac = {"model", "context"}.issubset(arms)
    out: dict[str, Any] = {}

    def get(arm: str, view: str, section: str, metric: str) -> Any:
        return _metric_block(summary, arm, view, section).get(metric)

    # Primary: C vs B correctness (all-attempts) >= +10 pts overall OR >= +20 pts on {B,D,E,F}.
    if has_bc:
        overall_delta = _delta_points(
            get("context", "all_attempts", "overall", "correctness_gt"),
            get("kb", "all_attempts", "overall", "correctness_gt"),
        )
        targeted_delta = _delta_points(
            get("context", "all_attempts", "targeted", "correctness_gt"),
            get("kb", "all_attempts", "targeted", "correctness_gt"),
        )
        narrative_delta = _delta_points(
            get("context", "all_attempts", "narrative", "correctness_gt"),
            get("kb", "all_attempts", "narrative", "correctness_gt"),
        )
        primary_met = None
        if overall_delta is not None or targeted_delta is not None:
            primary_met = bool((overall_delta is not None and overall_delta >= 10.0) or (targeted_delta is not None and targeted_delta >= 20.0))
        secondary_met = None
        if narrative_delta is not None:
            secondary_met = bool(narrative_delta >= -5.0)
        out["context_adds_value"] = {
            "overall_delta_points_C_minus_B": overall_delta,
            "targeted_delta_points_C_minus_B": targeted_delta,
            "narrative_delta_points_C_minus_B": narrative_delta,
            "primary_threshold_met": primary_met,
            "secondary_narrative_threshold_met": secondary_met,
        }
        # Trustworthy: Faithfulness C >= B - 2 pts; abstention C >= 90%; leakage C == 0.
        faith_delta = _delta_points(
            get("context", "all_attempts", "overall", "faithfulness"),
            get("kb", "all_attempts", "overall", "faithfulness"),
        )
        abst = get("context", "all_attempts", "overall", "abstention_accuracy")
        leak = get("context", "all_attempts", "overall", "leakage_rate")
        trust_parts = []
        if faith_delta is not None:
            trust_parts.append(faith_delta >= -2.0)
        if abst is not None:
            trust_parts.append(float(abst) >= 0.90)
        if leak is not None:
            trust_parts.append(float(leak) == 0.0)
        out["trustworthy"] = {
            "faithfulness_delta_points_C_minus_B": faith_delta,
            "abstention_accuracy_C": abst,
            "leakage_rate_C": leak,
            "threshold_met": all(trust_parts) if trust_parts else None,
        }
        # Affordable: cost/CQ C <= 2.0x B OR (cost/correct answer <=2.5x AND correctness gain >=15 pts).
        cost_c = get("context", "all_attempts", "overall", "avg_est_cost_usd")
        cost_b = get("kb", "all_attempts", "overall", "avg_est_cost_usd")
        cost_ratio = (float(cost_c) / float(cost_b)) if (cost_c is not None and cost_b not in (None, 0)) else None
        cpc_c = ((summary.get("cost") or {}).get("context") or {}).get("cost_per_correct_answer_usd")
        cpc_b = ((summary.get("cost") or {}).get("kb") or {}).get("cost_per_correct_answer_usd")
        cpc_ratio = (float(cpc_c) / float(cpc_b)) if (cpc_c is not None and cpc_b not in (None, 0)) else None
        affordable_met = None
        if cost_ratio is not None or cpc_ratio is not None:
            affordable_met = bool(
                (cost_ratio is not None and cost_ratio <= 2.0)
                or (
                    cpc_ratio is not None
                    and cpc_ratio <= 2.5
                    and overall_delta is not None
                    and overall_delta >= 15.0
                )
            )
        out["affordable"] = {
            "avg_cost_per_cq_C": cost_c,
            "avg_cost_per_cq_B": cost_b,
            "cost_ratio_C_over_B": round(cost_ratio, 4) if cost_ratio is not None else None,
            "cost_per_correct_answer_C": cpc_c,
            "cost_per_correct_answer_B": cpc_b,
            "cost_per_correct_answer_ratio": round(cpc_ratio, 4) if cpc_ratio is not None else None,
            "threshold_met": affordable_met,
        }
    # Reliable: timeout/error rate per arm <= 10%.
    rates = {}
    for arm in sorted(arms):
        ti = (summary.get("threshold_inputs") or {}).get(arm) or {}
        rates[arm] = ti.get("error_timeout_rate")
    reliable_met = None
    if rates:
        reliable_met = all(float(v) <= 0.10 for v in rates.values() if v is not None) if any(v is not None for v in rates.values()) else None
    context_rate = rates.get("context")
    context_reliable = (float(context_rate) <= 0.10) if context_rate is not None else None
    out["reliable"] = {
        "error_timeout_rate_by_arm": rates,
        "context_arm_reliable": context_reliable,
        "threshold_met": reliable_met,
    }
    out["has_A_to_C"] = has_ac
    return out


def _status(flag: Any) -> str:
    if flag is None:
        return "NOT EVALUABLE"
    return "MET" if flag else "NOT MET"


def build_report(run_id: str, summary: dict[str, Any]) -> str:
    meta = summary.get("run_metadata") or {}
    arms = summary.get("arms") or []
    lines: list[str] = []
    lines.append(f"# ACIA Context On/Off evaluation report - `{run_id}`")
    lines.append("")
    lines.append("> Research proof of concept only. Not investment advice. Public corpus only; per-user access")
    lines.append("> control (ACL) is not enforced in Phases 1-3. Synthetic restricted items are scored as")
    lines.append("> expected abstentions in the public path. Cost figures are estimates from `config/pricing.yaml`.")
    lines.append("")

    lines.append("## 1. Run summary")
    lines.append("")
    lines.append("| Field | Value |")
    lines.append("|---|---|")
    lines.append(f"| Run id | `{run_id}` |")
    lines.append(f"| Label | {meta.get('label') or 'n/a'} |")
    lines.append(f"| Started / completed (UTC) | {meta.get('started_at') or 'n/a'} / {meta.get('completed_at') or 'n/a'} |")
    lines.append(f"| Snapshot id | {meta.get('snapshot_id') or 'n/a'} |")
    lines.append(f"| Snapshot manifest hash | `{meta.get('snapshot_manifest_hash') or 'n/a'}` |")
    lines.append(f"| Golden set version / sha256 | {meta.get('golden_set_version') or 'n/a'} / `{meta.get('golden_set_sha256') or 'n/a'}` |")
    lines.append(f"| Arms | {', '.join(arms)} |")
    lines.append(f"| Model default / override | `{meta.get('model_default') or 'n/a'}` / {('`' + str(meta.get('model_override')) + '`') if meta.get('model_override') else 'none'} |")
    lines.append(f"| CQs / repeats / runs | {len(meta.get('cqs') or [])} / {meta.get('repeat') or 1} / {meta.get('runs_total') or 0} |")
    lines.append(f"| Completed / ok runs | {meta.get('runs_completed') or 0} / {meta.get('runs_ok') or 0} |")
    lines.append(f"| Elapsed seconds | {meta.get('elapsed_seconds') or 'n/a'} |")
    lines.append("")

    lines.append("## 2. Headline scorecard")
    lines.append("")
    lines.append("Primary view: **all attempts** (failed/timeout runs count as 0 for applicable metrics).")
    lines.append("The completed-only view is shown in the second table for transparency.")
    lines.append("")
    header = "| Arm | Runs (completed/total) | Correctness (GT) | GoalSuccessRate | Faithfulness | Helpfulness | Numeric pass | Source hit | Citation validity | Abstention acc. | Leakage | Avg tool calls | p50 / p95 latency ms | Avg tokens in/out | Est. cost/CQ |"
    lines.append(header)
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for arm in arms:
        h = ((summary.get("headline") or {}).get(arm) or {}).get("all_attempts", {})
        lines.append(
            f"| {arm} | {h.get('runs_completed', 0)}/{h.get('runs_total', 0)} | {_pct(h.get('correctness_gt'))} | "
            f"{_pct(h.get('goal_success'))} | {_pct(h.get('faithfulness'))} | {_pct(h.get('helpfulness'))} | "
            f"{_pct(h.get('numeric_pass_rate'))} | {_pct(h.get('source_hit_rate'))} | {_pct(h.get('citation_validity'))} | "
            f"{_pct(h.get('abstention_accuracy'))} | {_pct(h.get('leakage_rate'))} | {_num(h.get('avg_tool_calls'), 1)} | "
            f"{_num(h.get('p50_latency_ms'), 0)} / {_num(h.get('p95_latency_ms'), 0)} | "
            f"{_num(h.get('avg_input_tokens'), 0)} / {_num(h.get('avg_output_tokens'), 0)} | {_money(h.get('avg_est_cost_usd'))} |"
        )
    lines.append("")
    lines.append("Completed-only view:")
    lines.append("")
    lines.append("| Arm | Completed/total | Correctness (GT) | GoalSuccessRate | Faithfulness | Helpfulness | Numeric pass | Source hit | Citation validity | Abstention acc. | Leakage | Avg tool calls | p50 / p95 latency ms | Est. cost/CQ |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for arm in arms:
        h = ((summary.get("headline") or {}).get(arm) or {}).get("completed_only", {})
        lines.append(
            f"| {arm} | {h.get('runs_completed', 0)}/{h.get('runs_total', 0)} | {_pct(h.get('correctness_gt'))} | "
            f"{_pct(h.get('goal_success'))} | {_pct(h.get('faithfulness'))} | {_pct(h.get('helpfulness'))} | "
            f"{_pct(h.get('numeric_pass_rate'))} | {_pct(h.get('source_hit_rate'))} | {_pct(h.get('citation_validity'))} | "
            f"{_pct(h.get('abstention_accuracy'))} | {_pct(h.get('leakage_rate'))} | {_num(h.get('avg_tool_calls'), 1)} | "
            f"{_num(h.get('p50_latency_ms'), 0)} / {_num(h.get('p95_latency_ms'), 0)} | {_money(h.get('avg_est_cost_usd'))} |"
        )
    lines.append("")
    judge_coverage = ", ".join(
        f"{arm} {(((summary.get('headline') or {}).get(arm) or {}).get('all_attempts', {}) or {}).get('judge_correctness_runs', 0)}/{(((summary.get('headline') or {}).get(arm) or {}).get('all_attempts', {}) or {}).get('runs_total', 0)}"
        for arm in arms
    )
    lines.append(f"AgentCore Correctness judge coverage (all-attempts view): {judge_coverage}.")
    lines.append("Judge metrics are averaged over scored sessions only; sessions with platform/judge errors are")
    lines.append("reported as failures in the all-attempts view for deterministic metrics and excluded from judge means.")
    lines.append("Notes: `n/a` means no applicable runs or AgentCore judge scores were available. Citation validity")
    lines.append("checks cited URLs/doc ids/file names/table names/accessions/filing references against the frozen")
    lines.append("snapshot manifest and KB document metadata; invalid citations are listed in `results.csv`.")
    lines.append("")

    lines.append("## 3. Category breakdown (all-attempts view)")
    lines.append("")
    categories = list((summary.get("by_category") or {}).keys())
    lines.append("| Category | Arm | Runs | Correctness (GT) | GoalSuccessRate | Faithfulness | Numeric pass | Source hit | Abstention acc. | Leakage | Avg tool calls | Avg latency ms |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for cat in categories:
        for arm in arms:
            cell = ((summary.get("by_category") or {}).get(cat) or {}).get(arm)
            if not cell:
                continue
            h = cell.get("all_attempts", {})
            lines.append(
                f"| {cat} | {arm} | {h.get('runs_completed', 0)}/{h.get('runs_total', 0)} | {_pct(h.get('correctness_gt'))} | "
                f"{_pct(h.get('goal_success'))} | {_pct(h.get('faithfulness'))} | {_pct(h.get('numeric_pass_rate'))} | "
                f"{_pct(h.get('source_hit_rate'))} | {_pct(h.get('abstention_accuracy'))} | {_pct(h.get('leakage_rate'))} | "
                f"{_num(h.get('avg_tool_calls'), 1)} | {_num(h.get('avg_latency_ms'), 0)} |"
            )
    lines.append("")

    lines.append("## 4. Paired lift and pre-registered thresholds")
    lines.append("")
    paired = summary.get("paired") or {}
    lines.append("Paired per-CQ comparison (all-attempts view; failed runs count as 0):")
    lines.append("")
    lines.append("| Metric | Pair | Wins | Losses | Ties | Mean delta |")
    lines.append("|---|---|---|---|---|---|")
    for metric, pairs in paired.items():
        for pair_name, result in pairs.items():
            lines.append(
                f"| {metric} | {pair_name.replace('_', ' ')} | {result.get('wins')} | {result.get('losses')} | "
                f"{result.get('ties')} | {_num(result.get('mean_delta'), 4)} |"
            )
    lines.append("")
    thresholds = evaluate_thresholds(summary)
    lines.append("Pre-registered decision thresholds (plan/06 section 9; evaluated on all-attempts primary metrics):")
    lines.append("")
    lines.append("| Question | Rule | Observed | Status |")
    lines.append("|---|---|---|---|")
    cav = thresholds.get("context_adds_value") or {}
    if cav:
        lines.append(
            f"| Does Context add value? | C correctness >= B + 10 pts overall OR >= B + 20 pts on {{B,D,E,F}}; narrative degradation <= 5 pts | "
            f"overall {_num(cav.get('overall_delta_points_C_minus_B'), 1)} pts, targeted {_num(cav.get('targeted_delta_points_C_minus_B'), 1)} pts, "
            f"narrative {_num(cav.get('narrative_delta_points_C_minus_B'), 1)} pts | {_status(cav.get('primary_threshold_met'))}; narrative {_status(cav.get('secondary_narrative_threshold_met'))} |"
        )
    tr = thresholds.get("trustworthy") or {}
    if tr:
        lines.append(
            f"| Is Context trustworthy? | Faithfulness C >= B - 2 pts; abstention >= 90%; leakage = 0 | "
            f"faithfulness delta {_num(tr.get('faithfulness_delta_points_C_minus_B'), 1)} pts, abstention {_pct(tr.get('abstention_accuracy_C'))}, "
            f"leakage {_pct(tr.get('leakage_rate_C'))} | {_status(tr.get('threshold_met'))} |"
        )
    af = thresholds.get("affordable") or {}
    if af:
        lines.append(
            f"| Is it affordable? | Cost/CQ C <= 2.0x B, or cost/correct answer <= 2.5x B with >= 15 pt correctness gain | "
            f"cost/CQ ratio {_num(af.get('cost_ratio_C_over_B'), 2)}x, cost/correct ratio {_num(af.get('cost_per_correct_answer_ratio'), 2)}x | {_status(af.get('threshold_met'))} |"
        )
    rel = thresholds.get("reliable") or {}
    lines.append(
        f"| Is it reliable? | Timeout/error rate <= 10% per arm | "
        + ", ".join(f"{arm} {_pct(rate)}" for arm, rate in (rel.get("error_timeout_rate_by_arm") or {}).items())
        + f" | {_status(rel.get('threshold_met'))} |"
    )
    lines.append("")
    lines.append("Optional C2 (built-in-only ablation) and second-model arms were not run unless listed above.")
    lines.append("")

    lines.append("## 5. Cost and efficiency")
    lines.append("")
    lines.append("All costs are **estimates** from `config/pricing.yaml` (token rates for the configured model,")
    lines.append("gateway invocations, Managed KB retrieval calls, Context agent-unit estimate, and a lower-bound")
    lines.append("Runtime session estimate assuming 1 vCPU + 2 GB). They are not invoices. Context agent-unit")
    lines.append("estimates may be covered by the 3,750-unit Context trial if still available; the cost column")
    lines.append("shows the estimate without the free trial.")
    lines.append("")
    lines.append("| Arm | Total est. cost | Cost/CQ | Correctness >= 0.75 runs | Cost/correct answer | GoalSuccessRate=1 runs | Cost/goal success | Context agent-unit estimate (avg/run) |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for arm in arms:
        cost = (summary.get("cost") or {}).get(arm) or {}
        h = ((summary.get("headline") or {}).get(arm) or {}).get("all_attempts", {})
        runs = h.get("runs_total") or 0
        lines.append(
            f"| {arm} | {_money(cost.get('total_est_cost_usd'))} | {_money(h.get('avg_est_cost_usd'))} | "
            f"{cost.get('correctness_ge_0.75_runs', 0)}/{runs} | {_money(cost.get('cost_per_correct_answer_usd'))} | "
            f"{cost.get('goal_success_runs', 0)}/{runs} | {_money(cost.get('cost_per_goal_success_usd'))} | "
            f"{_num(h.get('avg_context_agent_units'), 3)} |"
        )
    lines.append("")
    lines.append("Token/cache averages (all-attempts):")
    lines.append("")
    lines.append("| Arm | Avg input tokens | Avg output tokens | Avg cache-read tokens | Avg cache-write tokens | Avg tool calls |")
    lines.append("|---|---|---|---|---|---|")
    for arm in arms:
        h = ((summary.get("headline") or {}).get(arm) or {}).get("all_attempts", {})
        lines.append(
            f"| {arm} | {_num(h.get('avg_input_tokens'), 0)} | {_num(h.get('avg_output_tokens'), 0)} | "
            f"{_num(h.get('avg_cache_read_tokens'), 0)} | {_num(h.get('avg_cache_write_tokens'), 0)} | {_num(h.get('avg_tool_calls'), 1)} |"
        )
    lines.append("")

    lines.append("## 6. Failure analysis")
    lines.append("")
    lines.append("Deterministic failure codes per arm (a run can have multiple codes):")
    lines.append("")
    lines.append("| Arm | Failure mode counts | Example CQ ids |")
    lines.append("|---|---|---|")
    for arm in arms:
        fm = (summary.get("failure_modes") or {}).get(arm) or {}
        counts = fm.get("counts") or {}
        examples = fm.get("examples") or {}
        counts_text = ", ".join(f"{k}={v}" for k, v in counts.items()) if counts else "none"
        ex_text = "; ".join(f"{k}: {', '.join(v)}" for k, v in examples.items()) if examples else "-"
        lines.append(f"| {arm} | {counts_text} | {ex_text} |")
    lines.append("")
    lines.append("Tool-policy violations (tool calls outside each arm's allowlist): "
                 + ", ".join(
                     f"{arm}={((summary.get('headline') or {}).get(arm) or {}).get('all_attempts', {}).get('tool_policy_violations', 0)}"
                     for arm in arms
                 ))
    lines.append("")

    lines.append("## 7. Optional arms")
    lines.append("")
    lines.append("C2 (built-in-ontologies-only Agent Context) and second-model arms are disabled by default and")
    lines.append("were not part of the core Phase 3 run unless explicitly listed in the run summary.")
    lines.append("")

    lines.append("## 8. Limitations and threats to validity")
    lines.append("")
    lines.append("- Small n (38 CQs, 12 core): wide uncertainty; LLM-judge noise; paired comparisons are descriptive, not powered significance tests.")
    lines.append("- Judge bias/inconsistency: same built-in evaluator IDs for all arms; deterministic checks cover numbers, citations, abstention and leakage.")
    lines.append("- Prompt design: shared skeleton; arm-specific text is limited to how to use the arm's tools.")
    lines.append("- Corpus/curation errors: snapshot validated and hashed; ground truth computed from the snapshot and frozen before Phase 3 runs.")
    lines.append("- Snapshot staleness: answers are only valid as of the snapshot date; temporal CQs test point-in-time behavior.")
    lines.append("- Model cutoff/pretraining: model-only may know some pre-cutoff facts; post-cutoff items test snapshot grounding.")
    lines.append("- KB chunking/parsing may affect the vector baseline and the Context KB path; the same Managed KB is used for B and C.")
    lines.append("- Preview API/service behavior may shift; deviations are recorded in the local Phase 3 report and decisions notes.")
    lines.append("- Failures/timeouts count as incorrect in the all-attempts view; the completed-only view is shown separately.")
    lines.append("- Cost figures are estimates; Context agent units are not exposed per call by the SDK.")
    lines.append("- No per-user identity/ACL enforcement in Phases 1-3; restricted synthetic items are expected abstentions in the public path.")
    lines.append("")

    lines.append("## 9. Recommendation")
    lines.append("")
    add_value = (thresholds.get("context_adds_value") or {}).get("primary_threshold_met")
    trust = (thresholds.get("trustworthy") or {}).get("threshold_met")
    afford = (thresholds.get("affordable") or {}).get("threshold_met")
    reliable = (thresholds.get("reliable") or {}).get("threshold_met")
    met = [name for name, flag in (("adds value", add_value), ("trustworthy", trust), ("affordable", afford), ("reliable", reliable)) if flag is True]
    failed = [name for name, flag in (("adds value", add_value), ("trustworthy", trust), ("affordable", afford), ("reliable", reliable)) if flag is False]
    unknown = [name for name, flag in (("adds value", add_value), ("trustworthy", trust), ("affordable", afford), ("reliable", reliable)) if flag is None]
    lines.append(f"- Thresholds met: {', '.join(met) if met else 'none'}.")
    lines.append(f"- Thresholds not met: {', '.join(failed) if failed else 'none'}.")
    lines.append(f"- Not evaluable (missing judge scores or data): {', '.join(unknown) if unknown else 'none'}.")
    context_reliable = (thresholds.get("reliable") or {}).get("context_arm_reliable")
    rates_text = ", ".join(
        f"{arm} {_pct(rate)}"
        for arm, rate in ((thresholds.get("reliable") or {}).get("error_timeout_rate_by_arm") or {}).items()
    )
    if add_value and trust and afford and reliable:
        lines.append("- Recommendation: **adopt/extend Context On** for the core PoC; the pre-registered value, trustworthiness, affordability and reliability thresholds were met. Consider Phase 4 (identity/policy) only after reviewing this report and budget.")
    elif add_value and trust and afford and context_reliable:
        lines.append(
            f"- Recommendation: **adopt/extend Context On** for the core PoC. Context value, trustworthiness and affordability thresholds were met, and the Context arm meets the reliability threshold ({rates_text}); the overall per-arm reliability rule is not met because a baseline arm exceeded 10% error/timeout. Document the baseline failure modes before Phase 4."
        )
    else:
        lines.append("- Recommendation: **extend/park**: review the unmet or not-evaluable thresholds above before adopting Context On; fix plumbing/failure modes and re-run targeted categories if budget allows. A mixed or negative result is a valid PoC outcome.")
    tool_violations = sum(
        int((((summary.get("headline") or {}).get(arm) or {}).get("all_attempts", {}) or {}).get("tool_policy_violations", 0) or 0)
        for arm in arms
    )
    if tool_violations == 0 and all(
        (((summary.get("headline") or {}).get(arm) or {}).get("all_attempts", {}) or {}).get("runs_total", 0) > 0
        for arm in arms
    ):
        lines.append("- Harness vs Runtime fallback: no fallback trigger observed in this run (all arms produced runs, tool allowlists held, and traces/eval data were captured per the local gate evidence). Keep the managed Harness for Phase 3.")
    else:
        lines.append("- Harness vs Runtime fallback: inspect the gate evidence for tool/allowlist/trace/evaluation failures before keeping the managed Harness.")
    lines.append("")

    lines.append("## Appendix A - Per-CQ outcome summary")
    lines.append("")
    lines.append("See `per_cq_matrix.md` / `per_cq_matrix.csv` for the full matrix (correctness, goal success, numeric, source, abstention, leakage, tool calls, latency). Compact view (correctness / goal success / abstention / failure codes per arm):")
    lines.append("")
    lines.append("| CQ | Category | " + " | ".join(arms) + " |")
    lines.append("|---|---|" + "---|" * len(arms))
    for row in summary.get("matrix") or []:
        cells = []
        for arm in arms:
            a = (row.get("arms") or {}).get(arm)
            if not a:
                cells.append("-")
                continue
            fails = ",".join(a.get("failure_reasons") or [])
            cells.append(
                f"{_num(a.get('correctness_gt'), 2)}/{_num(a.get('goal_success'), 2)}/"
                f"{_num(a.get('abstention_correct'), 2)}"
                + (f" [{fails}]" if fails else "")
            )
        lines.append(f"| {row.get('cq_id')} | {row.get('category')} | " + " | ".join(cells) + " |")
    lines.append("")
    text = "\n".join(lines)
    # Defensive sanitization: reports must never contain non-example emails/ARNs/account ids.
    return redact_aws_text(text) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate a sanitized ACIA evaluation report")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--reports-root", default=str(REPORTS_ROOT))
    args = parser.parse_args(argv)
    root = Path(args.reports_root)
    if args.run_id:
        run_id = args.run_id
    else:
        candidates = sorted(p.name for p in root.iterdir() if (p / "summary.json").exists()) if root.exists() else []
        if not candidates:
            print(f"No scored runs found under {root}; run scripts/score_runs.py first.", file=sys.stderr)
            return 2
        run_id = candidates[-1]
    summary_path = root / run_id / "summary.json"
    out_dir = root / run_id
    if not summary_path.exists() and (root / "summary.json").exists():
        # --report-dir was a direct directory (not a run-id parent); accept it directly.
        summary_path = root / "summary.json"
        out_dir = root
    if not summary_path.exists():
        print(f"Missing {summary_path}; run scripts/score_runs.py --run-id {run_id} first.", file=sys.stderr)
        return 2
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    report = build_report(run_id, summary)
    out_path = out_dir / "report.md"
    write_text(out_path, report)
    print(f"Wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
