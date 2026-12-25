#!/usr/bin/env node
import { App } from 'aws-cdk-lib';
import { PocDataStack } from '../lib/poc-data-stack';
import { PocWebStack } from '../lib/poc-web-stack';

const app = new App();

const region = process.env.CDK_DEFAULT_REGION ?? app.node.tryGetContext('region') ?? 'us-east-1';
const account = process.env.CDK_DEFAULT_ACCOUNT;
const env = account ? { account, region } : undefined;

const tags: Record<string, string> = {
  project: 'corp-intel-poc',
  env: 'poc',
  phase: process.env.ACIA_PHASE ?? '1',
};

new PocDataStack(app, 'PocDataStack', {
  env,
  stackName: 'corp-intel-poc-data',
  description:
    'Amazon Corporate Intelligence Assistant PoC - data foundation.',
  tags,
});

// Optional Phase 5 hosted UI stack (flag off by default; deployed only via
// scripts/deploy_web.py / make web-deploy with explicit approval).
if (process.env.ENABLE_HOSTED_UI === 'true') {
  new PocWebStack(app, 'PocWebStack', {
    env,
    stackName: 'corp-intel-poc-web',
    description:
      'Amazon Corporate Intelligence Assistant PoC - optional hosted public-corpus demo UI (S3 + CloudFront OAC + Lambda API).',
    tags,
  });
}

app.synth();
