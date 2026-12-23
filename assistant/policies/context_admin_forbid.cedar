// ACIA Phase 4 - explicit deny for Context curation/admin and non-retrieval tools
// exposed through the Context gateway target. The policy engine is default-deny and
// forbid-wins, so this also documents intent and blocks these actions even if a
// broader permit is added later. The placeholder is rendered at CDK synthesis time.
forbid(
  principal is AgentCore::IamEntity,
  action in [
    AgentCore::Action::"context___context___AcceptCurationProposal",
    AgentCore::Action::"context___context___CreateChangeSet",
    AgentCore::Action::"context___context___GetAgentContext",
    AgentCore::Action::"context___context___GetChangeSet",
    AgentCore::Action::"context___context___GetCurationProposal",
    AgentCore::Action::"context___context___ListAgentContexts",
    AgentCore::Action::"context___context___ListChangeSetOperations",
    AgentCore::Action::"context___context___ListChangeSets",
    AgentCore::Action::"context___context___ListCurationProposals",
    AgentCore::Action::"context___context___PutTrace",
    AgentCore::Action::"context___context___RejectCurationProposal",
    AgentCore::Action::"context___context___RetrieveKnowledgeBase",
    AgentCore::Action::"context___context___UpdateChangeSet"
  ],
  resource == AgentCore::Gateway::"<CONTEXT_GATEWAY_ARN>"
);
