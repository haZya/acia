# ACIA project instructions

## Project guardrails (take precedence over the AWS guidance below)

- **Permission gate:** ask for explicit approval before any paid or mutating AWS
  action (`cdk bootstrap/deploy/destroy`, `agentcore deploy/remove`, `make up/down`,
  KB sync, S3/DynamoDB writes, Context `Create*`/`Update*`/`StartTask`/delete,
  harness invocation, eval runs, budget creation, Glue catalog discovery opt-in,
  Transaction Search changes, IAM/Identity Center changes, or anything likely to spend
  money). Approval for one action does not authorize the next. Allowed without
  asking: local tests, `cdk synth`, `--dry-run`, SDK model inspection and read-only
  AWS checks. See `docs/runbooks/README.md` for operator conventions.
- **Budget and lifecycle:** hard cap is **$50** for the PoC, with a **$45 soft
  target** for Phases 4-6 (post-Phase-3 actual ~$30; keep room for manual demo).
  Phase 3 full evaluation is frozen: no full/pilot eval rerun or AgentCore
  batch judge in Phases 4-6 without explicit approval and an upfront cost
  estimate; judge cost is not in per-run `est_cost_usd`, so track it from Cost
  Explorer/Budgets. Before any paid action, check actual spend + projected cost.
  Destroy when idle (`make down` at the end of each working block after
  exporting artifacts, `make up` to rebuild). CloudWatch Transaction Search is
  account/region-wide; record its pre-state, keep it on only while tracing or
  evals need it, and use `make tracing-on` / `make tracing-off` so only
  PoC-owned changes are restored or cleaned up.
- **Read-only AWS access:** use the project-level `aws` MCP server (configured in
  `opencode.jsonc`) for AWS reads. It should authenticate with a dedicated
  least-privilege profile/role, never an administrator role. Do not work around a
  read-only `AccessDenied` by switching profiles; stop and ask for approval for the
  specific action. Mutating or paid work approved by the requester uses the operator
  profile supplied through the environment.
- **Region:** default to `us-east-1` for this project unless a task says otherwise.
- **Local-only values:** real profile names, account IDs, ARNs, SSO URLs, emails,
  user IDs, credentials, cookies/tokens, generated ACL files, `.env*`,
  `config/local/`, `agentcore/.env.local`, `cdk.out/`, raw data, raw eval
  transcripts/traces and `artifacts/` must never be committed. Real configuration
  stays in environment variables or gitignored `config/local/`. Do not add profiles
  or widen IAM permissions without approval.
- **Docs:** keep `README.md` and docs concise and human-readable. Prefer short
  summaries over implementation narratives; how we got somewhere belongs in commit
  history and pull requests, not tracked phase reports.
- **Hygiene:** run `make hygiene` before every commit. Use placeholders
  (`<ACCOUNT_ID>`, `<LOCAL_PROFILE>`, `<READONLY_PROFILE>`, `<TEST_USER_1_EMAIL>`,
  `example.com`) in tracked files. If a real secret or identifier is ever committed,
  stop, notify the requester, rotate the secret, and do not silently rewrite history.
- **Optional features stay off by default:** Aurora (`ENABLE_AURORA=false`), hosted UI
  (`ENABLE_HOSTED_UI=false`), harness Memory, Context trace analysis, custom KMS
  keys, VPC-mode harness, COA, AWS Greenlight, GitHub Actions and Identity
  Center/Cognito changes. Phase 4/4b require explicit approval.
- **AWS skills:** Agent Toolkit skills are available on demand through the AWS MCP
  Server (`aws___search_documentation` with topic `agent_skills`, then
  `aws___retrieve_skill`); no local skill tree is vendored into this repository.
  The AWS guidance below is copied from
  [`aws/agent-toolkit-for-aws` `rules/aws-agent-rules.md`](https://github.com/aws/agent-toolkit-for-aws/blob/main/rules/aws-agent-rules.md)
  (Apache-2.0), as AWS recommends for project rules files; refresh it when updating
  the toolkit. See the [Rules files](https://docs.aws.amazon.com/agent-toolkit/latest/userguide/rules-files.html)
  documentation.

<!-- BEGIN AWS Agent Toolkit rules -->
# AWS Guidance

- Where these AWS rules conflict with the project's own instructions, the
  project's instructions take precedence.
- Prefer the AWS MCP Server for AWS interactions — it provides sandboxed
  execution, observability, and audit logging. If unavailable, use the
  AWS CLI directly.
- For any AWS task or question — building, configuring, migrating, debugging,
  or operating a service, writing SDK code, authoring CDK/CloudFormation, or
  answering how a service works — first call `aws___search_documentation` with
  topic `agent_skills` and load the matching skill with `aws___retrieve_skill`.
  Do this even when you believe you know the answer: skills carry current
  service behavior that your training may not. Prefer the skill's guidance over
  general knowledge. Skip it only for work that does not involve AWS.
- When uncertain about specific AWS details (API parameters, permissions,
  limits, error codes), verify against documentation rather than guessing.
  State uncertainty explicitly if you cannot confirm.
- Before reporting a count, a total, or that something does not exist, read
  every page of the results and search every Region and scope where it could
  be. If you could not, say the result is partial and name what you checked.
- To say what a system currently does, read what the runtime uses: the
  completed deployment, the alias or version that is invoked, the template the
  stack is running. A newer stored version, a draft, or a description field is
  not evidence of live behavior.
- Present a cause as confirmed only if data, configuration, or logs you read
  show it. Label anything else as unverified, and say what you would check
  next.
- Before you interpret the records that show a failure, such as error log
  lines, failed executions, or table items, read one of them whole, with
  every field. Don't truncate messages or select fields in your own code
  until you have.
- When an error says a value was undefined, null, empty, or missing, find
  the input, query result, or item that supplied that value. If the account
  shows why it was empty, such as no item matching the key, read that
  before you call the cause unverified.
- When a field in a record you read explains the result, such as an error
  counter, an empty array, a null, or a state value, name the field and its
  exact value in the answer, and say which record it came from.
- When the user asks a specific question or names a suspected cause, confirm
  or rule out each cause they raised, and do not offer alternatives your evidence
  does not support.
- When creating infrastructure, prefer infrastructure-as-code (AWS CDK or
  CloudFormation) over direct CLI commands.
- When working with infrastructure, follow AWS Well-Architected Framework
  principles.
- Do not use em dashes in AWS resource names or descriptions. Use
  hyphens instead.

## Before you conclude

- Before deciding the AWS account can't hold what the request asks for,
  look. List the places it could live, such as S3 buckets, databases, and
  log groups, and read what is there.
- Don't conclude that records are missing from metadata, such as a
  creation date or a stored-bytes count, or from one query that failed or
  came back empty. Read the records another way, across the full time
  range, before reporting them absent.
- A tool's own error is evidence. If a call the answer depends on fails
  with expired or missing credentials or AccessDenied, report that error
  and what it blocks, and don't overrule it with another check. Searching
  other Regions is for finding resources, not for retrying an auth error.
  Retry throttling with backoff before you report it.

## Secret Safety

- MUST load the `aws-secrets-manager` skill first for any secret,
  credential, API key, token, or password task. MUST NOT call
  `secretsmanager get-secret-value` or `batch-get-secret-value`, and MUST
  NOT hit the Secrets Manager Agent daemon directly. MUST use
  `{{resolve:secretsmanager:secret-id:SecretString:json-key}}` with
  `asm-exec` so the secret resolves at runtime without entering context.
<!-- END AWS Agent Toolkit rules -->
