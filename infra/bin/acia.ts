#!/usr/bin/env node
import { App } from 'aws-cdk-lib';
import { PocDataStack } from '../lib/poc-data-stack';

const app = new App();

const region = process.env.CDK_DEFAULT_REGION ?? app.node.tryGetContext('region') ?? 'us-east-1';
const account = process.env.CDK_DEFAULT_ACCOUNT;
const env = account ? { account, region } : undefined;

const tags: Record<string, string> = {
  project: 'corp-intel-poc',
  env: 'poc',
  phase: process.env.ACIA_PHASE ?? '0',
};

new PocDataStack(app, 'PocDataStack', {
  env,
  stackName: 'corp-intel-poc-data',
  description:
    'Amazon Corporate Intelligence Assistant PoC - data foundation.',
  tags,
});

app.synth();
