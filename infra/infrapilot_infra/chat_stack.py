"""The chat app on AWS (plan C8, C11, C15): website, login, chat API, session table, the
validator for generated files and the bucket they're saved to.

One stack, so `cdk deploy` creates all of it and `cdk destroy` removes all of it. The Lambda runs
api/infrapilot_api/lambda_handler.py: the assistant, with answers searched from the Knowledge Base
(InfraPilotKnowledge) and written by OpenAI.
"""

from __future__ import annotations

from pathlib import Path

from aws_cdk import (
    Annotations,
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_apigatewayv2 as apigw,
    aws_apigatewayv2_authorizers as authorizers,
    aws_apigatewayv2_integrations as integrations,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_cognito as cognito,
    aws_ecr_assets as ecr_assets,
    aws_dynamodb as dynamodb,
    aws_events as events,
    aws_events_targets as targets,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_lambda_event_sources as event_sources,
    aws_logs as logs,
    aws_s3 as s3,
    aws_s3_deployment as s3deploy,
    aws_ses as ses,
    aws_sqs as sqs,
)
from constructs import Construct

from .chat_bundle import chat_code
from .customer_access import ACCESS_ROLE, TEMPLATE_KEY, customer_access_template
from .deploy_workflow import DeployWorkflow
from .helpers import describe_cdk_helpers
from .monitoring import Monitoring
from .sandbox_stack import boundary_arn

REPO = Path(__file__).resolve().parents[2]
LOCAL_DEV = "http://localhost:5173"  # Vite dev server; Cognito allows plain http only for localhost
OPENAI_KEY_PARAM = "/infrapilot/openai-api-key"  # SecureString, created by hand (see infra/README.md)
# Fine-grained token that can write only to the sample repo (SecureString, created by hand).
GITHUB_TOKEN_PARAM = "/infrapilot/github-token"
GITHUB_SAMPLE_REPO = "RohanBhalla/infrapilot-sample-site"  # generated workflows are opened here as PRs
# The InfraPilot GitHub App (github.com/apps/infrapilot-nyu). Its ID, client ID and name are public;
# the private key and client secret are SecureStrings, created by hand (see infra/README.md).
GITHUB_APP = {"GITHUB_APP_ID": "6105837", "GITHUB_APP_CLIENT_ID": "Iv23liYWYyMvnOAGOYwN",
              "GITHUB_APP_SLUG": "infrapilot-nyu"}
GITHUB_APP_KEY_PARAM = "/infrapilot/github-app-key"
GITHUB_APP_SECRET_PARAM = "/infrapilot/github-app-client-secret"
# Slack "@infrapilot" (api slack.py), on with `-c slack=true` once the Slack app exists. The signing
# secret and the bot token are SecureStrings, created by hand (see infra/README.md).
SLACK_SIGNING_SECRET_PARAM = "/infrapilot/slack-signing-secret"
SLACK_BOT_TOKEN_PARAM = "/infrapilot/slack-bot-token"


class ChatStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, knowledge_base_id: str,
                 knowledge_base_arn: str, frontend_dist: Path | None = None, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        dist = frontend_dist or REPO / "frontend" / "dist"

        # Website: a private bucket that only CloudFront can read.
        site_bucket = s3.Bucket(
            self, "SiteBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )
        site = cloudfront.Distribution(
            self, "Site",
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(site_bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            ),
            default_root_object="index.html",
            # The app has one page; paths like /onboarding/github (GitHub's redirect) load it too.
            error_responses=[cloudfront.ErrorResponse(http_status=code, response_http_status=200,
                                                      response_page_path="/index.html", ttl=Duration.seconds(0))
                             for code in (403, 404)],
            price_class=cloudfront.PriceClass.PRICE_CLASS_100,  # US/Europe edges only: cheapest
        )
        site_url = f"https://{site.distribution_domain_name}"
        app_urls = [site_url, f"{site_url}/", LOCAL_DEV, f"{LOCAL_DEV}/"]

        # Login: Cognito hosted sign-in. Users are added by the team, not self-registered.
        # Anyone can sign up (TA feedback: a product people onboard to themselves). Email is
        # verified with a code; the per-user rate limits and the budget cap what one account can use.
        # Email isn't a required field on this pool (that can't change without replacing it), so a
        # small check refuses a sign-up without one.
        signup_check = lambda_.Function(
            self, "SignUpCheck",
            description="InfraPilot sign-up check: every new account needs an email address",
            runtime=lambda_.Runtime.PYTHON_3_12, architecture=lambda_.Architecture.ARM_64,
            handler="index.handler", timeout=Duration.seconds(5), memory_size=128,
            code=lambda_.Code.from_inline(
                "def handler(event, context):\n"
                "    if not event['request'].get('userAttributes', {}).get('email'):\n"
                "        raise Exception('Please sign up with an email address.')\n"
                "    return event\n"))
        users = cognito.UserPool(
            self, "Users",
            self_sign_up_enabled=True,
            auto_verify=cognito.AutoVerifiedAttrs(email=True),
            user_verification=cognito.UserVerificationConfig(
                email_subject="Your InfraPilot verification code",
                email_body="Your InfraPilot verification code is {####}",
                email_style=cognito.VerificationEmailStyle.CODE),
            lambda_triggers=cognito.UserPoolTriggers(pre_sign_up=signup_check),
            sign_in_aliases=cognito.SignInAliases(username=True, email=True),
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
            removal_policy=RemovalPolicy.DESTROY,
        )
        domain = users.add_domain("Domain", cognito_domain=cognito.CognitoDomainOptions(
            domain_prefix=f"infrapilot-{self.account}"))  # must be unique across AWS
        client = users.add_client(
            "WebClient",
            generate_secret=False,  # a browser app can't keep a secret
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True),
                scopes=[cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL, cognito.OAuthScope.PROFILE],
                callback_urls=app_urls,
                logout_urls=app_urls,
            ),
            prevent_user_existence_errors=True,
        )

        # Sessions and messages, one partition per Cognito user (see api/infrapilot_api/dynamo.py).
        sessions = dynamodb.Table(
            self, "Sessions",
            partition_key=dynamodb.Attribute(name="PK", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="SK", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="expires_at",  # old sessions are deleted for free
            removal_policy=RemovalPolicy.DESTROY,
        )

        # Generated plans (files, checks, setup), kept for the request workflow (C12). Deleted after
        # 30 days, like the sessions.
        artifacts = s3.Bucket(
            self, "Artifacts",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            encryption=s3.BucketEncryption.S3_MANAGED,
            # Users' site zips (decision 006) are only needed until the deploy, so they go after a day.
            lifecycle_rules=[s3.LifecycleRule(expiration=Duration.days(30)),
                             s3.LifecycleRule(prefix="uploads/", expiration=Duration.days(1))],
            # The browser sends a site zip straight here with a presigned POST from the chat Lambda.
            cors=[s3.CorsRule(allowed_methods=[s3.HttpMethods.POST], allowed_origins=[site_url, LOCAL_DEV],
                              allowed_headers=["*"], max_age=3600)],
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )

        # Deploy requests and their sandboxes, the audit history (C14; api/infrapilot_api/deploy_requests.py):
        # key `id`, plus a by_user index for each user's history. No TTL: history is kept.
        # Emails to users about their requests (api notifier.py), on with `-c notifyFrom=<sender>`:
        # the table's stream feeds the notifier.
        notify_from = self.node.try_get_context("notifyFrom")
        requests = dynamodb.Table(
            self, "Requests",
            partition_key=dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES if notify_from else None,
        )
        requests.add_global_secondary_index(
            index_name="by_user",
            partition_key=dynamodb.Attribute(name="user_id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="created_at", type=dynamodb.AttributeType.STRING),
        )

        # The linters (actionlint, hadolint, cfn-lint, checkov) as a container image: too big for
        # the chat Lambda's zip. CDK builds assistant/validator/Dockerfile with Docker and pushes it
        # to the CDK bootstrap ECR repository. It only reads the files it's sent, so no permissions.
        # 2 GB gives checkov enough CPU to check a workflow in ~2 s; it costs only while it runs.
        validator = lambda_.DockerImageFunction(
            self, "ValidatorFunction",
            description="InfraPilot validator: runs actionlint, hadolint, cfn-lint and checkov on generated "
                        "files sent by the chat Lambda and returns the findings. No AWS permissions.",
            code=lambda_.DockerImageCode.from_image_asset(
                str(REPO / "assistant"), file="validator/Dockerfile",
                platform=ecr_assets.Platform.LINUX_ARM64),
            architecture=lambda_.Architecture.ARM_64,
            memory_size=2048,
            timeout=Duration.seconds(20),
            log_group=logs.LogGroup(self, "ValidatorLogs", retention=logs.RetentionDays.TWO_WEEKS,
                                    removal_policy=RemovalPolicy.DESTROY),
        )
        # Keep it warm: a cold start (~5 s, plus checkov loading) can pass the chat's 12 s wait, and the
        # checks then show as "skipped". A ping every 5 minutes runs the linters on a tiny template:
        # ~8,640 short runs a month, inside the free tier. One copy always on (provisioned concurrency)
        # would be steadier but costs ~$17/month and needs a higher Lambda limit than this account has.
        events.Rule(self, "KeepValidatorWarm", description="InfraPilot: keep the validator Lambda warm",
                    schedule=events.Schedule.rate(Duration.minutes(5)),
                    targets=[targets.LambdaFunction(validator, event=events.RuleTargetInput.from_object(
                        {"warm": True}), retry_attempts=0)])

        # API requests stay short; a separate worker handles classification, RAG and validation.
        code = chat_code()  # API, chat worker and sandbox ops share one bundle
        workflow = DeployWorkflow(self, "Sandbox", code=code, requests=requests, artifacts=artifacts,
                                  sessions=sessions)

        chat_environment = {
            "SESSIONS_TABLE": sessions.table_name,
            "OPENAI_KEY_PARAM": OPENAI_KEY_PARAM,
            "INFRAPILOT_BACKEND": "kb",
            "INFRAPILOT_KB_ID": knowledge_base_id,
            "INFRAPILOT_DATA_DIR": "/var/task/data",
            "INFRAPILOT_ANSWER_MODEL": "gpt-5.4-mini",
            "INFRAPILOT_RERANK_MODEL": "none",  # reranking costs per query; off (decision 003)
            # Keep individual model calls bounded; the background worker may retry once.
            "INFRAPILOT_LLM_TIMEOUT": "12",
            "INFRAPILOT_LLM_RETRIES": "1",
            "ARTIFACTS_BUCKET": artifacts.bucket_name,
            "INFRAPILOT_VALIDATOR_FUNCTION": validator.function_name,
            "REQUESTS_TABLE": requests.table_name,
            "SANDBOX_BOUNDARY_ARN": boundary_arn(self),
            "DEPLOY_STATE_MACHINE": workflow.deploy.state_machine_arn,
            "TEARDOWN_STATE_MACHINE": workflow.teardown.state_machine_arn,
            "GITHUB_TOKEN_PARAM": GITHUB_TOKEN_PARAM,
            "GITHUB_SAMPLE_REPO": GITHUB_SAMPLE_REPO,
            **GITHUB_APP,
            "GITHUB_APP_KEY_PARAM": GITHUB_APP_KEY_PARAM,
            "GITHUB_APP_SECRET_PARAM": GITHUB_APP_SECRET_PARAM,
            "POWERTOOLS_SERVICE_NAME": "infrapilot-chat",
        }
        chat_fn = lambda_.Function(
            self, "ChatFunction",
            description="InfraPilot chat API: sessions, background message jobs, deploy requests and history.",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="infrapilot_api.lambda_handler.lambda_handler",
            code=code,
            memory_size=512,
            timeout=Duration.seconds(29),
            environment=chat_environment,
            log_group=logs.LogGroup(self, "ChatLogs", retention=logs.RetentionDays.TWO_WEEKS,
                                    removal_policy=RemovalPolicy.DESTROY),
        )
        worker = lambda_.Function(
            self, "ChatWorker",
            description="InfraPilot background chat: intent, cited answers and validated generated files.",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="infrapilot_api.message_jobs.handler",
            code=code,
            memory_size=512,
            timeout=Duration.minutes(3),
            environment=chat_environment,
            log_group=logs.LogGroup(self, "WorkerLogs", retention=logs.RetentionDays.TWO_WEEKS,
                                    removal_policy=RemovalPolicy.DESTROY),
        )
        # The chat queue (the Assignment 1 pattern): the API puts each message on it and the worker
        # reads it. At most 3 workers run at once, so a burst waits in the queue instead of using up
        # the account's 10 concurrent Lambdas. A message that fails twice goes to the dead-letter queue.
        dead_letters = sqs.Queue(self, "ChatDeadLetters", retention_period=Duration.days(14),
                                 encryption=sqs.QueueEncryption.SQS_MANAGED, enforce_ssl=True)
        chat_queue = sqs.Queue(
            self, "ChatQueue",
            visibility_timeout=Duration.minutes(4),  # longer than the worker's 3-minute timeout
            retention_period=Duration.hours(1),  # a job older than 10 minutes is dropped anyway
            encryption=sqs.QueueEncryption.SQS_MANAGED, enforce_ssl=True,
            dead_letter_queue=sqs.DeadLetterQueue(queue=dead_letters, max_receive_count=2))
        worker.add_event_source(event_sources.SqsEventSource(chat_queue, batch_size=1, max_concurrency=3))
        chat_queue.grant_send_messages(chat_fn)
        chat_fn.add_environment("INFRAPILOT_CHAT_QUEUE", chat_queue.queue_url)
        # DeleteItem: the one-time GitHub state value is used up, and "Disconnect" (connections.py).
        sessions.grant(chat_fn, "dynamodb:PutItem", "dynamodb:Query", "dynamodb:UpdateItem",
                       "dynamodb:BatchWriteItem", "dynamodb:GetItem", "dynamodb:DeleteItem")
        artifacts.grant_read(chat_fn, "plans/*")
        artifacts.grant_read(chat_fn, "message-jobs/*")
        artifacts.grant_put(chat_fn, "requests/*")  # the bundle each deploy was made from
        # Signs the browser's upload link for a user's site zip, then checks the zip (decision 006).
        artifacts.grant_put(chat_fn, "uploads/*")
        artifacts.grant_read(chat_fn, "uploads/*")
        workflow.deploy.grant_start_execution(chat_fn)
        workflow.account.grant_start_execution(chat_fn)  # previews, deploys and deletes in users' accounts
        chat_fn.add_environment("ACCOUNT_STATE_MACHINE", workflow.account.state_machine_arn)
        workflow.teardown.grant_start_execution(chat_fn)
        chat_fn.add_to_role_policy(iam.PolicyStatement(  # the live log
            actions=["cloudformation:DescribeStackEvents"],
            resources=[f"arn:{self.partition}:cloudformation:{self.region}:{self.account}:stack/ip-sbx-*/*"]))
        # Transactions (approving takes the user's lock) are checked as their PutItem/UpdateItem.
        requests.grant(chat_fn, "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
                       "dynamodb:DeleteItem", "dynamodb:Query")
        sessions.grant(worker, "dynamodb:PutItem", "dynamodb:Query", "dynamodb:UpdateItem",
                       "dynamodb:BatchWriteItem", "dynamodb:GetItem")  # GetItem: the user's GitHub connection
        artifacts.grant_put(worker, "plans/*")
        artifacts.grant_put(worker, "message-jobs/*")
        # The existing "delete my sandbox" chat flow now runs in the worker.
        requests.grant(worker, "dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:Query")
        workflow.teardown.grant_start_execution(worker)
        validator.grant_invoke(worker)
        worker.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"],
            resources=[self.format_arn(service="ssm", resource="parameter", resource_name=name.lstrip("/"))
                       # the app key: the chat reads users' private repos they installed the app on
                       for name in (OPENAI_KEY_PARAM, GITHUB_APP_KEY_PARAM)]))
        worker.add_to_role_policy(iam.PolicyStatement(actions=["bedrock:Retrieve"],
                                                       resources=[knowledge_base_arn]))

        chat_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"],
            resources=[self.format_arn(service="ssm", resource="parameter", resource_name=name.lstrip("/"))
                       for name in (GITHUB_TOKEN_PARAM, GITHUB_APP_KEY_PARAM, GITHUB_APP_SECRET_PARAM)]))

        # Connecting a user's AWS account (customer_access.py): the template they run there, in a
        # bucket where only onboarding/ is public (CloudFormation's quick-create link needs an S3 URL).
        public = s3.Bucket(
            self, "PublicFiles",
            block_public_access=s3.BlockPublicAccess(block_public_acls=True, ignore_public_acls=True,
                                                     block_public_policy=False, restrict_public_buckets=False),
            enforce_ssl=True, removal_policy=RemovalPolicy.DESTROY, auto_delete_objects=True)
        public.add_to_resource_policy(iam.PolicyStatement(
            actions=["s3:GetObject"], principals=[iam.AnyPrincipal()],
            resources=[public.arn_for_objects("onboarding/*")]))
        s3deploy.BucketDeployment(
            self, "AccessTemplate", destination_bucket=public, prune=False,
            sources=[s3deploy.Source.json_data(TEMPLATE_KEY, customer_access_template(self.account))])
        chat_fn.add_environment(
            "ACCESS_TEMPLATE_URL", f"https://{public.bucket_name}.s3.amazonaws.com/{TEMPLATE_KEY}")
        # Only the InfraPilotAccess role in a user's account, and only with their external ID (their trust policy).
        chat_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["sts:AssumeRole"], resources=[f"arn:{self.partition}:iam::*:role/{ACCESS_ROLE}"]))

        # API: Cognito checks the token before the Lambda runs; /health stays open.
        api = apigw.HttpApi(
            self, "Api",
            cors_preflight=apigw.CorsPreflightOptions(
                allow_origins=[site_url, LOCAL_DEV],
                allow_methods=[apigw.CorsHttpMethod.GET, apigw.CorsHttpMethod.POST,
                               apigw.CorsHttpMethod.DELETE, apigw.CorsHttpMethod.OPTIONS],
                allow_headers=["Authorization", "Content-Type"],
                max_age=Duration.hours(1),
            ),
        )
        # Throttle the whole API so a runaway client can't run up Lambda and DynamoDB costs.
        stage = api.default_stage.node.default_child
        stage.default_route_settings = apigw.CfnStage.RouteSettingsProperty(
            throttling_burst_limit=20, throttling_rate_limit=10)

        integration = integrations.HttpLambdaIntegration("Chat", chat_fn)
        cognito_auth = authorizers.HttpUserPoolAuthorizer("Cognito", users, user_pool_clients=[client])
        api.add_routes(path="/health", methods=[apigw.HttpMethod.GET], integration=integration)
        for path, method in [("/sessions", apigw.HttpMethod.POST),
                             ("/sessions/{session_id}", apigw.HttpMethod.GET),
                             ("/sessions/{session_id}/messages", apigw.HttpMethod.POST),
                             ("/sessions/{session_id}/jobs/{job_id}", apigw.HttpMethod.GET),
                             ("/requests", apigw.HttpMethod.POST),
                             ("/requests", apigw.HttpMethod.GET),
                             ("/requests/{request_id}", apigw.HttpMethod.GET),
                             ("/requests/{request_id}/approve", apigw.HttpMethod.POST),
                             ("/requests/{request_id}/reject", apigw.HttpMethod.POST),
                             ("/requests/{request_id}/upload", apigw.HttpMethod.POST),
                             ("/requests/{request_id}/upload/check", apigw.HttpMethod.POST),
                             ("/requests/{request_id}/teardown", apigw.HttpMethod.POST),
                             ("/requests/{request_id}/actions/upload", apigw.HttpMethod.POST),
                             ("/requests/{request_id}/actions/upload/check", apigw.HttpMethod.POST),
                             ("/requests/{request_id}/actions/message", apigw.HttpMethod.POST),
                             ("/requests/{request_id}/logs", apigw.HttpMethod.GET),
                             ("/pull-requests", apigw.HttpMethod.POST),
                             ("/connections", apigw.HttpMethod.GET),
                             ("/connections/github/start", apigw.HttpMethod.POST),
                             ("/connections/github", apigw.HttpMethod.POST),
                             ("/connections/github/repos", apigw.HttpMethod.GET),
                             ("/connections/aws/start", apigw.HttpMethod.POST),
                             ("/connections/aws", apigw.HttpMethod.POST),
                             ("/connections/{kind}", apigw.HttpMethod.DELETE)]:
            api.add_routes(path=path, methods=[method], integration=integration, authorizer=cognito_auth)

        # Slack (api slack.py): "@infrapilot" in a channel. Slack can't send a Cognito token, so this
        # route has no authorizer; the Lambda checks Slack's signature (signing secret) on every call.
        # The API function reads both secrets; the worker only needs the bot token to post replies.
        if self.node.try_get_context("slack") in (True, "true"):
            for fn, names in ((chat_fn, (SLACK_SIGNING_SECRET_PARAM, SLACK_BOT_TOKEN_PARAM)),
                              (worker, (SLACK_BOT_TOKEN_PARAM,))):
                fn.add_environment("SLACK_SIGNING_SECRET_PARAM", SLACK_SIGNING_SECRET_PARAM)
                fn.add_environment("SLACK_BOT_TOKEN_PARAM", SLACK_BOT_TOKEN_PARAM)
                fn.add_environment("INFRAPILOT_SITE_URL", site_url)
                fn.add_to_role_policy(iam.PolicyStatement(
                    actions=["ssm:GetParameter"],
                    resources=[self.format_arn(service="ssm", resource="parameter", resource_name=n.lstrip("/"))
                               for n in names]))
            api.add_routes(path="/slack/events", methods=[apigw.HttpMethod.POST], integration=integration)

        # Alarms, email alerts, a monthly budget and a dashboard (monitoring.py). The chat alarms
        # watch both the API function and the background worker.
        # Emails to users when their request is deployed, fails, is ready to review, is deleted or
        # ends within the hour (api notifier.py; TA feedback: tell users, not just the team). The
        # notifier reads the requests table's stream, so nothing in the deploy flow changes or waits.
        notifier = None
        if notify_from:
            ses.EmailIdentity(self, "NotifySender", identity=ses.Identity.email(notify_from))
            notifier = lambda_.Function(
                self, "NotifierFunction",
                description="InfraPilot notifier: emails users when their deploy request changes.",
                runtime=lambda_.Runtime.PYTHON_3_12,
                architecture=lambda_.Architecture.ARM_64,
                handler="infrapilot_api.notifier.handler",
                code=code,
                memory_size=256,
                timeout=Duration.seconds(30),
                environment={"USER_POOL_ID": users.user_pool_id, "NOTIFY_FROM": notify_from,
                             "INFRAPILOT_SITE_URL": site_url, "POWERTOOLS_SERVICE_NAME": "infrapilot-notifier"},
                log_group=logs.LogGroup(self, "NotifierLogs", retention=logs.RetentionDays.TWO_WEEKS,
                                        removal_policy=RemovalPolicy.DESTROY),
            )
            # One change at a time, so a failed email retries only that change (twice), never the others.
            notifier.add_event_source(event_sources.DynamoEventSource(
                requests, starting_position=lambda_.StartingPosition.LATEST, batch_size=1, retry_attempts=2,
                filters=[lambda_.FilterCriteria.filter({"eventName": lambda_.FilterRule.is_equal("MODIFY")})]))
            users.grant(notifier, "cognito-idp:ListUsers")  # the request owner's email
            # The sender, and (while SES is in its sandbox) the verified recipients in this account.
            notifier.add_to_role_policy(iam.PolicyStatement(
                actions=["ses:SendEmail"],
                resources=[self.format_arn(service="ses", resource="identity", resource_name="*")]))

        Monitoring(self, "Monitoring", chat_fn=chat_fn, worker=worker, dead_letters=dead_letters, notifier=notifier,
                   validator=validator, ops=workflow.ops,
                   janitor=workflow.janitor, deploy=workflow.deploy, teardown=workflow.teardown, api=api)

        # The frontend reads these at startup, so nobody copies IDs into a .env file to deploy.
        config = {
            "region": self.region,
            "userPoolId": users.user_pool_id,
            "clientId": client.user_pool_client_id,
            "domain": domain.base_url(),
            "apiUrl": api.api_endpoint,
            # Set here so a local env file baked into the build can't send sign-in back to localhost.
            "redirectUrl": f"{site_url}/",
            "signOutUrl": f"{site_url}/",
        }
        if dist.is_dir():
            s3deploy.BucketDeployment(
                self, "DeploySite",
                destination_bucket=site_bucket,
                sources=[s3deploy.Source.asset(str(dist)), s3deploy.Source.json_data("config.json", config)],
                distribution=site,
                distribution_paths=["/*"],
            )
        else:
            Annotations.of(self).add_warning(
                f"{dist} not found, so the website files won't be uploaded. "
                "Run `npm run build` in frontend/ first.")

        describe_cdk_helpers(self, "the website and artifacts buckets")

        CfnOutput(self, "SiteUrl", value=site_url)
        CfnOutput(self, "ApiUrl", value=api.api_endpoint)
        CfnOutput(self, "UserPoolId", value=users.user_pool_id)
        CfnOutput(self, "UserPoolClientId", value=client.user_pool_client_id)
        CfnOutput(self, "CognitoDomain", value=domain.base_url())
        CfnOutput(self, "SessionsTable", value=sessions.table_name)
        CfnOutput(self, "RequestsTable", value=requests.table_name)
        CfnOutput(self, "ArtifactsBucketName", value=artifacts.bucket_name)
        CfnOutput(self, "ValidatorFunctionName", value=validator.function_name)
