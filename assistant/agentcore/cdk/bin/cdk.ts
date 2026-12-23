#!/usr/bin/env node
import { App, DefaultStackSynthesizer } from 'aws-cdk-lib';
import {
  readAgentCoreProject,
  resolveTargetStacks,
  transformAgentCoreJson,
  type HarnessDeploymentConfig,
} from '@aws/agentcore-cdk';
import { AgentCoreStack, type AciaRuntimeConfig } from '../lib/cdk-stack';
import * as fs from 'fs';
import * as path from 'path';

// Placeholder values in committed config. Resolved from local, untracked artifacts
// (artifacts/stack-outputs.json, artifacts/context-state.json) or env vars at synth time.
const KB_ID_PLACEHOLDER = 'ACIAKBID00';
const PROMPT_FILES: Record<string, string> = {
  model_only: 'prompts/base.md',
  kb_only: 'prompts/kb.md',
  context_on: 'prompts/context.md',
};

function readJsonFile(filePath: string): Record<string, unknown> | undefined {
  try {
    return JSON.parse(fs.readFileSync(filePath, 'utf-8')) as Record<string, unknown>;
  } catch {
    return undefined;
  }
}

function readYamlScalar(filePath: string, key: string): string | undefined {
  try {
    const text = fs.readFileSync(filePath, 'utf-8');
    const match = new RegExp(`^${key}:\\s*"?([^"#\\n]+)"?\\s*$`, 'm').exec(text);
    return match ? match[1].trim() : undefined;
  } catch {
    return undefined;
  }
}

function resolvePolicyMode(agentCoreJson: unknown): Record<string, unknown> {
  if (typeof agentCoreJson !== 'object' || agentCoreJson === null) {
    return {};
  }
  const spec = agentCoreJson as Record<string, unknown>;
  const mode = process.env.ACIA_POLICY_MODE;
  if (!mode) {
    return spec;
  }
  if (mode !== 'LOG_ONLY' && mode !== 'ENFORCE') {
    throw new Error('ACIA_POLICY_MODE must be LOG_ONLY or ENFORCE');
  }
  const gateways = Array.isArray(spec.agentCoreGateways)
    ? (spec.agentCoreGateways as Record<string, unknown>[])
    : [];
  return {
    ...spec,
    agentCoreGateways: gateways.map(gateway => {
      const config = gateway.policyEngineConfiguration as Record<string, unknown> | undefined;
      return config ? { ...gateway, policyEngineConfiguration: { ...config, mode } } : gateway;
    }),
  };
}

function resolveAciaRuntimeConfig(projectRoot: string): AciaRuntimeConfig {
  // projectRoot is acia/assistant; acia root is its parent.
  const aciaRoot = path.resolve(projectRoot, '..');
  const stackOutputs = readJsonFile(path.join(aciaRoot, 'artifacts', 'stack-outputs.json'));
  const outputs = (stackOutputs?.outputs ?? {}) as Record<string, unknown>;
  const contextState = readJsonFile(path.join(aciaRoot, 'artifacts', 'context-state.json'));
  const agentContext = (contextState?.agent_context ?? {}) as Record<string, unknown>;
  const sourcesYaml = path.join(aciaRoot, 'config', 'sources.yaml');

  const kbId = process.env.ACIA_KB_ID || (typeof outputs.KnowledgeBaseId === 'string' ? outputs.KnowledgeBaseId : '');
  const agentContextId =
    process.env.ACIA_AGENT_CONTEXT_ID || (typeof agentContext.id === 'string' ? agentContext.id : '');
  const agentContextArn =
    process.env.ACIA_AGENT_CONTEXT_ARN || (typeof agentContext.arn === 'string' ? agentContext.arn : '');
  const snapshotId = process.env.ACIA_SNAPSHOT_ID || readYamlScalar(sourcesYaml, 'snapshot_id') || '2026-12-19';
  const asOfDate = process.env.ACIA_AS_OF_DATE || readYamlScalar(sourcesYaml, 'as_of_date') || snapshotId;

  if (!kbId) {
    throw new Error(
      'ACIA KB ID is not available. Deploy the data stack first (make up) so artifacts/stack-outputs.json exists, ' +
        'or set ACIA_KB_ID.'
    );
  }
  if (!agentContextId) {
    throw new Error(
      'Agent Context ID is not available. Provision Context first (make context) so artifacts/context-state.json exists, ' +
        'or set ACIA_AGENT_CONTEXT_ID.'
    );
  }
  return { kbId, agentContextId, agentContextArn, snapshotId, asOfDate };
}

function substituteKbId(value: unknown, kbId: string): unknown {
  if (typeof value === 'string') {
    return value === KB_ID_PLACEHOLDER ? kbId : value;
  }
  if (Array.isArray(value)) {
    return value.map(item => substituteKbId(item, kbId));
  }
  if (value !== null && typeof value === 'object') {
    return Object.fromEntries(Object.entries(value as Record<string, unknown>).map(([k, v]) => [k, substituteKbId(v, kbId)]));
  }
  return value;
}

function renderPrompt(assistantRoot: string, relativePath: string, acia: AciaRuntimeConfig): string {
  const template = fs.readFileSync(path.join(assistantRoot, relativePath), 'utf-8');
  return (
    template
      .replaceAll('<AGENT_CONTEXT_ID>', acia.agentContextId)
      .replaceAll('<SNAPSHOT_ID>', acia.snapshotId)
      .replaceAll('<AS_OF_DATE>', acia.asOfDate)
      .trimEnd() + '\n'
  );
}

function injectPrompts(
  harnesses: HarnessDeploymentConfig[] | undefined,
  assistantRoot: string,
  acia: AciaRuntimeConfig
): HarnessDeploymentConfig[] | undefined {
  if (!harnesses?.length) {
    return harnesses;
  }
  return harnesses.map(harness => {
    const promptFile = PROMPT_FILES[harness.name];
    if (!promptFile || !harness.spec) {
      return harness;
    }
    return {
      ...harness,
      spec: {
        ...harness.spec,
        systemPrompt: renderPrompt(assistantRoot, promptFile, acia),
      },
    };
  });
}

try {
  // The AgentCore CLI runs this app from agentcore/cdk/; readAgentCoreProject walks up to agentcore/.
  const project = readAgentCoreProject();
  const assistantRoot = project.projectRoot;
  const acia = resolveAciaRuntimeConfig(project.projectRoot);
  const app = new App();
  // Box: every file asset of the stack (the agent code, the container build source, and the template)
  // goes under strands-box/, so the code location of each runtime in a Box project shows that it
  // belongs to the Box project. It is per stack, so it also covers a runtime with no `box`.
  const boxProject = isBoxProject(project.agentCoreJson);
  for (const stack of resolveTargetStacks({
    projectName: project.projectName,
    targets: project.targets,
    deployedState: project.deployedState,
  })) {
    const application = transformAgentCoreJson(resolvePolicyMode(substituteKbId(project.agentCoreJson, acia.kbId)), {
      projectRoot: project.projectRoot,
      credentials: stack.credentials,
      target: stack.target,
    });
    application.harnesses = injectPrompts(application.harnesses, assistantRoot, acia);
    new AgentCoreStack(app, stack.stackName, {
      env: stack.env,
      tags: stack.tags,
      description: stack.description,
      synthesizer: boxProject ? new DefaultStackSynthesizer({ bucketPrefix: 'strands-box/' }) : undefined,
      application,
      acia,
    });
  }
  app.synth();
} catch (error) {
  console.error('AgentCore CDK synthesis failed:', error instanceof Error ? error.message : error);
  process.exit(1);
}

/** Whether agentcore.json has `"projectType": "box"`. readAgentCoreProject returns it as `unknown`. */
function isBoxProject(agentCoreJson: unknown): boolean {
  return (
    typeof agentCoreJson === 'object' &&
    agentCoreJson !== null &&
    'projectType' in agentCoreJson &&
    (agentCoreJson as { projectType?: unknown }).projectType === 'box'
  );
}
