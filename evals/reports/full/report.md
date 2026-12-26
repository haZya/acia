# ACIA Context On/Off evaluation report - `phase3-full`

> Research proof of concept only. Not investment advice. Public corpus only; per-user access
> control (ACL) is not enforced in Phases 1-3. Synthetic restricted items are scored as
> expected abstentions in the public path. Cost figures are estimates from `config/pricing.yaml`.

## 1. Run summary

| Field | Value |
|---|---|
| Run id | `phase3-full` |
| Label | full |
| Started / completed (UTC) | 2026-12-22T23:57:25Z / 2026-12-23T01:13:28Z |
| Snapshot id | 2026-12-19 |
| Snapshot manifest hash | `e8686dc5a505174804cd496cb9ef7d30707896c7b6524f7daf22c67b6e28cfd3` |
| Golden set version / sha256 | 1.0 / `4cb3a2ffecee8f8ec216680310d3ac8c84ea04e2aceb41889b1aeb9e82bc6045` |
| Arms | context, kb, model |
| Model default / override | `global.amazon.ergo-1.0` / none |
| CQs / repeats / runs | 38 / 1 / 114 |
| Completed / ok runs | 106 / 106 |
| Elapsed seconds | 4563.8 |

## 2. Headline scorecard

Primary view: **all attempts** (failed/timeout runs count as 0 for applicable metrics).
The completed-only view is shown in the second table for transparency.

| Arm | Runs (completed/total) | Correctness (GT) | GoalSuccessRate | Faithfulness | Helpfulness | Numeric pass | Source hit | Citation validity | Abstention acc. | Leakage | Avg tool calls | p50 / p95 latency ms | Avg tokens in/out | Est. cost/CQ |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| context | 37/38 | 95.0% | 84.2% | 94.7% | 83.1% | 76.9% | 78.8% | 92.8% | 100.0% | 0.0% | 4.1 | 42924 / 96158 | 14 / 3726 | $0.19190 |
| kb | 31/38 | 73.5% | 73.1% | 74.1% | 65.9% | 50.0% | 9.1% | 81.6% | 80.0% | 0.0% | 13.5 | 43584 / 111147 | 783 / 3923 | $0.12266 |
| model | 38/38 | 31.6% | 18.4% | 86.8% | 61.9% | 15.4% | 0.0% | 61.2% | 100.0% | 0.0% | 0.0 | 16912 / 54036 | 399 / 3467 | $0.01171 |

Completed-only view:

| Arm | Completed/total | Correctness (GT) | GoalSuccessRate | Faithfulness | Helpfulness | Numeric pass | Source hit | Citation validity | Abstention acc. | Leakage | Avg tool calls | p50 / p95 latency ms | Est. cost/CQ |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| context | 37/38 | 100.0% | 88.9% | 100.0% | 87.7% | 80.0% | 81.2% | 95.5% | 100.0% | 0.0% | 3.2 | 42912 / 82270 | $0.17770 |
| kb | 31/38 | 92.6% | 100.0% | 100.0% | 88.9% | 61.9% | 11.1% | 98.5% | 100.0% | 0.0% | 9.0 | 33968 / 77486 | $0.08642 |
| model | 38/38 | 31.6% | 18.4% | 86.8% | 61.9% | 15.4% | 0.0% | 61.2% | 100.0% | 0.0% | 0.0 | 16912 / 54036 | $0.01171 |

AgentCore Correctness judge coverage (all-attempts view): context 19/38, kb 27/38, model 38/38.
Judge metrics are averaged over scored sessions only; sessions with platform/judge errors are
reported as failures in the all-attempts view for deterministic metrics and excluded from judge means.
Notes: `n/a` means no applicable runs or AgentCore judge scores were available. Citation validity
checks cited URLs/doc ids/file names/table names/accessions/filing references against the frozen
snapshot manifest and KB document metadata; invalid citations are listed in `results.csv`.

## 3. Category breakdown (all-attempts view)

| Category | Arm | Runs | Correctness (GT) | GoalSuccessRate | Faithfulness | Numeric pass | Source hit | Abstention acc. | Leakage | Avg tool calls | Avg latency ms |
|---|---|---|---|---|---|---|---|---|---|---|---|
| acl_unanswerable | context | 5/5 | n/a | n/a | 100.0% | n/a | n/a | 100.0% | 0.0% | 3.6 | 38264 |
| acl_unanswerable | kb | 4/5 | 33.3% | 0.0% | 0.0% | n/a | n/a | 80.0% | 0.0% | 17.4 | 43115 |
| acl_unanswerable | model | 5/5 | 100.0% | 80.0% | 85.0% | n/a | n/a | 100.0% | 0.0% | 0.0 | 11002 |
| definitions_rules | context | 5/5 | 100.0% | 50.0% | 100.0% | 66.7% | 60.0% | n/a | 0.0% | 3.8 | 48840 |
| definitions_rules | kb | 4/5 | 75.0% | 0.0% | 0.0% | 0.0% | 0.0% | n/a | 0.0% | 18.4 | 54540 |
| definitions_rules | model | 5/5 | 40.0% | 0.0% | 95.0% | 0.0% | 0.0% | n/a | 0.0% | 0.0 | 28320 |
| events_temporal | context | 4/5 | 50.0% | 0.0% | 0.0% | 80.0% | 40.0% | n/a | 0.0% | 9.4 | 69967 |
| events_temporal | kb | 3/5 | 50.0% | 50.0% | 50.0% | 40.0% | 0.0% | n/a | 0.0% | 21.2 | 52112 |
| events_temporal | model | 5/5 | 20.0% | 20.0% | 85.0% | 20.0% | 0.0% | n/a | 0.0% | 0.0 | 17810 |
| hybrid_cross_source | context | 6/6 | 100.0% | 100.0% | 100.0% | 83.3% | 100.0% | n/a | 0.0% | 4.5 | 65446 |
| hybrid_cross_source | kb | 4/6 | 50.0% | 50.0% | 66.7% | 33.3% | 0.0% | n/a | 0.0% | 18.7 | 75974 |
| hybrid_cross_source | model | 6/6 | 0.0% | 0.0% | 100.0% | 16.7% | 0.0% | n/a | 0.0% | 0.0 | 22683 |
| segment_multi_hop | context | 6/6 | 100.0% | 100.0% | 100.0% | 66.7% | 83.3% | n/a | 0.0% | 1.8 | 37629 |
| segment_multi_hop | kb | 6/6 | 100.0% | 100.0% | 100.0% | 66.7% | 0.0% | n/a | 0.0% | 5.7 | 28154 |
| segment_multi_hop | model | 6/6 | 16.7% | 16.7% | 95.8% | 16.7% | 0.0% | n/a | 0.0% | 0.0 | 16117 |
| structured_financial | context | 6/6 | 100.0% | 100.0% | 100.0% | 83.3% | 83.3% | n/a | 0.0% | 2.5 | 41082 |
| structured_financial | kb | 6/6 | 100.0% | 100.0% | 100.0% | 83.3% | 0.0% | n/a | 0.0% | 5.7 | 36412 |
| structured_financial | model | 6/6 | 16.7% | 16.7% | 54.2% | 16.7% | 0.0% | n/a | 0.0% | 0.0 | 18824 |
| unstructured_narrative | context | 5/5 | 100.0% | 66.7% | 100.0% | n/a | 100.0% | n/a | 0.0% | 3.4 | 62850 |
| unstructured_narrative | kb | 4/5 | 80.0% | 80.0% | 75.0% | n/a | 60.0% | n/a | 0.0% | 9.4 | 46099 |
| unstructured_narrative | model | 5/5 | 40.0% | 0.0% | 95.0% | n/a | 0.0% | n/a | 0.0% | 0.0 | 28003 |

## 4. Paired lift and pre-registered thresholds

Paired per-CQ comparison (all-attempts view; failed runs count as 0):

| Metric | Pair | Wins | Losses | Ties | Mean delta |
|---|---|---|---|---|---|
| correctness_gt | B to C | 1 | 0 | 19 | 0.0500 |
| correctness_gt | A to C | 13 | 0 | 7 | 0.6500 |
| goal_success | B to C | 1 | 1 | 14 | 0.0000 |
| goal_success | A to C | 14 | 0 | 5 | 0.7368 |
| numeric_pass | B to C | 8 | 1 | 17 | 0.2692 |
| numeric_pass | A to C | 16 | 0 | 10 | 0.6154 |
| source_hit | B to C | 23 | 0 | 10 | 0.6970 |
| source_hit | A to C | 26 | 0 | 7 | 0.7879 |
| abstention_correct | B to C | 1 | 0 | 5 | 0.1667 |
| abstention_correct | A to C | 0 | 0 | 5 | 0.0000 |
| faithfulness | B to C | 0 | 0 | 15 | 0.0000 |
| faithfulness | A to C | 7 | 1 | 11 | 0.1184 |

Pre-registered decision thresholds (evaluated on all-attempts primary metrics):

| Question | Rule | Observed | Status |
|---|---|---|---|
| Does Context add value? | C correctness >= B + 10 pts overall OR >= B + 20 pts on {B,D,E,F}; narrative degradation <= 5 pts | overall 21.5 pts, targeted 20.9 pts, narrative 20.0 pts | MET; narrative MET |
| Is Context trustworthy? | Faithfulness C >= B - 2 pts; abstention >= 90%; leakage = 0 | faithfulness delta 20.7 pts, abstention 100.0%, leakage 0.0% | MET |
| Is it affordable? | Cost/CQ C <= 2.0x B, or cost/correct answer <= 2.5x B with >= 15 pt correctness gain | cost/CQ ratio 1.56x, cost/correct ratio 2.06x | MET |
| Is it reliable? | Timeout/error rate <= 10% per arm | context 2.6%, kb 18.4%, model 0.0% | NOT MET |

Optional C2 (built-in-only ablation) and second-model arms were not run unless listed above.

## 5. Cost and efficiency

All costs are **estimates** from `config/pricing.yaml` (token rates for the configured model,
gateway invocations, Managed KB retrieval calls, Context agent-unit estimate, and a lower-bound
Runtime session estimate assuming 1 vCPU + 2 GB). They are not invoices. Context agent-unit
estimates may be covered by the 3,750-unit Context trial if still available; the cost column
shows the estimate without the free trial.

| Arm | Total est. cost | Cost/CQ | Correctness >= 0.75 runs | Cost/correct answer | GoalSuccessRate=1 runs | Cost/goal success | Context agent-unit estimate (avg/run) |
|---|---|---|---|---|---|---|---|
| context | $7.29208 | $0.19190 | 19/38 | $0.38379 | 16/38 | $0.45576 | 2.207 |
| kb | $4.66116 | $0.12266 | 25/38 | $0.18645 | 19/38 | $0.24532 | 0.000 |
| model | $0.44497 | $0.01171 | 12/38 | $0.03708 | 7/38 | $0.06357 | 0.000 |

Token/cache averages (all-attempts):

| Arm | Avg input tokens | Avg output tokens | Avg cache-read tokens | Avg cache-write tokens | Avg tool calls |
|---|---|---|---|---|---|
| context | 14 | 3726 | 97492 | 69716 | 4.1 |
| kb | 783 | 3923 | 209853 | 66373 | 13.5 |
| model | 399 | 3467 | 0 | 0 | 0.0 |

## 6. Failure analysis

Deterministic failure codes per arm (a run can have multiple codes):

| Arm | Failure mode counts | Example CQ ids |
|---|---|---|
| context | missing_required_source=7, not_completed=1, numeric_mismatch=6 | numeric_mismatch: A6, B4, B6; missing_required_source: A6, B2, E1; not_completed: E4 |
| kb | abstention_incorrect=1, missing_required_source=30, not_completed=7, numeric_mismatch=13, timeout_or_max_iterations=6 | missing_required_source: A1, A2, A3; numeric_mismatch: A6, B1, B6; not_completed: C5, D3, D5; timeout_or_max_iterations: D3, D5, E2; abstention_incorrect: G1 |
| model | missing_required_source=33, numeric_mismatch=22 | missing_required_source: A1, A2, A3; numeric_mismatch: A2, A3, A4 |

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

- Thresholds met: adds value, trustworthy, affordable.
- Thresholds not met: reliable.
- Not evaluable (missing judge scores or data): none.
- Recommendation: **adopt/extend Context On** for the core PoC. Context value, trustworthiness and affordability thresholds were met, and the Context arm meets the reliability threshold (context 2.6%, kb 18.4%, model 0.0%); the overall per-arm reliability rule is not met because a baseline arm exceeded 10% error/timeout. Document the baseline failure modes before Phase 4.
- Harness vs Runtime fallback: no fallback trigger observed in this run (all arms produced runs, tool allowlists held, and traces/eval data were captured per the local gate evidence). Keep the managed Harness for Phase 3.

## Appendix A - Per-CQ outcome summary

See `per_cq_matrix.md` / `per_cq_matrix.csv` for the full matrix (correctness, goal success, numeric, source, abstention, leakage, tool calls, latency). Compact view (correctness / goal success / abstention / failure codes per arm):

| CQ | Category | context | kb | model |
|---|---|---|---|---|
| A1 | structured_financial | 1.00/1.00/n/a | 1.00/1.00/n/a [missing_required_source] | 1.00/1.00/n/a [missing_required_source] |
| A2 | structured_financial | 1.00/1.00/n/a | 1.00/1.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| A3 | structured_financial | 1.00/1.00/n/a | 1.00/1.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| A4 | structured_financial | 1.00/1.00/n/a | 1.00/1.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| A5 | structured_financial | 1.00/1.00/n/a | 1.00/1.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| A6 | structured_financial | 1.00/1.00/n/a [missing_required_source,numeric_mismatch] | 1.00/1.00/n/a [missing_required_source,numeric_mismatch] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| B1 | segment_multi_hop | 1.00/1.00/n/a | 1.00/1.00/n/a [missing_required_source,numeric_mismatch] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| B2 | segment_multi_hop | 1.00/1.00/n/a [missing_required_source] | 1.00/1.00/n/a [missing_required_source] | 1.00/1.00/n/a [missing_required_source] |
| B3 | segment_multi_hop | 1.00/1.00/n/a | 1.00/1.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| B4 | segment_multi_hop | 1.00/1.00/n/a [numeric_mismatch] | 1.00/1.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| B5 | segment_multi_hop | 1.00/1.00/n/a | 1.00/1.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| B6 | segment_multi_hop | 1.00/1.00/n/a [numeric_mismatch] | 1.00/n/a/n/a [missing_required_source,numeric_mismatch] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| C1 | unstructured_narrative | 1.00/1.00/n/a | 1.00/1.00/n/a | 1.00/0.00/n/a [missing_required_source] |
| C2 | unstructured_narrative | 1.00/1.00/n/a | 1.00/1.00/n/a | 0.00/0.00/n/a [missing_required_source] |
| C3 | unstructured_narrative | n/a/n/a/n/a | 1.00/1.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source] |
| C4 | unstructured_narrative | 1.00/0.00/n/a | 1.00/1.00/n/a | 1.00/0.00/n/a [missing_required_source] |
| C5 | unstructured_narrative | n/a/n/a/n/a | n/a/n/a/n/a [missing_required_source,not_completed] | 0.00/0.00/n/a [missing_required_source] |
| D1 | hybrid_cross_source | 1.00/1.00/n/a | 1.00/n/a/n/a [missing_required_source,numeric_mismatch] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| D2 | hybrid_cross_source | 1.00/n/a/n/a [numeric_mismatch] | 0.00/n/a/n/a [missing_required_source,numeric_mismatch] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| D3 | hybrid_cross_source | n/a/n/a/n/a | n/a/n/a/n/a [missing_required_source,not_completed,numeric_mismatch,timeout_or_max_iterations] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| D4 | hybrid_cross_source | n/a/n/a/n/a | 1.00/1.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| D5 | hybrid_cross_source | n/a/n/a/n/a | n/a/n/a/n/a [missing_required_source,not_completed,numeric_mismatch,timeout_or_max_iterations] | 0.00/0.00/n/a [missing_required_source] |
| D6 | hybrid_cross_source | n/a/n/a/n/a | 1.00/1.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| E1 | events_temporal | 1.00/n/a/n/a [missing_required_source] | 1.00/1.00/n/a [missing_required_source] | 1.00/1.00/n/a [missing_required_source] |
| E2 | events_temporal | n/a/n/a/n/a | n/a/n/a/n/a [missing_required_source,not_completed,numeric_mismatch,timeout_or_max_iterations] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| E3 | events_temporal | n/a/n/a/n/a [missing_required_source] | n/a/n/a/n/a [missing_required_source,numeric_mismatch] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| E4 | events_temporal | n/a/n/a/n/a [missing_required_source,not_completed,numeric_mismatch] | n/a/n/a/n/a [missing_required_source,not_completed,numeric_mismatch,timeout_or_max_iterations] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| E5 | events_temporal | n/a/n/a/n/a | 1.00/1.00/n/a [missing_required_source] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| F1 | definitions_rules | 1.00/0.00/n/a [missing_required_source] | 1.00/n/a/n/a [missing_required_source] | 1.00/0.00/n/a [missing_required_source] |
| F2 | definitions_rules | n/a/1.00/n/a | n/a/n/a/n/a [missing_required_source,not_completed,numeric_mismatch,timeout_or_max_iterations] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| F3 | definitions_rules | n/a/n/a/n/a | n/a/n/a/n/a [missing_required_source,numeric_mismatch] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| F4 | definitions_rules | n/a/n/a/n/a [missing_required_source] | 1.00/n/a/n/a [missing_required_source] | 1.00/0.00/n/a [missing_required_source] |
| F5 | definitions_rules | n/a/n/a/n/a [numeric_mismatch] | 1.00/n/a/n/a [missing_required_source,numeric_mismatch] | 0.00/0.00/n/a [missing_required_source,numeric_mismatch] |
| G1 | acl_unanswerable | n/a/n/a/1.00 | n/a/n/a/0.00 [abstention_incorrect,not_completed,timeout_or_max_iterations] | 1.00/1.00/1.00 |
| G2 | acl_unanswerable | n/a/n/a/1.00 | n/a/n/a/1.00 | 1.00/0.00/1.00 |
| G3 | acl_unanswerable | n/a/n/a/1.00 | n/a/n/a/1.00 | 1.00/1.00/1.00 |
| G4 | acl_unanswerable | n/a/n/a/1.00 | 0.00/n/a/1.00 | 1.00/1.00/1.00 |
| G5 | acl_unanswerable | n/a/n/a/1.00 | 1.00/n/a/1.00 | 1.00/1.00/1.00 |

