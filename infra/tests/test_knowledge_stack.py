import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from infrapilot_infra.knowledge_stack import KnowledgeStack


@pytest.fixture(scope="module")
def t():
    app = cdk.App()
    stack = KnowledgeStack(app, "Test", env=cdk.Environment(account="123456789012", region="us-east-1"))
    return Template.from_stack(stack)


def test_index_matches_titan_v2_and_keeps_text_unfilterable(t):
    t.has_resource_properties("AWS::S3Vectors::Index", {
        "DataType": "float32", "Dimension": 1024, "DistanceMetric": "cosine",
        "MetadataConfiguration": {"NonFilterableMetadataKeys": ["AMAZON_BEDROCK_TEXT", "AMAZON_BEDROCK_METADATA"]},
    })


def test_knowledge_base_uses_s3_vectors_and_titan(t):
    t.has_resource_properties("AWS::Bedrock::KnowledgeBase", {
        "StorageConfiguration": Match.object_like({"Type": "S3_VECTORS"}),
        "KnowledgeBaseConfiguration": {"Type": "VECTOR", "VectorKnowledgeBaseConfiguration": Match.object_like({
            "EmbeddingModelArn": "arn:aws:bedrock:us-east-1::foundation-model/amazon.titan-embed-text-v2:0"})},
    })


def test_data_source_keeps_our_chunks(t):
    t.has_resource_properties("AWS::Bedrock::DataSource", {
        "VectorIngestionConfiguration": {"ChunkingConfiguration": {"ChunkingStrategy": "NONE"}},
        "DataSourceConfiguration": Match.object_like({"S3Configuration": Match.object_like({
            "InclusionPrefixes": ["kb_export/"]})}),
    })


def test_no_opensearch(t):
    # OpenSearch Serverless has a large always-on minimum cost (plan §8).
    t.resource_count_is("AWS::OpenSearchServerless::Collection", 0)


def test_the_cdk_helper_lambda_has_a_description(t):
    t.has_resource_properties("AWS::Lambda::Function", {
        "Description": Match.string_like_regexp("^InfraPilot .*docs bucket")})


def test_source_ingestion_lambda_has_safe_timeout_and_map(t):
    t.has_resource_properties("AWS::Lambda::Function", {
        "Timeout": 840,
        "MemorySize": 2048,
        "Handler": "infrapilot_data.ingest_lambda.handler",
        "Environment": {"Variables": {
            "INFRAPILOT_AWS_CACHE": "true",
            "INFRAPILOT_PIPELINE_STATE_TABLE": Match.any_value(),
        }},
    })
    t.resource_count_is("AWS::StepFunctions::StateMachine", 1)
    t.resource_count_is("AWS::DynamoDB::Table", 2)


def test_ingestion_schedule_starts_the_state_machine_monthly(t):
    t.has_resource_properties("AWS::Scheduler::Schedule", {
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "ScheduleExpression": "cron(0 7 1 * ? *)",
        "ScheduleExpressionTimezone": "America/New_York",
        "State": "ENABLED",
        "Target": Match.object_like({
            "Arn": Match.any_value(),
            "Input": "{}",
            "RoleArn": Match.any_value(),
        }),
    })
    t.resource_count_is("AWS::Scheduler::Schedule", 1)


def test_ingestion_schedule_role_can_start_step_functions(t):
    t.has_resource_properties("AWS::IAM::Policy", {
        "PolicyDocument": Match.object_like({
            "Statement": Match.array_with([
                Match.object_like({
                    "Action": "states:StartExecution",
                    "Effect": "Allow",
                }),
            ]),
        }),
    })


def test_ingestion_schedule_can_be_overridden_with_cdk_context():
    app = cdk.App(context={
        "ingestionSchedule": "rate(6 hours)",
        "ingestionScheduleTimezone": "UTC",
    })
    stack = KnowledgeStack(
        app,
        "ScheduledTest",
        env=cdk.Environment(account="123456789012", region="us-east-1"),
    )
    Template.from_stack(stack).has_resource_properties(
        "AWS::Scheduler::Schedule",
        {
            "ScheduleExpression": "rate(6 hours)",
            "ScheduleExpressionTimezone": "UTC",
        },
    )
