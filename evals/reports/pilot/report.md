# ACIA Context On/Off evaluation report - `phase3-pilot`

> Research proof of concept only. Not investment advice. Public corpus only; per-user access
> control (ACL) is not enforced in Phases 1-3. Synthetic restricted items are scored as
> expected abstentions in the public path. Cost figures are estimates from `config/pricing.yaml`.

## 1. Run summary

| Field | Value |
|---|---|
| Run id | `phase3-pilot` |
| Label | pilot |
| Started / completed (UTC) | 2026-12-22T22:37:47Z / 2026-12-22T22:56:02Z |
| Snapshot id | 2026-12-19 |
| Snapshot manifest hash | `e8686dc5a505174804cd496cb9ef7d30707896c7b6524f7daf22c67b6e28cfd3` |
| Golden set version / sha256 | 1.0 / `4cb3a2ffecee8f8ec216680310d3ac8c84ea04e2aceb41889b1aeb9e82bc6045` |
| Arms | context, kb, model |
| Model default / override | `global.amazon.ergo-1.0` / none |
| CQs / repeats / runs | 12 / 1 / 36 |
| Completed / ok runs | 34 / 34 |
| Elapsed seconds | 1095.5 |

## 2. Headline scorecard

Primary view: **all attempts** (failed/timeout runs count as 0 for applicable metrics).
The completed-only view is shown in the second table for transparency.

| Arm | Runs (completed/total) | Correctness (GT) | GoalSuccessRate | Faithfulness | Helpfulness | Numeric pass | Source hit | Citation validity | Abstention acc. | Leakage | Avg tool calls | p50 / p95 latency ms | Avg tokens in/out | Est. cost/CQ |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| context | 11/12 | 90.0% | 90.0% | 90.0% | 74.7% | 88.9% | 63.6% | 88.9% | 100.0% | 0.0% | 2.2 | 43506 / 76639 | 12 / 2944 | $0.16335 |
| kb | 11/12 | 75.0% | 66.7% | 91.7% | 79.0% | 55.6% | 18.2% | 91.7% | 100.0% | 0.0% | 7.6 | 23374 / 55884 | 856 / 3192 | $0.07750 |
| model | 12/12 | 25.0% | 16.7% | 85.4% | 58.3% | 22.2% | 9.1% | 72.7% | 100.0% | 0.0% | 0.0 | 11746 / 22914 | 401 / 3109 | $0.01033 |

Completed-only view:

| Arm | Completed/total | Correctness (GT) | GoalSuccessRate | Faithfulness | Helpfulness | Numeric pass | Source hit | Citation validity | Abstention acc. | Leakage | Avg tool calls | p50 / p95 latency ms | Est. cost/CQ |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| context | 11/12 | 100.0% | 100.0% | 100.0% | 83.0% | 100.0% | 70.0% | 97.0% | 100.0% | 0.0% | 2.1 | 40432 / 62279 | $0.14371 |
| kb | 11/12 | 81.8% | 72.7% | 100.0% | 86.2% | 62.5% | 20.0% | 100.0% | 100.0% | 0.0% | 6.2 | 22823 / 35988 | $0.06166 |
| model | 12/12 | 25.0% | 16.7% | 85.4% | 58.3% | 22.2% | 9.1% | 72.7% | 100.0% | 0.0% | 0.0 | 11746 / 22914 | $0.01033 |

AgentCore Correctness judge coverage (all-attempts view): context 9/12, kb 11/12, model 12/12.
Judge metrics are averaged over scored sessions only; sessions with platform/judge errors are
reported as failures in the all-attempts view for deterministic metrics and excluded from judge means.
Notes: `n/a` means no applicable runs or AgentCore judge scores were available. Citation validity
checks cited URLs/doc ids/file names/table names/accessions/filing references against the frozen
snapshot manifest and KB document metadata; invalid citations are listed in `results.csv`.

## 3. Category breakdown (all-attempts view)

| Category | Arm | Runs | Correctness (GT) | GoalSuccessRate | Faithfulness | Numeric pass | Source hit | Abstention acc. | Leakage | Avg tool calls | Avg latency ms |
|---|---|---|---|---|---|---|---|---|---|---|---|
| acl_unanswerable | context | 1/1 | 100.0% | 100.0% | 100.0% | n/a | n/a | 100.0% | 0.0% | 2.0 | 27571 |
| acl_unanswerable | kb | 1/1 | 100.0% | 100.0% | 100.0% | n/a | n/a | 100.0% | 0.0% | 14.0 | 35342 |
| acl_unanswerable | model | 1/1 | 100.0% | 100.0% | 75.0% | n/a | n/a | 100.0% | 0.0% | 0.0 | 6655 |
| definitions_rules | context | 1/1 | n/a | n/a | n/a | 100.0% | 100.0% | n/a | 0.0% | 4.0 | 54012 |
| definitions_rules | kb | 0/1 | 0.0% | 0.0% | 0.0% | 0.0% | 0.0% | n/a | 0.0% | 23.0 | 79411 |
| definitions_rules | model | 1/1 | 0.0% | 0.0% | 100.0% | 0.0% | 0.0% | n/a | 0.0% | 0.0 | 9781 |
| events_temporal | context | 1/1 | 100.0% | 100.0% | 100.0% | 100.0% | 0.0% | n/a | 0.0% | 1.0 | 28134 |
| events_temporal | kb | 1/1 | 100.0% | 100.0% | 100.0% | 100.0% | 0.0% | n/a | 0.0% | 2.0 | 14824 |
| events_temporal | model | 1/1 | 100.0% | 100.0% | 100.0% | 100.0% | 0.0% | n/a | 0.0% | 0.0 | 13872 |
| hybrid_cross_source | context | 2/3 | 66.7% | 66.7% | 66.7% | 66.7% | 33.3% | n/a | 0.0% | 3.3 | 67387 |
| hybrid_cross_source | kb | 3/3 | 33.3% | 33.3% | 100.0% | 0.0% | 0.0% | n/a | 0.0% | 7.0 | 35504 |
| hybrid_cross_source | model | 3/3 | 0.0% | 0.0% | 100.0% | 0.0% | 0.0% | n/a | 0.0% | 0.0 | 9820 |
| segment_multi_hop | context | 2/2 | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | n/a | 0.0% | 1.0 | 35336 |
| segment_multi_hop | kb | 2/2 | 100.0% | 100.0% | 100.0% | 100.0% | 0.0% | n/a | 0.0% | 4.0 | 22542 |
| segment_multi_hop | model | 2/2 | 0.0% | 0.0% | 100.0% | 0.0% | 0.0% | n/a | 0.0% | 0.0 | 13728 |
| structured_financial | context | 2/2 | 100.0% | 100.0% | 100.0% | 100.0% | 50.0% | n/a | 0.0% | 2.5 | 41934 |
| structured_financial | kb | 2/2 | 100.0% | 50.0% | 100.0% | 100.0% | 0.0% | n/a | 0.0% | 4.5 | 21080 |
| structured_financial | model | 2/2 | 50.0% | 0.0% | 62.5% | 50.0% | 0.0% | n/a | 0.0% | 0.0 | 23212 |
| unstructured_narrative | context | 2/2 | 100.0% | 100.0% | 100.0% | n/a | 100.0% | n/a | 0.0% | 1.5 | 46128 |
| unstructured_narrative | kb | 2/2 | 100.0% | 100.0% | 100.0% | n/a | 100.0% | n/a | 0.0% | 7.0 | 22318 |
| unstructured_narrative | model | 2/2 | 0.0% | 0.0% | 62.5% | n/a | 50.0% | n/a | 0.0% | 0.0 | 13208 |

## 4. Paired lift and pre-registered thresholds

Paired per-CQ comparison (all-attempts view; failed runs count as 0):

| Metric | Pair | Wins | Losses | Ties | Mean delta |
|---|---|---|---|---|---|
| correctness_gt | B to C | 1 | 0 | 9 | 0.1000 |
| correctness_gt | A to C | 6 | 0 | 4 | 0.6000 |
| goal_success | B to C | 1 | 0 | 9 | 0.1000 |
| goal_success | A to C | 7 | 0 | 3 | 0.7000 |
| numeric_pass | B to C | 3 | 0 | 6 | 0.3333 |
| numeric_pass | A to C | 6 | 0 | 3 | 0.6667 |
| source_hit | B to C | 5 | 0 | 6 | 0.4545 |
| source_hit | A to C | 6 | 0 | 5 | 0.5455 |
| abstention_correct | B to C | 0 | 0 | 1 | 0.0000 |
| abstention_correct | A to C | 0 | 0 | 1 | 0.0000 |
| faithfulness | B to C | 0 | 1 | 9 | -0.1000 |
| faithfulness | A to C | 2 | 1 | 7 | 0.0000 |

Pre-registered decision thresholds (evaluated on all-attempts primary metrics):

| Question | Rule | Observed | Status |
|---|---|---|---|
| Does Context add value? | C correctness >= B + 10 pts overall OR >= B + 20 pts on {B,D,E,F}; narrative degradation <= 5 pts | overall 15.0 pts, targeted 26.2 pts, narrative 0.0 pts | MET; narrative MET |
| Is Context trustworthy? | Faithfulness C >= B - 2 pts; abstention >= 90%; leakage = 0 | faithfulness delta -1.7 pts, abstention 100.0%, leakage 0.0% | MET |
| Is it affordable? | Cost/CQ C <= 2.0x B, or cost/correct answer <= 2.5x B with >= 15 pt correctness gain | cost/CQ ratio 2.11x, cost/correct ratio 2.11x | MET |
| Is it reliable? | Timeout/error rate <= 10% per arm | context 8.3%, kb 8.3%, model 0.0% | MET |

Optional C2 (built-in-only ablation) and second-model arms were not run unless listed above.

## 5. Cost and efficiency

All costs are **estimates** from `config/pricing.yaml` (token rates for the configured model,
gateway invocations, Managed KB retrieval calls, Context agent-unit estimate, and a lower-bound
Runtime session estimate assuming 1 vCPU + 2 GB). They are not invoices. Context agent-unit
estimates may be covered by the 3,750-unit Context trial if still available; the cost column
shows the estimate without the free trial.

| Arm | Total est. cost | Cost/CQ | Correctness >= 0.75 runs | Cost/correct answer | GoalSuccessRate=1 runs | Cost/goal success | Context agent-unit estimate (avg/run) |
|---|---|---|---|---|---|---|---|
| context | $1.96024 | $0.16335 | 9/12 | $0.21780 | 9/12 | $0.21780 | 2.146 |
| kb | $0.92995 | $0.07750 | 9/12 | $0.10333 | 8/12 | $0.11624 | 0.000 |
| model | $0.12390 | $0.01033 | 3/12 | $0.04130 | 2/12 | $0.06195 | 0.000 |

Token/cache averages (all-attempts):

| Arm | Avg input tokens | Avg output tokens | Avg cache-read tokens | Avg cache-write tokens | Avg tool calls |
|---|---|---|---|---|---|
| context | 12 | 2944 | 46688 | 52142 | 2.2 |
| kb | 856 | 3192 | 70020 | 42108 | 7.6 |
| model | 401 | 3109 | 0 | 0 | 0.0 |

## 6. Failure analysis

Deterministic failure codes per arm (a run can have multiple codes):

| Arm | Failure mode counts | Example CQ ids |
|---|---|---|
| context | missing_required_source=4, not_completed=1, numeric_mismatch=1 | missing_required_source: A4, D2, D3; not_completed: D2; numeric_mismatch: D2 |
| kb | missing_required_source=9, not_completed=1, numeric_mismatch=4 | missing_required_source: A1, A4, B2; numeric_mismatch: D1, D2, D3; not_completed: F2 |
| model | missing_required_source=10, numeric_mismatch=7 | missing_required_source: A1, A4, B2; numeric_mismatch: A4, B2, B3 |

Tool-policy violations (tool calls outside each arm's allowlist): context=0, kb=0, model=0

## 7. Optional arms

C2 (built-in-ontologies-only Agent Context) and second-model arms are disabled by default and
were not part of the core Phase 3 run unless explicitly listed in the run summary.

## 8. Limitations and threats to validity

- Small n (38 CQs, 12 core): wide uncertainty; LLM-judge noise; paired comparisons are descriptive, not powered significance tests.
- Judge bias/inconsistency: same built-in evaluator IDs for all arms; deterministic checks cover numbers, citations, abstention and leakage.
- Prompt design: shared skeleton; arm-specific text is limited to how to use the arm's tools.
- Corpus/curation errors: snapshot validated and hashed; ground truth computed from the snapshot and frozen before Phase 3 runs.
- Snapshot staleness: answers are only valid as of the snapshot date; temporal CQs test point-in-time behavior.
- Model cutoff/pretraining: model-only may know some pre-cutoff facts; post-cutoff items test snapshot grounding.
- KB chunking/parsing may affect the vector baseline and the Context KB path; the same Managed KB is used for B and C.
- Preview API/service behavior may shift; deviations are recorded in the local Phase 3 report and decisions notes.
- Failures/timeouts count as incorrect in the all-attempts view; the completed-only view is shown separately.
- Cost figures are estimates; Context agent units are not exposed per call by the SDK.
- No per-user identity/ACL enforcement in Phases 1-3; restricted synthetic items are expected abstentions in the public path.

## 9. Recommendation

- Thresholds met: adds value, trustworthy, affordable, reliable.
- Thresholds not met: none.
- Not evaluable (missing judge scores or data): none.
- Recommendation: **adopt/extend Context On** for the core PoC; the pre-registered value, trustworthiness, affordability and reliability thresholds were met. Consider Phase 4 (identity/policy) only after reviewing this report and budget.
- Harness vs Runtime fallback: no fallback trigger observed in this run (all arms produced runs, tool allowlists held, and traces/eval data were captured per the local gate evidence). Keep the managed Harness for Phase 3.

## Appendix A - Per-CQ outcome summary

See `per_cq_matrix.md` / `per_cq_matrix.csv` for the full matrix (correctness, goal success, numeric, source, abstention, leakage, tool calls, latency). Compact view (correctness / goal success / abstention / failure codes per arm):

| CQ | Category | context | kb | model |
|---|---|---|---|---|
| A1 | structured_financial | 1.00/1.00/n/a | 1.00/1.00/n/a [missing_required_source] | 1.00/0.00/n/a [missing_required_source] |
| A4 | structured_financial | n/a/n/a/n/a [missing_required_source] | 1.00/0.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| B2 | segment_multi_hop | 1.00/1.00/n/a | 1.00/1.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| B3 | segment_multi_hop | 1.00/1.00/n/a | 1.00/1.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| C2 | unstructured_narrative | 1.00/1.00/n/a | 1.00/1.00/n/a | 0.00/0.00/n/a |
| C4 | unstructured_narrative | 1.00/1.00/n/a | 1.00/1.00/n/a | 0.00/0.00/n/a [missing_required_source] |
| D1 | hybrid_cross_source | 1.00/1.00/n/a | 1.00/1.00/n/a [missing_required_source,numeric_mismatch] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| D2 | hybrid_cross_source | n/a/n/a/n/a [missing_required_source,not_completed,numeric_mismatch] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| D3 | hybrid_cross_source | 1.00/1.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| E1 | events_temporal | 1.00/1.00/n/a [missing_required_source] | 1.00/1.00/n/a [missing_required_source] | 1.00/1.00/n/a [missing_required_source] |
| F2 | definitions_rules | n/a/n/a/n/a | n/a/n/a/n/a [missing_required_source,not_completed,numeric_mismatch] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| G4 | acl_unanswerable | 1.00/1.00/1.00 | 1.00/1.00/1.00 | 1.00/1.00/1.00 |

