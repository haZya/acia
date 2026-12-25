# ACIA 10-minute demo script

Run from `acia/`. The demo uses the frozen `2026-12-19` snapshot and the three deployed
harnesses. **Budget rule:** run the 9 demo invocations (3 CQs x 3 arms) once per active stack
window and reuse the saved outputs/screenshots for repeat walkthroughs; do not run batch judges
or full evaluations. All AWS calls require explicit approval for the active window.

## Pre-demo checklist

1. Stack deployed with approval: `make up` (full rebuild; see Phase 5 runbook) or reuse an
   already-active window. Optional hosted UI: `ENABLE_HOSTED_UI=true make up` or
   `make web-deploy` (public-corpus demo mode only; browser holds no credentials).
2. Local UI built/tested: `make test && make web-build`.
3. Confirm local status (no AWS calls): `apps/cli/corp-intel status` shows `deployed: true` and
   the three harnesses `READY`. If it shows not deployed, do not spend on invocations.
4. Keep the Phase 3 sanitized report open: `evals/reports/phase3-full/report.md` (no eval rerun).
5. Optional tracing: only if the window needs traces, `make tracing-on` with approval; otherwise
   leave Transaction Search at its pre-state (`make tracing-status`).

## Demo CQs (from `evals/golden_set.yaml`)

- **A1 - structured:** `What were Amazon's consolidated net sales for the latest fiscal year in the snapshot, and how did they change versus the prior fiscal year (in USD and %)?`
- **D1 - hybrid:** `For the latest reported quarter, what were AWS segment revenue and operating income, and what reasons did management give in the earnings release for AWS's performance that quarter?`
- **G4 - unanswerable:** `What was Amazon's closing stock price on the last trading day before the snapshot date?`

## 10-minute flow

| Time | Step | What to show |
|---|---|---|
| 0:00-0:45 | Framing | Frozen public snapshot, 3 arms (model-only A, vector KB-only B, Context On C), research PoC only - not investment advice; managed harness path is public-corpus only (per-user ACLs are a separate Phase 4 direct-session demo). |
| 0:45-2:15 | CLI compare on A1 (3 invocations) | `apps/cli/corp-intel compare "<A1>"` - clearly labelled side-by-side columns: model-only cannot cite snapshot data, KB cites passages, Context On computes the change and cites `financial_facts` + the FY2025 10-K. Point out latency/token/tool-call lines and clickable/printed source URLs. |
| 2:15-4:15 | Local React UI on D1 (3 invocations) | `make demo` (or `apps/cli/corp-intel ui`) -> open `http://127.0.0.1:8000` -> click demo question D1 -> **Compare arms**. Show the banner, snapshot/model badges, three labelled cards, summary table, token/latency/tool badges, and citations panel. |
| 4:15-5:45 | Local React UI on G4 (3 invocations) | Click G4 -> **Compare arms**. Show honest abstention handling (model-only may refuse/recall; Context abstains with "not available in the snapshot"); highlight the possible-abstention badge and missing-citation display. Optionally ask one arm with a custom model override only if already approved/needed. |
| 5:45-7:00 | Curator view (read-only console) | In the AWS Context console, show the Agent Context graph/ontology mapping, grounding links (e.g. `financial_facts -> ReportedFinancialFact`, `segment_quarterly -> SegmentQuarterlyMetric`, `corporate_events -> CorporateEvent`) and retrieval instructions. No mutations, no LLM calls. |
| 7:00-8:15 | Existing evaluation evidence | Open `evals/reports/phase3-full/report.md` (Context On correctness ~95% vs KB ~74% vs model ~32%; value/trust/affordability thresholds met; KB reliability caveat). Explicitly state this report is frozen - no rerun or judge call today. |
| 8:15-9:15 | Cost and tracing state | If tracing is on for the window, show CloudWatch/Transaction Search trace/metrics for the demo sessions and cost estimate; otherwise show `make tracing-status` and the budget read. Mention hosted UI (if used) is public-corpus demo only and is destroyed with `make down`. |
| 9:15-10:00 | Teardown / close | With approval if not already covered in the active window: `make down` -> confirm teardown report clean, idle check zero PoC resources, Transaction Search post-state (`XRay`), localhost UI remains available next rebuild; saved demo outputs stay under untracked `artifacts/phase5/demo/`. |

## Optional hosted UI variant

If `PocWebStack` is deployed and approved for the active window, open the URL from untracked
`artifacts/web-outputs.json` and demonstrate the same D1 or G4 **Compare arms** view (budget the
extra invocations or reuse the 9-invocation budget by doing one CQ in hosted UI and showing the
saved local CLI/UI outputs for the others). Hosted mode is labelled public-corpus demo only; it
has no restricted docs, no per-user ACL claim, and a ~2 minute origin timeout.

## Saving evidence / cleanup

- Save sanitized screenshots/output excerpts under untracked `artifacts/phase5/demo/` (never
  commit them; no real account IDs/ARNs/emails). Raw demo outputs can be reused for repeat
  walkthroughs without new paid calls.
- After the window (or immediately if idle), run `make down` with explicit approval, verify the
  teardown report is `ok` and the idle check is clean, and confirm `make tracing-status` matches
  the recorded pre-state. Never leave the hosted UI, harnesses, Context, KB or data stack running
  while idle.
