# AgentCore CDK app

CDK app used by the AgentCore CLI to deploy the project declared in
`assistant/agentcore/agentcore.json` through `@aws/agentcore-cdk`. In normal use
the CLI runs this app for you (`agentcore build`, `agentcore deploy`,
`agentcore status` from `assistant/agentcore/`), or you can use
`make agentcore-deploy` from the repository root.

- `bin/cdk.ts` — entry point. Reads `agentcore.json`, resolves local runtime values
  from untracked `artifacts/` or env vars (`ACIA_KB_ID`, `ACIA_AGENT_CONTEXT_ID`,
  `ACIA_AGENT_CONTEXT_ARN`, `ACIA_POLICY_MODE`, snapshot/as-of from
  `config/sources.yaml`), substitutes the `ACIAKBID00` placeholder, injects the
  prompts from `assistant/prompts/`, and passes the values to the stack.
- `lib/cdk-stack.ts` — creates the `AgentCoreApplication`. Adds the Context gateway
  role policy (retrieval actions on the current Agent Context ARN) and rewrites the
  harness gateway tool ARNs to the in-stack gateways at synth time.

Committed config uses example ARNs and placeholder IDs; real values are resolved
locally at synth time and never committed. Harness settings live in
`assistant/app/<harness>/harness.yaml`, prompts in `assistant/prompts/`, and Gateway
policy files in `assistant/policies/`.

```sh
cd assistant/agentcore/cdk && npm ci && npm run build   # compile
npx cdk synth                                           # synthesize locally (needs artifacts or ACIA_* env)
```

`npm run build` compiles the app; `make agentcore-deploy` also writes the local
`assistant/agentcore/aws-targets.json` and provisions the Gateway policies after
deploy.
