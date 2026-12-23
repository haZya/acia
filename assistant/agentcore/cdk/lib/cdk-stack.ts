import {
  AgentCoreApplication,
  type AgentCoreApplicationProps,
} from '@aws/agentcore-cdk';
import { Stack, type StackProps, aws_bedrockagentcore as bedrockagentcore, aws_iam as iam } from 'aws-cdk-lib';
import { Construct } from 'constructs';

export interface AciaRuntimeConfig {
  readonly agentContextId: string;
  readonly agentContextArn: string;
  readonly kbId: string;
  readonly snapshotId: string;
  readonly asOfDate: string;
}

export interface AgentCoreStackProps extends StackProps {
  /** Props for the AgentCore application, produced by transformAgentCoreJson from agentcore/agentcore.json. */
  application: AgentCoreApplicationProps;
  /** Local runtime values resolved from untracked artifacts/config (never committed). */
  acia: AciaRuntimeConfig;
}

/**
 * The stack the AgentCore CLI deploys. Everything declared in agentcore/agentcore.json is
 * created by the AgentCoreApplication construct. ACIA-specific wiring that needs local,
 * untracked runtime values (Agent Context ARN, harness prompts, gateway ARNs) is added here.
 */
export class AgentCoreStack extends Stack {
  public readonly application: AgentCoreApplication;

  constructor(scope: Construct, id: string, props: AgentCoreStackProps) {
    super(scope, id, props);
    this.application = new AgentCoreApplication(this, 'Application', props.application);

    // The Context gateway signs Context MCP calls with its service role. Grant only the
    // retrieval actions on the current Agent Context ARN (created by context_provision.py).
    const contextGateway = this.application.gateway('corp-intel-context-gw');
    const contextArn = props.acia.agentContextArn
      ? props.acia.agentContextArn
      : `arn:${this.partition}:context:${this.region}:${this.account}:agent-context/*`;
    contextGateway.addToPolicy(
      new iam.PolicyStatement({
        sid: 'ContextRetrieval',
        actions: [
          'context:SearchAgentContext',
          'context:TraverseAgentContext',
          'context:AgenticRetrieve',
          'context:AgenticRetrieveStream',
          'context:ExecuteSql',
        ],
        resources: [contextArn],
      })
    );

    // The committed harness.yaml files carry example-account gateway ARNs (public-repo
    // hygiene). Replace them with the in-stack gateway tokens at synth time.
    this.wireGatewayTool('kb_only', 'kb', 'corp-intel-kb-gw');
    this.wireGatewayTool('context_on', 'context', 'corp-intel-context-gw');
  }

  private wireGatewayTool(harnessName: string, toolName: string, gatewayName: string): void {
    const harness = this.application.harness(harnessName);
    const gateway = this.application.gateway(gatewayName);
    const resource = harness.node.tryFindChild('Resource');
    if (!resource || !(resource instanceof bedrockagentcore.CfnHarness)) {
      throw new Error(`Could not find the CfnHarness resource for harness "${harnessName}"`);
    }
    resource.addPropertyOverride('Tools', [
      {
        Type: 'agentcore_gateway',
        Name: toolName,
        Config: {
          AgentCoreGateway: {
            GatewayArn: gateway.gatewayArn,
            OutboundAuth: { AwsIam: {} },
          },
        },
      },
    ]);
  }
}
