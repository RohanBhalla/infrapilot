"""Sandbox deploy and teardown workflows (plan C12, C13; decisions 004 and 005).

Approving a request starts `Deploy`; the Tear down button starts `Teardown`. Both are Step
Functions Standard workflows that call CloudFormation directly (no CodeBuild) and use the sandbox
ops Lambda (api/infrapilot_api/sandbox_handler.py) for status checks and to record outcomes:

    Deploy:   CreateStack (sandbox role, OnFailure=DELETE) → Started → [Wait 15 s → Status]* →
              CREATE_COMPLETE: Deployed (upload sample page, record outputs) | *_IN_PROGRESS: wait | else: Failed
              A container plan (step 7.4) builds first: CREATE_COMPLETE → BuildParams → CodeBuild builds the
              image and pushes it to the stack's repository → UpdateStack ImageTag (starts the task) →
              [Wait 15 s → Status]* → UPDATE_COMPLETE: Deployed (records the task's address) | else: Failed
    Teardown: Empty buckets → DeleteStack → [Wait 15 s → Status]* → GONE: TornDown | else: TeardownFailed
    Janitor:  every hour, tear down sandboxes past their 4 hours (api/infrapilot_api/janitor.py)
    Account:  a step in the user's own account (preview, apply, delete, discard), run by the ops Lambda
              through their InfraPilotAccess role: Start → [Wait 10 s → Check]* → Finish
              (api/infrapilot_api/account_ops.py). Credentials never appear in the workflow.

Cost: a deploy takes ~15–40 state transitions; 4,000 a month are free, then $0.025 per 1,000.
An image build is ~2–4 minutes of CodeBuild arm1.small (about $0.0034 a minute), only for container plans.
The janitor is ~730 Lambda runs a month and an EventBridge rule, both inside the free tier.
"""

from __future__ import annotations

from aws_cdk import Duration, RemovalPolicy, Stack, aws_events as events, aws_events_targets as targets
from aws_cdk import aws_codebuild as codebuild, aws_iam as iam, aws_lambda as lambda_, aws_logs as logs
from aws_cdk import aws_stepfunctions as sfn, aws_stepfunctions_tasks as tasks
from constructs import Construct

from .sandbox_stack import PREFIX, service_role_arn

POLL = Duration.seconds(15)


class DeployWorkflow(Construct):
    def __init__(self, scope: Construct, construct_id: str, *, code: lambda_.Code, requests, artifacts,
                 sessions=None) -> None:
        super().__init__(scope, construct_id)
        stack = Stack.of(self)
        a, r, p = stack.account, stack.region, stack.partition
        stacks_arn = f"arn:{p}:cloudformation:{r}:{a}:stack/{PREFIX}*/*"
        role_arn = service_role_arn(stack)

        self.ops = lambda_.Function(
            self, "OpsFunction",
            description="InfraPilot sandbox ops: checks ip-sbx-* stack status, uploads the sample page or the "
                        "user's checked site, empties "
                        "sandbox buckets before delete and records each deploy's outcome.",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="infrapilot_api.sandbox_handler.handler",
            code=code,
            memory_size=512,  # a user's site: up to 20 MB zipped, 50 MB unzipped (decision 006)
            timeout=Duration.minutes(2),
            environment={"REQUESTS_TABLE": requests.table_name, "ARTIFACTS_BUCKET": artifacts.bucket_name,
                         "POWERTOOLS_SERVICE_NAME": "infrapilot-sandbox"},
            log_group=logs.LogGroup(self, "OpsLogs", retention=logs.RetentionDays.TWO_WEEKS,
                                    removal_policy=RemovalPolicy.DESTROY),
        )
        requests.grant(self.ops, "dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem")
        artifacts.grant_read(self.ops, "requests/*")
        artifacts.grant_read(self.ops, "uploads/*")  # users' site zips
        self.ops.add_to_role_policy(iam.PolicyStatement(  # the container sandbox's address (step 7.4)
            actions=["ecs:ListTasks", "ecs:DescribeTasks", "ec2:DescribeNetworkInterfaces"], resources=["*"]))
        self.ops.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudformation:DescribeStacks", "cloudformation:DescribeStackEvents",
                     "cloudformation:ListStackResources", "cloudformation:DescribeStackResource",
                     "cloudformation:CancelUpdateStack"], resources=[stacks_arn]))
        self.ops.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion", "s3:ListBucket",
                     "s3:ListBucketVersions"],
            resources=[f"arn:{p}:s3:::{PREFIX}*", f"arn:{p}:s3:::{PREFIX}*/*"]))

        def op(name: str, action: str, payload: dict, result_path: str | None = sfn.JsonPath.DISCARD):
            return tasks.LambdaInvoke(
                self, name, lambda_function=self.ops, payload_response_only=True, result_path=result_path,
                payload=sfn.TaskInput.from_object({"action": action, **payload}),
                retry_on_service_exceptions=True)

        request_id = sfn.JsonPath.string_at("$.request_id")
        error = sfn.JsonPath.string_at("$.error.Cause")

        # Deploy ------------------------------------------------------------------------------
        failed_before_stack = op("FailedToCreate", "failed", {"request_id": request_id, "error": error})
        failed = op("Failed", "failed", {"request_id": request_id, "stack": sfn.JsonPath.string_at("$.stack_id"),
                                         "error": "The deploy failed."})
        failed_caught = op("FailedWithError", "failed", {
            "request_id": request_id, "stack": sfn.JsonPath.string_at("$.stack_id"), "error": error})
        deploy_failed = sfn.Fail(self, "DeployFailed")
        for f in (failed_before_stack, failed, failed_caught):
            f.next(deploy_failed)

        create = tasks.CallAwsService(
            self, "CreateStack", service="cloudformation", action="createStack",
            iam_resources=[stacks_arn],
            parameters={
                "StackName": sfn.JsonPath.string_at("$.stack_name"),
                "TemplateBody": sfn.JsonPath.string_at("$.template_body"),
                "Parameters": sfn.JsonPath.list_at("$.parameters"),
                "RoleARN": role_arn,
                "OnFailure": "DELETE",
                "Capabilities": ["CAPABILITY_IAM"],
                "ClientRequestToken": sfn.JsonPath.format("ip-{}", request_id),
                "Tags": [{"Key": "lifecycle", "Value": "ephemeral"}, {"Key": "project", "Value": "infrapilot"},
                         {"Key": "infrapilot-request", "Value": request_id}],
            },
            result_selector={"stack_id": sfn.JsonPath.string_at("$.StackId")},
            result_path="$.created",
        )
        create.add_catch(failed_before_stack, result_path="$.error")
        # Keep only what later steps need (drops the template from the state).
        keep = sfn.Pass(self, "KeepIds", parameters={
            "request_id": request_id, "stack_id": sfn.JsonPath.string_at("$.created.stack_id"),
            "build": sfn.JsonPath.string_at("$.build")})
        started = op("Started", "started", {"request_id": request_id,
                                            "stack_id": sfn.JsonPath.string_at("$.stack_id")})
        wait = sfn.Wait(self, "WaitForCreate", time=sfn.WaitTime.duration(POLL))
        check = op("CreateStatus", "status", {"stack": sfn.JsonPath.string_at("$.stack_id")}, "$.check")
        deployed = op("Deployed", "deployed", {"request_id": request_id,
                                               "stack": sfn.JsonPath.string_at("$.stack_id")})
        for step in (started, check, deployed):
            step.add_catch(failed_caught, result_path="$.error")

        # Container plans (step 7.4): build the image, then start the service with it -------------
        # The build context is the plan's Dockerfile around a team sample app (never the user's code),
        # saved by the chat Lambda as requests/<id>/source.zip. The buildspec is fixed here.
        self.builder = codebuild.Project(
            self, "ImageBuild",
            description="InfraPilot sandbox: builds a container plan's Dockerfile around a team sample app and "
                        "pushes it to the sandbox's ECR repository.",
            environment=codebuild.BuildEnvironment(
                build_image=codebuild.LinuxArmBuildImage.AMAZON_LINUX_2023_STANDARD_3_0,
                compute_type=codebuild.ComputeType.SMALL, privileged=True),  # privileged: runs Docker
            build_spec=codebuild.BuildSpec.from_object({
                "version": "0.2",
                "phases": {
                    "pre_build": {"commands": [
                        'aws s3 cp "s3://$ARTIFACTS_BUCKET/requests/$REQUEST_ID/source.zip" /tmp/source.zip',
                        "mkdir -p /tmp/src && unzip -q /tmp/source.zip -d /tmp/src",
                        'aws ecr get-login-password | docker login --username AWS --password-stdin "${REPO_URI%%/*}"',
                    ]},
                    "build": {"commands": [
                        'docker build -t "$REPO_URI:$IMAGE_TAG" /tmp/src',
                        'docker push "$REPO_URI:$IMAGE_TAG"',
                    ]},
                },
            }),
            environment_variables={"ARTIFACTS_BUCKET": codebuild.BuildEnvironmentVariable(
                value=artifacts.bucket_name)},
            timeout=Duration.minutes(20),
            logging=codebuild.LoggingOptions(cloud_watch=codebuild.CloudWatchLoggingOptions(
                log_group=logs.LogGroup(self, "ImageBuildLogs", retention=logs.RetentionDays.TWO_WEEKS,
                                        removal_policy=RemovalPolicy.DESTROY))),
        )
        artifacts.grant_read(self.builder, "requests/*")
        self.builder.add_to_role_policy(iam.PolicyStatement(actions=["ecr:GetAuthorizationToken"], resources=["*"]))
        self.builder.add_to_role_policy(iam.PolicyStatement(  # push only to sandbox repositories
            actions=["ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
                     "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage"],
            resources=[f"arn:{p}:ecr:{r}:{a}:repository/{PREFIX}*"]))

        build_params = op("BuildParams", "build_params", {"request_id": request_id,
                                                         "stack": sfn.JsonPath.string_at("$.stack_id")}, "$.build_params")
        build = tasks.CodeBuildStartBuild(
            self, "BuildImage", project=self.builder, integration_pattern=sfn.IntegrationPattern.RUN_JOB,
            environment_variables_override={
                "REQUEST_ID": codebuild.BuildEnvironmentVariable(value=request_id),
                "REPO_URI": codebuild.BuildEnvironmentVariable(
                    value=sfn.JsonPath.string_at("$.build_params.repo_uri")),
                "IMAGE_TAG": codebuild.BuildEnvironmentVariable(
                    value=sfn.JsonPath.string_at("$.build_params.tag")),
            },
            result_path=sfn.JsonPath.DISCARD)
        update = tasks.CallAwsService(
            self, "StartService", service="cloudformation", action="updateStack", iam_resources=[stacks_arn],
            parameters={"StackName": sfn.JsonPath.string_at("$.stack_id"), "UsePreviousTemplate": True,
                        "Parameters": sfn.JsonPath.list_at("$.build_params.parameters"),
                        "RoleARN": role_arn, "Capabilities": ["CAPABILITY_IAM"]},
            result_path=sfn.JsonPath.DISCARD)
        wait_update = sfn.Wait(self, "WaitForService", time=sfn.WaitTime.duration(POLL))
        check_update = op("ServiceStatus", "status", {"stack": sfn.JsonPath.string_at("$.stack_id"),
                                                      "since": sfn.JsonPath.string_at("$$.Execution.StartTime")},
                          "$.check")
        for step in (build_params, build, update, check_update):
            step.add_catch(failed_caught, result_path="$.error")

        status = "$.check.status"
        built = sfn.Choice(self, "Started?") \
            .when(sfn.Condition.string_equals(status, "UPDATE_COMPLETE"), deployed) \
            .when(sfn.Condition.string_matches(status, "*_IN_PROGRESS"), wait_update) \
            .otherwise(failed)
        build_first = build_params.next(build).next(update).next(wait_update).next(check_update).next(built)
        deploy = (create.next(keep).next(started).next(wait).next(check).next(
            sfn.Choice(self, "Created?")
            .when(sfn.Condition.and_(sfn.Condition.string_equals(status, "CREATE_COMPLETE"),
                                     sfn.Condition.boolean_equals("$.build", True)), build_first)
            .when(sfn.Condition.string_equals(status, "CREATE_COMPLETE"), deployed.next(sfn.Succeed(self, "Live")))
            # Also waits while a failed stack is deleted, so Failed can tell the stack is gone.
            .when(sfn.Condition.string_matches(status, "*_IN_PROGRESS"), wait)
            .otherwise(failed)))

        # Teardown ----------------------------------------------------------------------------
        teardown_failed = op("TeardownFailed", "teardown_failed", {"request_id": request_id, "error": error})
        teardown_failed_status = op("DeleteFailed", "teardown_failed", {"request_id": request_id})
        not_deleted = sfn.Fail(self, "NotDeleted")
        teardown_failed.next(not_deleted)
        teardown_failed_status.next(not_deleted)

        stack_ref = sfn.JsonPath.string_at("$.stack")
        empty = op("EmptyBuckets", "empty", {"stack": stack_ref})
        delete = tasks.CallAwsService(
            self, "DeleteStack", service="cloudformation", action="deleteStack", iam_resources=[stacks_arn],
            parameters={"StackName": stack_ref, "RoleARN": role_arn}, result_path=sfn.JsonPath.DISCARD)
        wait_delete = sfn.Wait(self, "WaitForDelete", time=sfn.WaitTime.duration(POLL))
        check_delete = op("DeleteStatus", "status", {"stack": stack_ref}, "$.check")
        torn_down = op("TornDown", "torn_down", {"request_id": request_id})
        for step in (empty, delete, check_delete, torn_down):
            step.add_catch(teardown_failed, result_path="$.error")

        teardown = (empty.next(delete).next(wait_delete).next(check_delete).next(
            sfn.Choice(self, "Deleted?")
            .when(sfn.Condition.string_equals(status, "GONE"), torn_down.next(sfn.Succeed(self, "Gone")))
            .when(sfn.Condition.string_equals(status, "DELETE_FAILED"), teardown_failed_status)
            .otherwise(wait_delete)))

        def machine(name: str, definition) -> sfn.StateMachine:
            m = sfn.StateMachine(
                self, name, definition_body=sfn.DefinitionBody.from_chainable(definition),
                timeout=Duration.hours(1),
                logs=sfn.LogOptions(destination=logs.LogGroup(
                    self, f"{name}Logs", retention=logs.RetentionDays.TWO_WEEKS,
                    removal_policy=RemovalPolicy.DESTROY), level=sfn.LogLevel.ERROR))
            # CloudFormation needs to be handed the sandbox role; nothing else may be passed.
            m.add_to_role_policy(iam.PolicyStatement(
                actions=["iam:PassRole"], resources=[role_arn],
                conditions={"StringEquals": {"iam:PassedToService": "cloudformation.amazonaws.com"}}))
            m.add_to_role_policy(iam.PolicyStatement(actions=["cloudformation:TagResource"],
                                                     resources=[stacks_arn]))
            return m

        self.deploy = machine("Deploy", deploy)
        self.teardown = machine("Teardown", teardown)

        # Account: a step in the user's own AWS account ---------------------------------------
        mode = sfn.JsonPath.string_at("$.mode")
        account_finish_failed = op("AccountFailed", "account_finish",
                                   {"request_id": request_id, "mode": mode, "error": sfn.JsonPath.object_at("$.error")})
        account_start = op("AccountStart", "account_start", {"request_id": request_id, "mode": mode})
        account_wait = sfn.Wait(self, "AccountWait", time=sfn.WaitTime.duration(Duration.seconds(10)))
        account_check = op("AccountCheck", "account_check", {"request_id": request_id, "mode": mode}, "$.check")
        account_finish = op("AccountFinish", "account_finish", {"request_id": request_id, "mode": mode})
        for step in (account_start, account_check):
            step.add_catch(account_finish_failed, result_path="$.error")
        account = account_start.next(account_wait).next(account_check).next(
            sfn.Choice(self, "AccountDone?")
            .when(sfn.Condition.boolean_equals("$.check.done", True), account_finish)
            .otherwise(account_wait))
        # An OpenSearch domain can take 20+ minutes; nothing InfraPilot makes takes 2 hours.
        self.account = sfn.StateMachine(
            self, "Account", definition_body=sfn.DefinitionBody.from_chainable(account), timeout=Duration.hours(2),
            logs=sfn.LogOptions(destination=logs.LogGroup(
                self, "AccountLogs", retention=logs.RetentionDays.TWO_WEEKS, removal_policy=RemovalPolicy.DESTROY),
                level=sfn.LogLevel.ERROR))
        if sessions is not None:  # the user's connection (role ARN and external ID)
            sessions.grant(self.ops, "dynamodb:GetItem")
            self.ops.add_environment("SESSIONS_TABLE", sessions.table_name)
        self.ops.add_to_role_policy(iam.PolicyStatement(  # only users' InfraPilotAccess roles, with their external ID
            actions=["sts:AssumeRole"], resources=[f"arn:{p}:iam::*:role/InfraPilotAccess"]))

        # Janitor -----------------------------------------------------------------------------
        self.janitor = lambda_.Function(
            self, "JanitorFunction",
            description="InfraPilot sandbox janitor: every hour, tears down ip-sbx-* sandboxes past their 4 hours, "
                        "deletes stray ones and releases stuck one-sandbox locks.",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="infrapilot_api.janitor.handler",
            code=code,
            memory_size=256,
            timeout=Duration.minutes(5),
            environment={"REQUESTS_TABLE": requests.table_name, "TEARDOWN_STATE_MACHINE": self.teardown.state_machine_arn,
                         "SANDBOX_ROLE_ARN": role_arn, "POWERTOOLS_SERVICE_NAME": "infrapilot-janitor"},
            log_group=logs.LogGroup(self, "JanitorLogs", retention=logs.RetentionDays.TWO_WEEKS,
                                    removal_policy=RemovalPolicy.DESTROY),
        )
        requests.grant(self.janitor, "dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Scan")
        self.teardown.grant_start_execution(self.janitor)
        self.janitor.add_to_role_policy(iam.PolicyStatement(  # ListStacks can't be limited to some stacks
            actions=["cloudformation:ListStacks"], resources=["*"]))
        self.janitor.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudformation:ListStackResources", "cloudformation:DeleteStack"], resources=[stacks_arn]))
        self.janitor.add_to_role_policy(iam.PolicyStatement(  # stray stacks are deleted as the sandbox role
            actions=["iam:PassRole"], resources=[role_arn],
            conditions={"StringEquals": {"iam:PassedToService": "cloudformation.amazonaws.com"}}))
        self.janitor.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:DeleteObject", "s3:DeleteObjectVersion", "s3:ListBucket", "s3:ListBucketVersions"],
            resources=[f"arn:{p}:s3:::{PREFIX}*", f"arn:{p}:s3:::{PREFIX}*/*"]))
        events.Rule(self, "Hourly", description="InfraPilot: run the sandbox janitor every hour",
                    schedule=events.Schedule.rate(Duration.hours(1)),
                    targets=[targets.LambdaFunction(self.janitor, retry_attempts=0)])
