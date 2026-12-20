import { Stack, StackProps, Tags } from 'aws-cdk-lib';
import { Construct } from 'constructs';

export class PocDataStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps = {}) {
    super(scope, id, props);

    Tags.of(this).add('project', 'corp-intel-poc');
    Tags.of(this).add('env', 'poc');
    Tags.of(this).add('phase', process.env.ACIA_PHASE ?? '0');
  }
}
