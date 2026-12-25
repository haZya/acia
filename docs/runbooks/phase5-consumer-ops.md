# Phase 5 consumer and operations runbook

Run commands from `acia/`. Mutating/paid AWS actions require explicit approval for that
action (see `AGENTS.md`); scripts default to dry runs and require `--apply`. Local tests,
`cdk synth`, `make snapshot` and `make web-build` make no AWS calls.

## 1. CLI and local React UI

```sh
(cd apps/web && npm ci)            # once per clone/Node update
make web-build                     # tsc + vite build into apps/web/dist
make test                          # pytest + React UI tests, no live AWS calls

apps/cli/corp-intel status         # local artifacts only; no AWS calls
apps/cli/corp-intel ask "What were FY2025 consolidated net sales?" --arm context
apps/cli/corp-intel ask "..." --arm kb --model us.amazon.ergo-1.0 --json
apps/cli/corp-intel compare "..."  # side-by-side columns for all three arms
apps/cli/corp-intel ui             # FastAPI + built SPA at http://127.0.0.1:8000
make demo                          # same local UI with curated demo questions
```

- Windows: use `apps\cli\corp-intel.cmd`, or set `PYTHONPATH=apps/cli/src` and run
  `uv run python -m corp_intel ...`.
- `ask`/`compare` invoke deployed harnesses (paid; fresh session per attempt, default 2 attempts).
  Model override is passed to the harness; leave the default selected for `global.amazon.ergo-1.0`.
- `corp-intel ui` builds `apps/web/dist` (running `npm ci` when `node_modules` is absent) if
  missing, serves the SPA from FastAPI and proxies the same `/api/status`, `/api/ask`,
  `/api/compare` calls as the UI. Vite dev mode (`cd apps/web && npm run dev`) proxies `/api` to
  `127.0.0.1:8000`.
- The UI starts no AWS calls until you submit; Cancel aborts the browser request and stale
  responses are ignored. The managed harness/gateway path is public-corpus only: the banner
  states no investment advice, local single-user UI, and no per-user ACL enforcement.
- `corp-intel eval`/`snapshot` wrap the existing scripts (dry run by default for `eval run`;
  `--apply` requires interactive confirmation or `--yes`). `corp-intel status` reads untracked
  `artifacts/` and `artifacts/deployment-status.json`; it never calls AWS. After `make down` it
  reports not deployed. If state looks stale after a standalone deploy, run
  `make agentcore-refresh` (read-only).

## 2. Full rebuild and teardown (approval required)

```sh
uv run python scripts/up.py            # dry run
uv run python scripts/teardown.py      # dry run
make up                                # full rebuild: data stack + publish + KB sync + Context + AgentCore/policies
make down                              # full teardown incl. optional hosted UI; restores Glue discovery + tracing
ENABLE_HOSTED_UI=true make up          # optional hosted public-corpus demo UI included in rebuild
```

- `make up` is the reproducible rebuild path from local snapshot/config/scripts. A fresh rebuild
  takes roughly 30-40 minutes (two-phase CDK deploy, KB sync, Context extraction, AgentCore
  deploy + policy provisioning; hosted UI adds a few minutes). `scripts/up.py --skip-agentcore`
  stops after Context; `--skip-context` and `--skip-publish`/`--skip-sync` are available for
  targeted repairs.
- `make down` deletes optional `PocWebStack`, Phase 4 policies and the AgentCore stack,
  Context resources, empties versioned buckets, destroys `PocDataStack`, removes the PoC-created
  Glue federated catalog, restores Glue catalog discovery and Transaction Search pre-states, and
  verifies no PoC resources (including web Lambda/CloudFront/log groups) remain. Local snapshot,
  curated data, KB docs, reports and `artifacts/` stay untracked for the next rebuild.

## 3. Refresh and update commands

```sh
make snapshot                      # local/network: fetch + build + validate + golden-set draft
make publish                       # upload snapshot/S3 Tables/DynamoDB/KB bucket (approval)
make sync-kb                       # re-ingest both KB data sources + smoke retrieval (approval)
make context STAGE=all             # re-apply ontology/connections/Agent Context/grounding/customization/instructions
make context STAGE=agent-context   # mappings only; add --reload-ontology via script for a new TTL version
make identity                      # KB identity-enhanced mode + trusted identity source (approval)
make acl-matrix                    # direct identity-enhanced G1-G3 matrix (paid; approval)
make policy GATEWAY_MODE=ENFORCE   # re-provision/re-enable Gateway policy (approval)
uv run python scripts/run_eval.py --dry-run --arms all --cqs core   # plan an eval
make eval ARMS=all CQS=core RUN_ID=<id>   # paid; requires approval/confirmation; Phase 3 full eval is frozen
make score RUN_ID=<id> && make report RUN_ID=<id>
```

Snapshot/KB/docs inputs: `config/sources.yaml`, `config/concepts.yaml`, `ontology/`,
`context/`, `assistant/prompts/`, `assistant/policies/`. See the Phase 2/3/4 runbooks for
stage details and approval gates. Do not rerun full/pilot evaluations or AgentCore batch judges
after Phase 3 without separate approval and an upfront cost estimate.

## 4. Optional hosted UI (`ENABLE_HOSTED_UI=false` by default)

```sh
uv run python scripts/deploy_web.py          # dry run
make web-deploy                              # build + bundle Lambda + cdk deploy PocWebStack + upload SPA + invalidate CloudFront
make down                                    # removes PocWebStack, its bucket, Lambda log groups and CloudFront distribution
```

- `PocWebStack` = private S3 bucket + CloudFront OAC (HTTP->HTTPS) + tiny Python Lambda API
  behind a private AWS_IAM Function URL, also fronted by CloudFront OAC at `/api/*`.
  The browser uses same-origin relative URLs and holds no AWS credentials.
- Mode is clearly labelled **public-corpus demo only**: no restricted docs, no per-user ACL
  claim, IAM role limited to invoking the three harnesses (`bedrock-agentcore:InvokeHarness` plus
  `InvokeAgentRuntime`, which is the action the service checks at runtime), `agentcore` invoke
  counts are paid. The Lambda/CloudFront path has a ~2 minute origin timeout (Lambda timeout
  115 s, read timeout 105 s); prefer the faster demo questions and use localhost for long
  investigations.
- OAC gotcha: CloudFront OAC to a private Lambda Function URL only forwards GET/HEAD unless the
  viewer sends the SHA-256 of the JSON body in `x-amz-content-sha256` for POST/PUT. The built SPA
  computes this hash with Web Crypto; any custom API client for the hosted URL must do the same.
  Do not add distribution-level 403/404 -> `/index.html` rewrites; they mask API HTTP errors.
- Outputs/URLs are written to untracked `artifacts/web-outputs.json` and
  `artifacts/phase5/web-deploy-report.json`; to update only SPA files against a live stack, rerun
  `scripts/deploy_web.py --apply --skip-deploy`. Hosted auth is intentionally deferred; localhost
  remains the full-featured UI and identity/ACL demo path.

## 5. Troubleshooting

| Symptom | Likely cause / check | Fix |
|---|---|---|
| `AccessDenied` / `AssumeRole` in publish/context/AgentCore | Wrong profile/role trust, expired SSO session, stale stack outputs | Re-auth local profile; check `artifacts/stack-outputs.json`; verify CDK role trust; never widen IAM manually - fix CDK/script and redeploy with approval |
| Context graph missing tables | Glue Data Catalog discovery not `OPTED_IN`, S3 Tables not ingested yet, missing `glue:SendMetadata` | Check `artifacts/phase2/glue-discovery-pre-state.json` and runbook prerequisite; wait several minutes; rerun `make context STAGE=agent-context` then grounding |
| Restricted docs visible to wrong role or nobody | `global-acl.json` stale, KB not re-synced, KB mode not strict | Rebuild ACL with `build_kb_docs.py` + `make publish`; `make sync-kb`; `make identity`; rerun `make acl-matrix`; remember managed harness path is public-only |
| Harness tool name mismatch / no tool calls | Gateway target tool names changed or allowlist stale | `make agentcore-discover`; align `config/arms.yaml` + `assistant/app/*/harness.yaml` `allowedTools`; redeploy; check Cedar policy allowlist |
| Harness timeout / max iterations / empty answer | Model loop, limit reached, throttling | Inspect stop reason/`corp-intel ask` output; retry single question (max 4 attempts); check CloudWatch logs with tracing on; adjust prompt/config only with reason |
| Budget alarm / spend concern | Billing lag hides recent spend | Read Budgets + Cost Explorer; stop paid calls; `make down`; no full eval or batch judge without upfront estimate |
| `corp-intel status` says not deployed or stale | Local marker false after teardown, or state file not refreshed | Run `make up` (approval) or `make agentcore-refresh` (read-only) after deploy; status never calls AWS itself |
| UI blank / build or port error | `apps/web/node_modules` or `dist` missing, port in use | `(cd apps/web && npm ci && npm run build)`; rerun `corp-intel ui --port <port>`; check backend error in terminal |
| Hosted UI 403/502/timeout | OAC/IAM mismatch, Lambda log group error, >2 min answer | Check `/aws/lambda/corp-intel-poc-web-api` logs and `scripts/deploy_web.py` report; use localhost UI for long questions; `make down` removes the stack |
| Transaction Search left on | PoC enabled it during tracing | `make tracing-status`; `make tracing-off` restores recorded pre-state and only cleans PoC-owned policy/log groups |

## 6. Public-repo hygiene

```sh
make test                          # Python + React tests, no live AWS
make hygiene                       # scan tracked files for IDs, emails, secrets, forbidden paths
git ls-files | Select-String -Pattern 'artifacts/|config/local/|data/kb/'   # PowerShell spot check
```

Never commit `artifacts/`, `config/local/`, generated ACL/KB docs, raw snapshot data, `.env*`,
`cdk.out/`, `node_modules/`, real account IDs/profile names/ARNs/emails/SSO URLs. Tracked
examples use placeholders (`<ACCOUNT_ID>`, `<LOCAL_PROFILE>`, `example.com`,
`111122223333`). If a real secret is ever committed, stop and notify the requester rather than
rewriting history silently.
