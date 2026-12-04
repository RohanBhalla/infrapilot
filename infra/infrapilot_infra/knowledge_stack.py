"""Document search on AWS (plan C4, C6): docs bucket, S3 Vectors index, Bedrock Knowledge Base.

Chunks are made locally by data_collection (one .md file plus a .metadata.json sidecar each) and
uploaded with infra/scripts/sync_knowledge.sh. The Knowledge Base does no chunking of its own,
so cloud and local search see the same chunks.
"""

from __future__ import annotations

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_bedrock as bedrock,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_logs as logs,
    aws_scheduler as scheduler,
    aws_s3 as s3,
    aws_s3vectors as s3vectors,
    aws_dynamodb as dynamodb,
    aws_stepfunctions as sfn,
    aws_stepfunctions_tasks as tasks,
)
from constructs import Construct
from pathlib import Path
import csv

from .ingest_bundle import ingest_code

from .helpers import describe_cdk_helpers

EMBED_MODEL = "amazon.titan-embed-text-v2:0"  # same model as the local LanceDB index
DIMENSIONS = 1024
PREFIX = "kb_export/"
REPO = Path(__file__).resolve().parents[2]


class KnowledgeStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        # Stores the last fetched state of each documentation URL.
        ingest_state = dynamodb.Table(
            self,
            "IngestStateTable",
            table_name="ingest_state",
            partition_key=dynamodb.Attribute(
                name="url",
                type=dynamodb.AttributeType.STRING,
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
        )
        pipeline_state = dynamodb.Table(
            self,
            "PipelineState",
            partition_key=dynamodb.Attribute(name="run_id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="source_id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
        )
        # The chunks can be rebuilt from data_collection, so the bucket is not kept on destroy.
        docs = s3.Bucket(
            self, "DocsBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )

        vectors = s3vectors.CfnVectorBucket(self, "VectorBucket")
        vectors.apply_removal_policy(RemovalPolicy.DESTROY)
        index = s3vectors.CfnIndex(
            self, "Index",
            vector_bucket_arn=vectors.attr_vector_bucket_arn,
            data_type="float32",
            dimension=DIMENSIONS,
            distance_metric="cosine",
            # Chunk text is larger than the 2 KB of filterable metadata S3 Vectors allows, so the
            # Knowledge Base's own fields are stored but not filterable. Our sidecar fields
            # (category, doc_type, ...) stay filterable.
            metadata_configuration=s3vectors.CfnIndex.MetadataConfigurationProperty(
                non_filterable_metadata_keys=["AMAZON_BEDROCK_TEXT", "AMAZON_BEDROCK_METADATA"]),
        )
        index.apply_removal_policy(RemovalPolicy.DESTROY)

        model_arn = f"arn:aws:bedrock:{self.region}::foundation-model/{EMBED_MODEL}"
        role = iam.Role(self, "KnowledgeBaseRole",
                        assumed_by=iam.ServicePrincipal("bedrock.amazonaws.com", conditions={
                            "StringEquals": {"aws:SourceAccount": self.account}}))
        role.add_to_policy(iam.PolicyStatement(actions=["bedrock:InvokeModel"], resources=[model_arn]))
        docs.grant_read(role, f"{PREFIX}*")
        role.add_to_policy(iam.PolicyStatement(actions=["s3:ListBucket"], resources=[docs.bucket_arn]))
        role.add_to_policy(iam.PolicyStatement(
            actions=["s3vectors:PutVectors", "s3vectors:GetVectors", "s3vectors:DeleteVectors",
                     "s3vectors:QueryVectors", "s3vectors:GetIndex"],
            resources=[index.attr_index_arn]))

        kb = bedrock.CfnKnowledgeBase(
            self, "KnowledgeBase",
            name="infrapilot-docs",
            description="InfraPilot DevOps documentation (chunks from data_collection)",
            role_arn=role.role_arn,
            knowledge_base_configuration=bedrock.CfnKnowledgeBase.KnowledgeBaseConfigurationProperty(
                type="VECTOR",
                vector_knowledge_base_configuration=bedrock.CfnKnowledgeBase.VectorKnowledgeBaseConfigurationProperty(
                    embedding_model_arn=model_arn,
                    embedding_model_configuration=bedrock.CfnKnowledgeBase.EmbeddingModelConfigurationProperty(
                        bedrock_embedding_model_configuration=bedrock.CfnKnowledgeBase
                        .BedrockEmbeddingModelConfigurationProperty(dimensions=DIMENSIONS,
                                                                    embedding_data_type="FLOAT32")),
                ),
            ),
            storage_configuration=bedrock.CfnKnowledgeBase.StorageConfigurationProperty(
                type="S3_VECTORS",
                s3_vectors_configuration=bedrock.CfnKnowledgeBase.S3VectorsConfigurationProperty(
                    index_arn=index.attr_index_arn),
            ),
        )
        kb.node.add_dependency(role)  # the role's policy must exist before Bedrock checks it

        source = bedrock.CfnDataSource(
            self, "Docs",
            name="kb-export",
            knowledge_base_id=kb.attr_knowledge_base_id,
            data_source_configuration=bedrock.CfnDataSource.DataSourceConfigurationProperty(
                type="S3",
                s3_configuration=bedrock.CfnDataSource.S3DataSourceConfigurationProperty(
                    bucket_arn=docs.bucket_arn, inclusion_prefixes=[PREFIX]),
            ),
            vector_ingestion_configuration=bedrock.CfnDataSource.VectorIngestionConfigurationProperty(
                chunking_configuration=bedrock.CfnDataSource.ChunkingConfigurationProperty(
                    chunking_strategy="NONE")),
        )

        ingest = lambda_.Function(
            self,
            "SourceIngestFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="infrapilot_data.ingest_lambda.handler",
            code=ingest_code(),
            memory_size=2048,
            timeout=Duration.minutes(14),
            environment={
                "INFRAPILOT_KB_S3_BUCKET": docs.bucket_name,
                "INFRAPILOT_KB_ID": kb.attr_knowledge_base_id,
                "INFRAPILOT_DATA_SOURCE_ID": source.attr_data_source_id,
                "INFRAPILOT_DATA_DIR": "/tmp/infrapilot-data",
                "INFRAPILOT_AWS_CACHE": "true",
                "INFRAPILOT_DDB_TABLE": ingest_state.table_name,
                "INFRAPILOT_S3_BUCKET": docs.bucket_name,
                "INFRAPILOT_PIPELINE_STATE_TABLE": pipeline_state.table_name,
            },
            log_group=logs.LogGroup(
                self,
                "SourceIngestLogs",
                retention=logs.RetentionDays.TWO_WEEKS,
                removal_policy=RemovalPolicy.DESTROY,
            ),
        )
        docs.grant_read_write(ingest)
        ingest_state.grant_read_write_data(ingest)
        pipeline_state.grant_read_write_data(ingest)
        ingest.add_to_role_policy(iam.PolicyStatement(
            actions=["bedrock:StartIngestionJob"],
            # Bedrock validates the knowledge-base and data-source pair at runtime;
            # this API currently requires a wildcard resource in the execution policy.
            resources=["*"],
        ))

        source_file = REPO / "data_collection" / "sources" / "sources.csv"
        with source_file.open(newline="") as file:
            source_ids = [row["#"] for row in csv.DictReader(file)]

        source_task = tasks.LambdaInvoke(
            self,
            "ProcessSource",
            lambda_function=ingest,
            # ProcessSources.item_selector below converts the Map value into the
            # ordinary Lambda event object. The nested task should read '$', not
            # the Map context path directly.
            payload=sfn.TaskInput.from_json_path_at("$"),
            result_selector={"status": "SUCCEEDED"},
        )
        # One failed source must not stop the others or the Bedrock refresh. Only the
        # error name is kept: full causes from many sources could exceed the state limit.
        source_task.add_catch(
            sfn.Pass(
                self,
                "RecordSourceFailure",
                parameters={
                    "status": "FAILED",
                    "source_id.$": "$.source_id",
                    "error.$": "$.error.Error",
                },
            ),
            errors=["States.ALL"],
            result_path="$.error",
        )
        source_map = sfn.Map(
            self,
            "ProcessSources",
            items_path=sfn.JsonPath.string_at("$.source_ids"),
            item_selector={
                "source_id.$": "$$.Map.Item.Value",
                "bucket": docs.bucket_name,
                "run_id.$": "$$.Execution.Id",
            },
            max_concurrency=4,
            result_path="$.results",
        )
        source_map.item_processor(source_task)
        finalize = tasks.LambdaInvoke(
            self,
            "StartKnowledgeBaseIngestion",
            lambda_function=ingest,
            payload=sfn.TaskInput.from_object({
                "operation": "finalize",
                "bucket": docs.bucket_name,
                "knowledge_base_id": kb.attr_knowledge_base_id,
                "data_source_id": source.attr_data_source_id,
                "run_id": sfn.JsonPath.string_at("$$.Execution.Id"),
            }),
            result_path=sfn.JsonPath.DISCARD,
        )
        # After the refresh starts, end the execution as FAILED if any source failed, so
        # failures stay visible. A boolean avoids a JSONPath filter, which can match nothing.
        collect_results = sfn.Pass(
            self,
            "CollectSourceResults",
            parameters={
                "any_failed.$": "States.ArrayContains($.results[*].status, 'FAILED')",
                "results.$": "$.results",
            },
        )
        report_outcome = (
            sfn.Choice(self, "AnySourceFailed")
            .when(
                sfn.Condition.boolean_equals("$.any_failed", True),
                sfn.Fail(
                    self,
                    "SourcesFailed",
                    error="SourcesFailed",
                    cause="Some sources failed; the refresh started with the rest. "
                          "See CollectSourceResults output and the PipelineState table.",
                ),
            )
            .otherwise(sfn.Succeed(self, "AllSourcesSucceeded"))
        )
        load_sources = sfn.Pass(
            self,
            "LoadConfiguredSources",
            result=sfn.Result.from_object({"source_ids": source_ids}),
        )
        state_machine = sfn.StateMachine(
            self,
            "IngestionStateMachine",
            definition_body=sfn.DefinitionBody.from_chainable(
                load_sources.next(source_map).next(finalize)
                .next(collect_results).next(report_outcome)
            ),
            timeout=Duration.hours(12),
        )
        state_machine.add_to_role_policy(iam.PolicyStatement(
            actions=["lambda:InvokeFunction"],
            resources=[ingest.function_arn],
        ))

        # Start the complete state machine, rather than invoking a source
        # Lambda directly. This preserves the Map fan-out and finalizer order.
        schedule_expression = (
            self.node.try_get_context("ingestionSchedule")
            or "cron(0 7 1 * ? *)"
        )
        schedule_timezone = (
            self.node.try_get_context("ingestionScheduleTimezone")
            or "America/New_York"
        )
        schedule_role = iam.Role(
            self,
            "IngestionScheduleRole",
            assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com"),
        )
        schedule_role.add_to_policy(iam.PolicyStatement(
            actions=["states:StartExecution"],
            resources=[state_machine.state_machine_arn],
        ))
        ingestion_schedule = scheduler.CfnSchedule(
            self,
            "IngestionSchedule",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(
                mode="OFF",
            ),
            schedule_expression=schedule_expression,
            schedule_expression_timezone=schedule_timezone,
            target=scheduler.CfnSchedule.TargetProperty(
                arn=state_machine.state_machine_arn,
                role_arn=schedule_role.role_arn,
                input="{}",
            ),
            description="Scheduled source refresh for the InfraPilot knowledge base",
            state="ENABLED",
        )
        # CfnSchedule requires a dependency on the low-level state-machine
        # resource; the high-level StateMachine construct is not a CfnResource.
        ingestion_schedule.add_dependency(state_machine.node.default_child)

        self.knowledge_base_id = kb.attr_knowledge_base_id
        self.knowledge_base_arn = kb.attr_knowledge_base_arn

        describe_cdk_helpers(self, "the docs bucket")

        CfnOutput(self, "DocsBucketName", value=docs.bucket_name)
        CfnOutput(self, "KnowledgeBaseId", value=kb.attr_knowledge_base_id)
        CfnOutput(self, "DataSourceId", value=source.attr_data_source_id)
        CfnOutput(self, "VectorIndexArn", value=index.attr_index_arn)
        CfnOutput(self, "IngestionStateMachineArn", value=state_machine.state_machine_arn)
        CfnOutput(self, "IngestionScheduleName", value=ingestion_schedule.ref)
        CfnOutput(self, "PipelineStateTable", value=pipeline_state.table_name)
