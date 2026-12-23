import {
  CfnOutput,
  Duration,
  Fn,
  RemovalPolicy,
  Stack,
  StackProps,
  Tags,
} from 'aws-cdk-lib';
import * as bedrock from 'aws-cdk-lib/aws-bedrock';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as glue from 'aws-cdk-lib/aws-glue';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as s3tables from 'aws-cdk-lib/aws-s3tables';
import { Construct } from 'constructs';

/**
 * Phase 1 data foundation stack for the Amazon Corporate Intelligence Assistant PoC.
 *
 * Resources: raw + KB S3 buckets, S3 Tables table bucket + corp_intel namespace,
 * DynamoDB corporate_events table, Glue database + unified DYNAMODB connection,
 * Bedrock Managed Knowledge Base + two S3 data sources (public-docs, restricted-demo),
 * and the KB/Context IAM roles used in Phase 2.
 *
 * Physical resource names keep the corp-intel-poc- prefix so the read-only MCP
 * policy (scoped to corp-intel-poc-* resources) matches them.
 *
 * AWS Context docs referenced by this stack:
 * - AWS-native structured sources: https://docs.aws.amazon.com/context/latest/userguide/aws-native-structured-sources.html
 * - Glue Data Catalog source: https://docs.aws.amazon.com/context/latest/userguide/glue-data-catalog-source.html
 * - Aurora, Redshift and RDS sources: https://docs.aws.amazon.com/context/latest/userguide/aurora-redshift-rds-source.html
 */
export class PocDataStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps = {}) {
    super(scope, id, props);

    const project = 'corp-intel-poc';
    const phase = process.env.ACIA_PHASE ?? '1';
    Tags.of(this).add('project', project);
    Tags.of(this).add('env', 'poc');
    Tags.of(this).add('phase', phase);

    const account = this.account;
    const region = this.region;
    // Two-phase fresh deploy: the restricted data source validates that the global ACL
    // file already exists in S3 at creation time. scripts/up.py first deploys with
    // ACIA_SKIP_KB_DATA_SOURCES=true, uploads restricted/global-acl.json, then deploys
    // again without the flag to create both data sources. cdk synth defaults to full.
    const skipKbDataSources = process.env.ACIA_SKIP_KB_DATA_SOURCES === 'true';

    // ------------------------------------------------------------------
    // S3: raw snapshot bucket (versioned) and KB input bucket
    // autoDeleteObjects is intentionally false: scripts/teardown.py explicitly empties
    // both buckets (all versions/delete markers) before `cdk destroy`, avoiding an extra
    // custom-resource Lambda/IAM role. Direct `cdk destroy` on a non-empty bucket fails.
    // ------------------------------------------------------------------
    const rawBucket = new s3.Bucket(this, 'RawSnapshotBucket', {
      bucketName: `${project}-raw-${account}-${region}`,
      versioned: true,
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      removalPolicy: RemovalPolicy.DESTROY,
      autoDeleteObjects: false,
      lifecycleRules: [
        {
          id: 'expire-poc-raw-objects',
          expiration: Duration.days(180),
          noncurrentVersionExpiration: Duration.days(30),
        },
      ],
    });

    const kbBucket = new s3.Bucket(this, 'KbDocsBucket', {
      bucketName: `${project}-kb-${account}-${region}`,
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      removalPolicy: RemovalPolicy.DESTROY,
      autoDeleteObjects: false,
    });

    // ------------------------------------------------------------------
    // S3 Tables: table bucket + namespace corp_intel
    // ------------------------------------------------------------------
    const tableBucketName = `${project}-tables-${account}-${region}`;
    const tableBucket = new s3tables.CfnTableBucket(this, 'TableBucket', {
      tableBucketName,
      tags: [
        { key: 'project', value: project },
        { key: 'env', value: 'poc' },
        { key: 'phase', value: phase },
      ],
    });

    const namespace = new s3tables.CfnNamespace(this, 'CorpIntelNamespace', {
      namespace: 'corp_intel',
      tableBucketArn: tableBucket.attrTableBucketArn,
    });

    const glueCatalogArn = `arn:aws:glue:${region}:${account}:catalog`;
    const s3TablesCatalogArn = Fn.join('', [
      'arn:aws:glue:',
      region,
      ':',
      account,
      ':catalog/s3tablescatalog/',
      tableBucketName,
    ]);

    // ------------------------------------------------------------------
    // DynamoDB: corporate_events (PK event_category, SK event_sk), TableV2 L2
    // ------------------------------------------------------------------
    const eventsTable = new dynamodb.TableV2(this, 'CorporateEventsTable', {
      tableName: `${project}-corporate-events`,
      partitionKey: { name: 'event_category', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'event_sk', type: dynamodb.AttributeType.STRING },
      billing: dynamodb.Billing.onDemand(),
      deletionProtection: false,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: false },
      removalPolicy: RemovalPolicy.DESTROY,
    });

    // ------------------------------------------------------------------
    // Glue: database + unified DYNAMODB connection
    // ------------------------------------------------------------------
    const glueDatabase = new glue.CfnDatabase(this, 'GlueDatabase', {
      catalogId: account,
      databaseInput: {
        name: 'corp_intel',
        description: 'ACIA PoC Glue database (DynamoDB connection metadata)',
      },
    });

    const glueConnectionName = `${project}-dynamodb`;
    const glueConnection = new glue.CfnConnection(this, 'DynamoDbConnection', {
      catalogId: account,
      connectionInput: {
        name: glueConnectionName,
        description: 'Unified Glue DYNAMODB connection for ACIA corporate_events table',
        connectionType: 'DYNAMODB',
        connectionProperties: {},
        authenticationConfiguration: { authenticationType: 'IAM' },
      },
    });
    const glueConnectionArn = Fn.join('', [
      'arn:aws:glue:',
      region,
      ':',
      account,
      ':connection/',
      glueConnectionName,
    ]);

    // ------------------------------------------------------------------
    // IAM: KB service role
    // ------------------------------------------------------------------
    const kbRole = new iam.Role(this, 'KbServiceRole', {
      roleName: `${project}-kb-role`,
      description: 'ACIA Managed Knowledge Base service role (reads only the KB docs bucket)',
      assumedBy: new iam.ServicePrincipal('bedrock.amazonaws.com', {
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          ArnLike: { 'aws:SourceArn': `arn:aws:bedrock:${region}:${account}:knowledge-base/*` },
        },
      }),
    });
    kbRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'S3ListKbBucket',
        actions: ['s3:ListBucket'],
        resources: [kbBucket.bucketArn],
        conditions: { StringEquals: { 'aws:ResourceAccount': account } },
      }),
    );
    kbRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'S3GetKbObjects',
        actions: ['s3:GetObject'],
        resources: [kbBucket.arnForObjects('*')],
        conditions: { StringEquals: { 'aws:ResourceAccount': account } },
      }),
    );
    kbRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'BedrockListModels',
        actions: ['bedrock:ListFoundationModels', 'bedrock:ListCustomModels'],
        resources: ['*'],
      }),
    );

    // ------------------------------------------------------------------
    // Bedrock Managed Knowledge Base + two S3 data sources
    // ------------------------------------------------------------------
    const kb = new bedrock.CfnKnowledgeBase(this, 'ManagedKnowledgeBase', {
      name: `${project}-kb`,
      description: 'ACIA PoC Bedrock Managed Knowledge Base (service-managed vector store)',
      roleArn: kbRole.roleArn,
      knowledgeBaseConfiguration: {
        type: 'MANAGED',
        managedKnowledgeBaseConfiguration: {
          embeddingModelType: 'MANAGED',
        },
      },
      tags: { project, env: 'poc', phase },
    });

    let publicDataSource: bedrock.CfnDataSource | undefined;
    let restrictedDataSource: bedrock.CfnDataSource | undefined;
    if (!skipKbDataSources) {
      publicDataSource = new bedrock.CfnDataSource(this, 'PublicDocsDataSource', {
        knowledgeBaseId: kb.attrKnowledgeBaseId,
        name: `${project}-public-docs`,
        description: 'Public corpus: SEC filings, earnings releases, proxy, press releases and About Amazon News posts',
        dataDeletionPolicy: 'DELETE',
        dataSourceConfiguration: {
          type: 'MANAGED_KNOWLEDGE_BASE_CONNECTOR',
          managedKnowledgeBaseConnectorConfiguration: {
            connectorParameters: {
              type: 'S3',
              version: '1',
              connectionConfiguration: {
                bucketName: kbBucket.bucketName,
                bucketOwnerAccountId: account,
              },
              // Phase 0 verified prefix-only filtering works; inclusionPatterns with a prefix scanned 0 docs.
              filterConfiguration: { inclusionPrefixes: ['public/'] },
              aclEnabled: false,
            },
          },
        },
      });

      restrictedDataSource = new bedrock.CfnDataSource(this, 'RestrictedDemoDataSource', {
        knowledgeBaseId: kb.attrKnowledgeBaseId,
        name: `${project}-restricted-demo`,
        description: 'ACL-enabled data source containing only clearly labelled synthetic restricted notes',
        dataDeletionPolicy: 'DELETE',
        dataSourceConfiguration: {
          type: 'MANAGED_KNOWLEDGE_BASE_CONNECTOR',
          managedKnowledgeBaseConnectorConfiguration: {
            connectorParameters: {
              type: 'S3',
              version: '1',
              connectionConfiguration: {
                bucketName: kbBucket.bucketName,
                bucketOwnerAccountId: account,
              },
              filterConfiguration: { inclusionPrefixes: ['restricted/'] },
              aclEnabled: true,
              aclConfiguration: {
                globalAccessControlListS3Uri: Fn.join('', [
                  's3://',
                  kbBucket.bucketName,
                  '/restricted/global-acl.json',
                ]),
              },
            },
          },
        },
      });
    }

    // ------------------------------------------------------------------
    // IAM: Context KB ingestion role (trusted by bedrock.amazonaws.com, scoped to KB ARN)
    // ------------------------------------------------------------------
    const contextKbIngestRole = new iam.Role(this, 'ContextKbIngestRole', {
      roleName: `${project}-context-kb-ingest-role`,
      description: 'ACIA Context ingestion role for the Managed KB connection',
      assumedBy: new iam.ServicePrincipal('bedrock.amazonaws.com', {
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          ArnLike: { 'aws:SourceArn': kb.attrKnowledgeBaseArn },
        },
      }),
    });
    contextKbIngestRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'IngestFromKnowledgeBase',
        actions: ['context:IngestAgentContext'],
        resources: ['*'],
        conditions: { ArnEquals: { 'context:SourceArn': kb.attrKnowledgeBaseArn } },
      }),
    );
    contextKbIngestRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'SendKnowledgeBaseEntities',
        actions: ['bedrock:SendKnowledgeBaseEntities'],
        resources: [kb.attrKnowledgeBaseArn],
      }),
    );

    // ------------------------------------------------------------------
    // IAM: Context Glue ingestion role (trusted by glue.amazonaws.com, scoped to account catalogs)
    // Policy shape verified from AWS Context docs (glue-data-catalog-source.html).
    // ------------------------------------------------------------------
    const contextGlueIngestRole = new iam.Role(this, 'ContextGlueIngestRole', {
      roleName: `${project}-context-glue-ingest-role`,
      description: 'ACIA Context ingestion role for Glue/S3 Tables and DynamoDB metadata',
      assumedBy: new iam.ServicePrincipal('glue.amazonaws.com', {
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          ArnLike: {
            'aws:SourceArn': [
              glueCatalogArn,
              `${glueCatalogArn}/*`,
            ],
          },
        },
      }),
    });
    contextGlueIngestRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'IngestFromGlueDataCatalog',
        actions: ['context:IngestAgentContext'],
        resources: ['*'],
        conditions: {
          ArnLike: {
            'context:SourceArn': [
              glueCatalogArn,
              `${glueCatalogArn}/*`,
              `arn:aws:glue:${region}:${account}:connection/*`,
            ],
          },
          StringEquals: { 'aws:ResourceAccount': '${aws:PrincipalAccount}' },
        },
      }),
    );
    contextGlueIngestRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'SendGlueMetadata',
        actions: ['glue:SendMetadata'],
        resources: [
          glueCatalogArn,
          s3TablesCatalogArn,
          `arn:aws:glue:${region}:${account}:connection/*`,
        ],
      }),
    );

    // ------------------------------------------------------------------
    // IAM: Context data access role (trusted by context.amazonaws.com, read-only)
    // Policy shapes verified from AWS Context docs (glue-data-catalog-source.html,
    // aurora-redshift-rds-source.html) + Phase 0 KB data-access role.
    // ------------------------------------------------------------------
    const contextDataAccessRole = new iam.Role(this, 'ContextDataAccessRole', {
      roleName: `${project}-context-data-role`,
      description: 'ACIA Context read-only data access role for S3 Tables, DynamoDB and the Managed KB',
      assumedBy: new iam.ServicePrincipal('context.amazonaws.com', {
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          ArnLike: { 'aws:SourceArn': `arn:aws:context:${region}:${account}:*` },
        },
      }),
    });
    // Trust policy: allow sts:SetContext for identity propagation (Phase 4) in addition to AssumeRole.
    const cfnDataRole = contextDataAccessRole.node.defaultChild as iam.CfnRole;
    cfnDataRole.assumeRolePolicyDocument = {
      Version: '2012-10-17',
      Statement: [
        {
          Sid: 'AllowAWSContextToAssumeRole',
          Effect: 'Allow',
          Principal: { Service: 'context.amazonaws.com' },
          Action: ['sts:AssumeRole', 'sts:SetContext'],
          Condition: {
            StringEquals: { 'aws:SourceAccount': account },
            ArnLike: { 'aws:SourceArn': `arn:aws:context:${region}:${account}:*` },
          },
        },
      ],
    };

    contextDataAccessRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'ReadS3TablesCatalog',
        actions: ['glue:GetCatalog', 'glue:GetDatabase', 'glue:GetTables', 'glue:GetTable'],
        resources: [
          glueCatalogArn,
          `${glueCatalogArn}/s3tablescatalog`,
          `${glueCatalogArn}/s3tablescatalog/${tableBucketName}`,
          `arn:aws:glue:${region}:${account}:database/s3tablescatalog/${tableBucketName}/*`,
          `arn:aws:glue:${region}:${account}:table/s3tablescatalog/${tableBucketName}/*`,
        ],
      }),
    );
    contextDataAccessRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'ReadS3TableBucket',
        actions: [
          's3tables:GetTableBucket',
          's3tables:GetNamespace',
          's3tables:GetTable',
          's3tables:GetTableMetadataLocation',
          's3tables:GetTableData',
        ],
        resources: [
          `arn:aws:s3tables:${region}:${account}:bucket/${tableBucketName}`,
          `arn:aws:s3tables:${region}:${account}:bucket/${tableBucketName}/table/*`,
        ],
      }),
    );
    contextDataAccessRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'GetLakeFormationDataAccess',
        actions: ['lakeformation:GetDataAccess'],
        resources: ['*'],
      }),
    );
    contextDataAccessRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'UseGlueManagedConnector',
        actions: ['glue:ManagedConnector'],
        resources: ['*'],
      }),
    );
    contextDataAccessRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'ValidateGlueConnection',
        actions: ['glue:GetConnection'],
        resources: [glueCatalogArn, glueConnectionArn],
      }),
    );
    contextDataAccessRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'QueryDynamoDBTables',
        actions: [
          'dynamodb:DescribeTable',
          'dynamodb:GetItem',
          'dynamodb:BatchGetItem',
          'dynamodb:Query',
          'dynamodb:Scan',
          'dynamodb:PartiQLSelect',
        ],
        resources: [eventsTable.tableArn],
      }),
    );
    contextDataAccessRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'ListDynamoDBTables',
        actions: ['dynamodb:ListTables'],
        resources: ['*'],
      }),
    );
    contextDataAccessRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'RetrieveFromKnowledgeBase',
        actions: ['bedrock:Retrieve', 'bedrock:GetDocumentContent', 'bedrock:GetKnowledgeBase'],
        resources: [kb.attrKnowledgeBaseArn],
      }),
    );

    // ------------------------------------------------------------------
    // IAM: Lake Formation S3 Tables integration role (Phase 4 LF spike)
    // Lake Formation assumes this role to vend temporary credentials for data
    // in the S3 Tables bucket registered with it. Only scratch/idle stacks carry
    // this role; teardown deregisters the location before deleting the stack.
    // ------------------------------------------------------------------
    const lfS3TablesRole = new iam.Role(this, 'LakeFormationS3TablesRole', {
      roleName: `${project}-lf-s3tables-role`,
      description: 'ACIA Lake Formation role for S3 Tables credential vending (Phase 4 LF spike)',
      assumedBy: new iam.ServicePrincipal('lakeformation.amazonaws.com', {
        conditions: { StringEquals: { 'aws:SourceAccount': account } },
      }),
    });
    const cfnLfRole = lfS3TablesRole.node.defaultChild as iam.CfnRole;
    cfnLfRole.assumeRolePolicyDocument = {
      Version: '2012-10-17',
      Statement: [
        {
          Sid: 'AllowLakeFormationToAssumeRole',
          Effect: 'Allow',
          Principal: { Service: 'lakeformation.amazonaws.com' },
          Action: ['sts:AssumeRole', 'sts:SetSourceIdentity', 'sts:SetContext'],
          Condition: { StringEquals: { 'aws:SourceAccount': account } },
        },
      ],
    };
    lfS3TablesRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'LakeFormationListS3TableBuckets',
        actions: ['s3tables:ListTableBuckets'],
        resources: ['*'],
      }),
    );
    lfS3TablesRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'LakeFormationS3TableBucketAccess',
        actions: [
          's3tables:CreateTableBucket',
          's3tables:GetTableBucket',
          's3tables:CreateNamespace',
          's3tables:GetNamespace',
          's3tables:ListNamespaces',
          's3tables:DeleteNamespace',
          's3tables:DeleteTableBucket',
          's3tables:CreateTable',
          's3tables:DeleteTable',
          's3tables:GetTable',
          's3tables:ListTables',
          's3tables:RenameTable',
          's3tables:UpdateTableMetadataLocation',
          's3tables:GetTableMetadataLocation',
          's3tables:GetTableData',
          's3tables:PutTableData',
        ],
        resources: [`arn:aws:s3tables:${region}:${account}:bucket/*`],
      }),
    );

    // ------------------------------------------------------------------
    // Outputs (consumed by scripts into untracked artifacts/stack-outputs.json)
    // ------------------------------------------------------------------
    new CfnOutput(this, 'RawBucketName', { value: rawBucket.bucketName });
    new CfnOutput(this, 'RawBucketArn', { value: rawBucket.bucketArn });
    new CfnOutput(this, 'KbBucketName', { value: kbBucket.bucketName });
    new CfnOutput(this, 'KbBucketArn', { value: kbBucket.bucketArn });
    new CfnOutput(this, 'TableBucketName', { value: tableBucketName });
    new CfnOutput(this, 'TableBucketArn', { value: tableBucket.attrTableBucketArn });
    new CfnOutput(this, 'GlueS3TablesCatalogArn', { value: s3TablesCatalogArn });
    new CfnOutput(this, 'NamespaceName', { value: namespace.namespace });
    new CfnOutput(this, 'DynamoDbTableName', { value: eventsTable.tableName });
    new CfnOutput(this, 'DynamoDbTableArn', { value: eventsTable.tableArn });
    new CfnOutput(this, 'GlueDatabaseName', { value: glueDatabase.ref });
    new CfnOutput(this, 'GlueConnectionName', { value: glueConnectionName });
    new CfnOutput(this, 'GlueConnectionArn', { value: glueConnectionArn });
    new CfnOutput(this, 'KnowledgeBaseId', { value: kb.attrKnowledgeBaseId });
    new CfnOutput(this, 'KnowledgeBaseArn', { value: kb.attrKnowledgeBaseArn });
    if (publicDataSource && restrictedDataSource) {
      new CfnOutput(this, 'PublicDataSourceId', { value: publicDataSource.attrDataSourceId });
      new CfnOutput(this, 'RestrictedDataSourceId', { value: restrictedDataSource.attrDataSourceId });
    }
    new CfnOutput(this, 'KbRoleArn', { value: kbRole.roleArn });
    new CfnOutput(this, 'ContextKbIngestRoleArn', { value: contextKbIngestRole.roleArn });
    new CfnOutput(this, 'ContextGlueIngestRoleArn', { value: contextGlueIngestRole.roleArn });
    new CfnOutput(this, 'ContextDataAccessRoleArn', { value: contextDataAccessRole.roleArn });
    new CfnOutput(this, 'LakeFormationS3TablesRoleArn', { value: lfS3TablesRole.roleArn });
  }
}
