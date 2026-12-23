# AWS Greenlight for Agents: potential policy-authoring use (not implemented)

Status: **not implemented**. Phase 4 uses manual Cedar policies and a Gateway policy engine;
this note records where AWS Greenlight for Agents (Preview) would fit.

## Current policy path

- `corp-intel-context-gw` exposes the AWS Context MCP target through AgentCore Gateway.
- A `context_policy` PolicyEngine attaches to the gateway (`LOG_ONLY`, then `ENFORCE`).
- `assistant/policies/context_retrieval_allowlist.cedar` permits the four Context retrieval
  actions for `AgentCore::IamEntity` on the gateway ARN; `context_admin_forbid.cedar`
  explicitly denies curation, change-set, trace and admin tools.
- `scripts/policy_provision.py` renders the gateway ARN and provisions policies after deploy;
  `scripts/policy_verify.py` checks allowed and forbidden calls.

## Potential use

Greenlight is an agentic policy-authoring and validation lane, not a runtime enforcement
component. It could sit upstream of the existing PolicyEngine:

1. Give a supported Greenlight plugin read-only context on the gateway, policies, Cedar
   intent and a log-only engine.
2. Draft or refine Cedar/Dogwood statements for the same intent: default-deny; retrieval-only
   allowlist; explicit admin/curation forbid; optional session-aware rules such as an
   `ExecuteSql` quota or approval requirement.
3. Review proposals, assumptions and formal checks (simulation, analysis, property checks,
   test cases) before changing anything.
4. Carry approved changes manually into `assistant/policies/*.cedar` or a `.dogwood` policy,
   then apply with `scripts/policy_provision.py` and verify with `scripts/policy_verify.py`.

Greenlight's own `pb_<project>_...` policies are an authoring experiment to review and clean
up; checked-in policies remain the source of truth. If adopted, use a dedicated non-admin
role for enforce mode, start log-only, keep human approval, record findings as untracked
artifacts, and delete Greenlight-created projects, policies, S3 buckets and log groups.

## Why it is not implemented

- Manual Cedar policies already meet the Phase 4 objective and are verified deterministically.
- The supported Greenlight plugin requires Kiro, Claude Code or Codex on macOS/Linux and does
  not support Windows or OpenCode. Phase 4b is therefore skipped, not partially wired.
