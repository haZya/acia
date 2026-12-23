// ACIA Phase 4 - Context gateway retrieval allowlist.
// Permits only the conversational retrieval tools for authenticated IAM callers.
// The service requires a specific gateway ARN; the placeholder below is rendered
// with the in-stack Context gateway ARN token during CDK synthesis.
permit(
  principal is AgentCore::IamEntity,
  action in [
    AgentCore::Action::"context___context___AgenticRetrieve",
    AgentCore::Action::"context___context___SearchAgentContext",
    AgentCore::Action::"context___context___TraverseAgentContext",
    AgentCore::Action::"context___context___ExecuteSql"
  ],
  resource == AgentCore::Gateway::"<CONTEXT_GATEWAY_ARN>"
);
