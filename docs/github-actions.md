# Optional GitHub Actions design note (backlog; not implemented)

These workflows are **later backlog, not part of the Phase 5 core** and are not tracked under
`.github/workflows/` yet. Implement only if explicitly requested; the local CLI/Makefile flow is
the primary path.

## Constraints

- **Manual only:** `workflow_dispatch` trigger only - no `push`, `pull_request`, `schedule` or
  tag triggers. No automatic deploys or evaluations on PRs.
- **No static AWS keys:** GitHub OIDC federation to a dedicated least-privilege deploy role,
  stored as an Environment variable (`AWS_ROLE_ARN`); region/model defaults as Environment or
  repository variables. Account IDs and role ARNs stay in GitHub configuration, never in YAML.
- **Protected Environment:** attach workflows to a GitHub Environment with required reviewers;
  add a `concurrency` group so deploy/eval runs never overlap.
- **Working directory:** run steps with `defaults.run.working-directory: acia`.
- **Budget and freeze gates:** require a `confirm_spend` boolean; record the budget read and
  projected cost input; keep the Phase 3 evaluation freeze (no full/pilot eval or batch judge
  rerun without a separately approved cost estimate).
- **No secrets in logs:** scripts already redact account IDs/ARNs/emails; upload only sanitized
  reports/summaries as artifacts, never raw run transcripts, traces, `artifacts/`, or local
  config.

## Planned workflows

1. `acia-deploy.yml` (at workspace repo root `.github/workflows/`): inputs `action`
   (`deploy` | `destroy` | `status`), `confirm_spend`, optional hosted UI checkbox (`flag
   ENABLE_HOSTED_UI`). Runs `make up` / `make down` / local `corp-intel status` (or dry-run
   checks); destroy verifies zero tagged resources remain and tracing post-state is applied.
2. `acia-eval.yml`: inputs `scope` (`core` | `all`), `arms`, `model`, `repeat`,
   `confirm_spend`, `deploy_first` (optional). Dry-run by default; pilots first if `all`;
   uploads sanitized reports only; never auto-deploys on push.

## One-time admin bootstrap (approval required)

1. Register an IAM OIDC identity provider for GitHub in the target account (or confirm one
   exists) and create a deploy/eval role scoped to this repository, branch and protected
   Environment with least-privilege permissions for CDK deploy/teardown, AgentCore CLI,
   Context scripts and KB sync.
2. Grant the role only the required services/actions; budgets and teardown checks belong in the
   workflow guardrails.
3. Configure GitHub Environment variables/secrets and required reviewers; store no long-lived
   AWS credentials. This account-level trust change is not part of the automated PoC and
   requires explicit approval.
