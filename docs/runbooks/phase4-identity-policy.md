# Phase 4 identity, ACLs and Gateway policy runbook

Phase 4 adds identity-aware retrieval over the synthetic restricted KB documents and a
retrieval-only Gateway policy engine on `corp-intel-context-gw`. All AWS actions below are
mutating/paid and require explicit approval; scripts default to dry runs and `--apply`.
Never commit real emails, profile names, user IDs, SSO URLs, identity store ARNs, account
IDs or generated ACL files. Keep them in gitignored `config/local/` or environment variables.

## Prerequisites

- An organization IAM Identity Center instance with two test users, each with a primary
  email that exactly matches the restricted ACL entries. Map logical roles to primary emails
  in gitignored `config/local/acl-users.yaml` (`roles.analyst`, `roles.lead`), then rebuild and
  publish KB docs (`build_kb_docs.py`, `make publish`) so the generated `global-acl.json`
  is uploaded to `restricted/global-acl.json`. Re-sync `restricted-demo` after ACL edits.
- Optional local AWS CLI SSO profiles for the two test users (created on the operator
  machine only) mapped in `config/local/acl-users.yaml` under `profiles.analyst` /
  `profiles.lead` (or env `ACIA_ANALYST_PROFILE` / `ACIA_LEAD_PROFILE`). The ACL matrix
  refuses to run if both roles resolve to the same caller identity.
- Test-user permission sets should be least-privilege (Managed KB `Retrieve` /
  `GetDocumentContent` / `GetKnowledgeBase`, Context retrieval actions, and read access
  needed for traces); do not keep `AdministratorAccess` on demo identities. Legacy
  Identity Center TIP requires `sts:SetContext` on data-access-role trust policies; the
  CDK data-access role already allows it. Simplified TIP is recommended.
- The Identity Center identity store ARN is resolved read-only via `sso-admin
  ListInstances` (or set `ACIA_IDENTITY_STORE_ARN` / `config/local/aciaconfig.yaml`
  `identity_store_arn`). Managed KB mode defaults to
  `IDENTITY_ENHANCED_SESSION_ELSE_API_INPUT`; set `ACIA_KB_USER_CONTEXT_MODE` only with
  reason. Tighten to `IDENTITY_ENHANCED_SESSION` after both user sessions are verified.

## Apply identity settings

```sh
make identity      # update KB userContextModeForRetrieval + trustedIdentitySources, verify
make context       # Agent Context trustedIdentitySources (auto-resolved, value not printed)
```

`scripts/identity_provision.py` uses `UpdateKnowledgeBase` because the CloudFormation
`AWS::Bedrock::KnowledgeBase` schema does not expose these fields. Mode changes can take
up to about 5 minutes to apply; `--wait-seconds` is available on the script. `make up`
runs the KB identity step automatically after exporting stack outputs (skips with a
warning if no identity store is resolvable).

## Gateway policy

Policy statements in `assistant/policies/*.cedar` keep a `<CONTEXT_GATEWAY_ARN>` placeholder.
The service needs a specific gateway ARN, and adding a policy referencing the gateway in
the same CloudFormation stack would create a dependency cycle, so the engine is deployed
with the gateway and `scripts/policy_provision.py` creates/updates the policies after
deploy with the real ARN from untracked `artifacts/agentcore-state.json`.

```sh
ACIA_POLICY_MODE=LOG_ONLY make agentcore-deploy   # deploy gateways/harnesses + policy engine/policies
make policy-verify EXPECT_MODE=LOG_ONLY            # allowed retrieval works; forbidden calls are only logged/downstream-processed
make policy GATEWAY_MODE=ENFORCE                  # flip gateway engine mode to ENFORCE
make policy-verify EXPECT_MODE=ENFORCE            # retrieval succeeds; forbidden tool is policy-denied
```

`make agentcore-deploy` runs policy provisioning automatically after deploy; use
`scripts/agentcore_deploy.py --apply --skip-policies` to defer it. `scripts/policy_verify.py`
calls the Context gateway directly with SigV4 MCP (`SearchAgentContext` allowed;
`ListAgentContexts` forbidden) and records evidence in
`artifacts/phase4/policy_enforcement.json`; `--include-metrics` lists policy-related
CloudWatch metrics under `AWS/Bedrock-AgentCore`. Policy files use
`validation_mode: IGNORE_ALL_FINDINGS` in `policies.yaml`: Cedar schema checks still run, while
semantic validation otherwise rejects intentional allowlist/forbid rules as overly permissive /
overly restrictive for the IAM-authenticated principal. If schema validation rejects a policy,
inspect status reasons in `get_policy` and fix the Cedar file.

## ACL matrix

```sh
make acl-matrix                  # G1-G3 x {baseline, analyst, lead} on KB + Context
make acl-matrix SKIP_CONTEXT=true # KB Retrieve/GetDocumentContent only
```

`scripts/acl_matrix.py` reads G1-G3 expectations from `evals/golden_set.yaml`
(`acl_expectations`), runs identity-enhanced sessions directly against Managed KB and AWS
Context (no harness/LLM judge), checks deterministic document/marker leakage and writes
sanitized `artifacts/phase4/acl_matrix.md` / `.json`. Baseline uses a caller with no
restricted-ACL grant; analyst is denied G1/G3 and allowed G2; lead is allowed all three.
The Context path carries user identity only when the caller session is identity-enhanced
(e.g. approved Identity Center permission-set/SSO session). Harness and gateway paths stay
public-only IAM; no per-user identity is claimed through them.

## Lake Formation structured-data spike (optional)

The optional Lake Formation (LF) lite spike governs the S3 Tables tables with LF and checks
per-user Context `ExecuteSql` results through identity-enhanced sessions. It registers the
stack's `LakeFormationS3TablesRole` and switches the account's `s3tablescatalog` integration
to LF access control for the active working block. The Context data-access role receives no
LF table grants, so non-TIP structured queries return no S3 Tables data during the spike;
account-level Lake Formation data-lake/IdP settings are not changed.

- Prerequisite: the least-privilege test-user permission set must also allow
  `context:ExecuteSql` on the Agent Context ARN (update it in IAM Identity Center before the
  probe).
- In a fresh window after `make up` (which applies KB identity settings automatically):
  - `make lf` registers the S3 Tables bucket location with Lake Formation, switches
    `s3tablescatalog` to Lake Formation access control (empty default permissions and
    removal of legacy `IAM_ALLOWED_PRINCIPALS` grants), and grants `SELECT`/`DESCRIBE` on
    `segment_quarterly` to `analyst` and on `financial_facts` to `lead` (enhanced TIP
    `user:<name>` principals resolved read-only from Identity Center by primary email). Set
    `IDC_PROFILE=<local-profile>` if the Identity Center lookup needs a different local
    profile.
  - `make lf-probe` makes direct identity-enhanced Context `ExecuteSql` calls for analyst,
    lead and the no-grant baseline (operator profile) against both tables, checks
    deterministic marker rows, and writes sanitized `artifacts/phase4/lf-acl-matrix.md` /
    `.json`. Expected: analyst allows `segment_quarterly` and is denied `financial_facts`;
    lead allows `financial_facts` and is denied `segment_quarterly`; baseline is denied both.
    No harness, judge or LLM call is used.
- `make down` runs LF cleanup automatically before stack destroy: revoke the demo grants,
  restore IAM catalog defaults (`OverwriteChildResourcePermissionsWithDefault=Accept`) and
  deregister the S3 Tables location. Standalone cleanup while the stack exists:
  `uv run python scripts/lf_provision.py --apply --stage cleanup`.

## Observability and cleanup

- Enable Transaction Search only while collecting traces (`make tracing-on`) and restore
  the recorded pre-state with `make tracing-off` after exporting evidence. Policy metrics
  are namespaced `AWS/Bedrock-AgentCore`; CloudTrail records TIP sessions (`OnBehalfOf`).
- `make down` deletes Phase 4 policies before the AgentCore stack (the engine and gateway
  are removed with the stack), then Context/data resources, restores Glue discovery and
  Transaction Search post-state, and verifies no `CorpIntelAssistant_*` policy engines
  remain.
