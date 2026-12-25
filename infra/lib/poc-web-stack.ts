import { CfnOutput, Duration, RemovalPolicy, Stack, StackProps, Tags } from 'aws-cdk-lib';
import * as cloudfront from 'aws-cdk-lib/aws-cloudfront';
import * as origins from 'aws-cdk-lib/aws-cloudfront-origins';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as s3 from 'aws-cdk-lib/aws-s3';
import { Construct } from 'constructs';

/**
 * Optional Phase 5 hosted React UI stack (`ENABLE_HOSTED_UI=false` by default).
 *
 * - Private S3 bucket with CloudFront Origin Access Control (block public access).
 * - The same React SPA build served at `/` (uploaded by scripts/deploy_web.py).
 * - A small Python Lambda API behind a private AWS_IAM Function URL, also
 *   fronted by CloudFront OAC at `/api/*` (same-origin, no browser credentials).
 * - Public-corpus demo-only mode: no restricted documents and no per-user ACL
 *   claim. The Lambda role can only invoke the three deployed harnesses.
 *
 * The synthetic runtime values (bundle dir, harness ARNs) are injected by
 * scripts/deploy_web.py at deploy time and stay untracked; the stack is only
 * synthesized when ENABLE_HOSTED_UI=true.
 */
export class PocWebStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps = {}) {
    super(scope, id, props);

    const project = 'corp-intel-poc';
    const phase = process.env.ACIA_PHASE ?? '5';
    Tags.of(this).add('project', project);
    Tags.of(this).add('env', 'poc');
    Tags.of(this).add('phase', phase);

    const account = this.account;
    const region = this.region;

    const apiDir = process.env.ACIA_WEB_API_DIR;
    if (!apiDir) {
      throw new Error(
        'ACIA_WEB_API_DIR must point to the bundled Lambda API directory; use scripts/deploy_web.py (or make web-deploy) to prepare it.',
      );
    }
    let harnessArns: Record<string, string> = {};
    try {
      harnessArns = JSON.parse(process.env.ACIA_HARNESS_ARNS_JSON ?? '{}');
    } catch {
      throw new Error('ACIA_HARNESS_ARNS_JSON must be valid JSON mapping arm keys to harness ARNs.');
    }
    const armArns = Object.values(harnessArns).filter(
      (value): value is string => typeof value === 'string' && value.startsWith('arn:aws:bedrock-agentcore:'),
    );
    if (armArns.length === 0) {
      throw new Error('ACIA_HARNESS_ARNS_JSON must contain at least one deployed harness ARN.');
    }

    const webBucket = new s3.Bucket(this, 'WebBucket', {
      bucketName: `${project}-web-${account}-${region}`,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      removalPolicy: RemovalPolicy.DESTROY,
      autoDeleteObjects: false,
    });

    const apiFunction = new lambda.Function(this, 'WebApiFunction', {
      functionName: `${project}-web-api`,
      description: 'ACIA optional hosted public-corpus demo API (Phase 5 PocWebStack)',
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.X86_64,
      handler: 'handler.lambda_handler',
      code: lambda.Code.fromAsset(apiDir),
      memorySize: 256,
      timeout: Duration.seconds(115),
      environment: {
        ACIA_HARNESS_ARNS_JSON: JSON.stringify(harnessArns),
        ACIA_REGION: region,
        ACIA_HOSTED_MODE: 'true',
      },
    });
    // InvokeHarness authorizes through bedrock-agentcore:InvokeAgentRuntime at runtime
    // (verified live in the Phase 5 hosted smoke); allow both for forward compatibility.
    apiFunction.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ['bedrock-agentcore:InvokeHarness', 'bedrock-agentcore:InvokeAgentRuntime'],
        resources: armArns,
      }),
    );

    const apiUrl = apiFunction.addFunctionUrl({ authType: lambda.FunctionUrlAuthType.AWS_IAM });
    const apiOrigin = origins.FunctionUrlOrigin.withOriginAccessControl(apiUrl, {
      readTimeout: Duration.seconds(120),
      keepaliveTimeout: Duration.seconds(60),
    });
    const spaOrigin = origins.S3BucketOrigin.withOriginAccessControl(webBucket);

    const distribution = new cloudfront.Distribution(this, 'WebDistribution', {
      comment: `${project}-web hosted public-corpus demo (optional; removed by make down)`,
      defaultRootObject: 'index.html',
      priceClass: cloudfront.PriceClass.PRICE_CLASS_100,
      defaultBehavior: {
        origin: spaOrigin,
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
        cachePolicy: cloudfront.CachePolicy.CACHING_OPTIMIZED,
        compress: true,
      },
      additionalBehaviors: {
        // No distribution-level custom error responses: /api/* errors must stay
        // HTTP errors for the SPA instead of being rewritten to index.html.
        '/api/*': {
          origin: apiOrigin,
          viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
          allowedMethods: cloudfront.AllowedMethods.ALLOW_ALL,
          cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
          originRequestPolicy: cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
        },
      },
    });

    new CfnOutput(this, 'WebBucketName', { value: webBucket.bucketName });
    new CfnOutput(this, 'DistributionId', { value: distribution.distributionId });
    new CfnOutput(this, 'DistributionDomainName', { value: distribution.distributionDomainName });
    new CfnOutput(this, 'WebUrl', { value: `https://${distribution.distributionDomainName}` });
    new CfnOutput(this, 'ApiFunctionName', { value: apiFunction.functionName });
    new CfnOutput(this, 'ApiFunctionUrl', { value: apiUrl.url });
  }
}
