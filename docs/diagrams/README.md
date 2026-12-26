# ACIA architecture diagrams

| # | Diagram | What it shows |
|---|---|---|
| 1 | [`01-end-to-end-architecture.drawio`](01-end-to-end-architecture.drawio) | End-to-end system: public sources → data foundation → AWS Context semantic layer → AgentCore gateways and Cedar policy → three harness arms → consumers, plus evaluation and optional or deferred components. |
| 2 | [`02-aws-context-semantic-layer.drawio`](02-aws-context-semantic-layer.drawio) | AWS Context deep dive: S3 Tables, DynamoDB and Managed KB sources; Glue connections, ontologies and mappings; Agent Context graph, grounding, curation and customization; MCP/Gateway interfaces and identity-scoped access. |
| 3 | [`03-harness-arms-evaluation-identity.drawio`](03-harness-arms-evaluation-identity.drawio) | Agent request path for the three harness arms, shared Amazon Ergo model, gateways and Cedar policy, backend retrieval, evaluation pipeline (full frozen), and the Phase 4 direct identity-enhanced ACL path. |
| 4 | [`04-data-pipeline-and-publication.drawio`](04-data-pipeline-and-publication.drawio) | Reproducible snapshot pipeline: local fetch/build/validate, publish to S3 raw, S3 KB, S3 Tables and DynamoDB, Managed KB sync and identity settings, Context handoff, verification and teardown. |
| 5 | [`05-identity-acl-and-gateway-policy.drawio`](05-identity-acl-and-gateway-policy.drawio) | Two paths, one trust boundary: public-corpus AWS_IAM harness/gateway path guarded by `context_policy` (ENFORCE), and direct identity-enhanced sessions for per-user ACLs, plus the optional Lake Formation spike. |

Open any `.drawio` file in draw.io Desktop, the draw.io VS Code extension, or app.diagrams.net. The PNG previews use the same base names.
