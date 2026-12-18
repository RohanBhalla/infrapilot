"""The template a user runs in *their own* AWS account to connect it to InfraPilot (TA feedback
step 3). It's a CloudFormation stack they create with one click (a quick-create link with their
external ID filled in), and delete to disconnect.

It makes three things, all fixed names so InfraPilot can find them:

- **InfraPilotAccess**: the role InfraPilot assumes. Only our AWS account can assume it, and only
  with the user's own external ID (so nobody else using InfraPilot can point us at this account).
  It can only create, preview, run and delete `infrapilot-*` CloudFormation stacks (always through
  the deploy role below), put files in `infrapilot-*` buckets, send to `infrapilot-*` queues and
  start `infrapilot-*` CodeBuild builds (a site built from its repo, decision 008) and read status.
  It can't touch anything else in the account.
- **InfraPilotDeploy**: what CloudFormation itself uses for those stacks. It can create the
  resource types InfraPilot generates (S3, SQS, OpenSearch, Lambda, CloudFront, API Gateway, ECR,
  ECS with a small VPC, logs, alarms, and a CodeBuild project that builds a site from its repo),
  with `infrapilot-*` names where the service has names.
- **InfraPilotBoundary**: the most any role made by an `infrapilot-*` stack can do; every such role
  must carry it.

Same shape as our own sandbox limits (sandbox_stack.py), with `infrapilot-` instead of `ip-sbx-`.
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import CfnOutput, CfnParameter, Stack, aws_iam as iam
from constructs import Construct

PREFIX = "infrapilot-"
ACCESS_ROLE = "InfraPilotAccess"
DEPLOY_ROLE = "InfraPilotDeploy"
BOUNDARY = "InfraPilotBoundary"
STACK_NAME = "InfraPilotAccess"  # what the quick-create link names the stack
TEMPLATE_KEY = "onboarding/infrapilot-access.json"
# Bump when the template changes, so users can tell whether their stack needs an update.
# 2: running an approved change set no longer requires the role condition AWS doesn't support there.
# 3: builds a static site from its repo with CodeBuild in this account (decision 008).
TEMPLATE_VERSION = "3"


class CustomerAccessStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, infrapilot_account: str, **kwargs) -> None:
        # No CDK bootstrap in the user's account: a plain template, nothing else.
        super().__init__(scope, construct_id, synthesizer=cdk.BootstraplessSynthesizer(), **kwargs)
        a, r, p = self.account, self.region, self.partition  # the user's account, as tokens
        name = f"{PREFIX}*"

        external_id = CfnParameter(
            self, "ExternalId", type="String", no_echo=True, min_length=16, max_length=128,
            description="Your InfraPilot external ID (filled in by the link on InfraPilot's Setup page)")

        boundary = iam.ManagedPolicy(
            self, "Boundary", managed_policy_name=BOUNDARY,
            description="InfraPilot: the most any role created by an infrapilot-* stack can do",
            statements=[
                iam.PolicyStatement(actions=["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
                                    resources=[f"arn:{p}:logs:{r}:{a}:log-group:{name}",
                                               f"arn:{p}:logs:{r}:{a}:log-group:/aws/lambda/{name}"]),
                iam.PolicyStatement(actions=["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject", "s3:DeleteObject",
                                             "s3:ListBucket", "s3:GetBucketAcl", "s3:GetBucketLocation"],
                                    resources=[f"arn:{p}:s3:::{name}", f"arn:{p}:s3:::{name}/*"]),
                # A site's build clears its CloudFront cache after uploading.
                iam.PolicyStatement(actions=["cloudfront:CreateInvalidation"],
                                    resources=[f"arn:{p}:cloudfront::{a}:distribution/*"]),
                iam.PolicyStatement(actions=["sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage",
                                             "sqs:GetQueueAttributes"],
                                    resources=[f"arn:{p}:sqs:{r}:{a}:{name}"]),
                iam.PolicyStatement(actions=["es:ESHttpGet", "es:ESHttpPost", "es:ESHttpPut", "es:ESHttpHead"],
                                    resources=[f"arn:{p}:es:{r}:{a}:domain/{name}"]),
                iam.PolicyStatement(actions=["lambda:InvokeFunction"],
                                    resources=[f"arn:{p}:lambda:{r}:{a}:function:{name}"]),
                iam.PolicyStatement(actions=["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer",
                                             "ecr:BatchCheckLayerAvailability"],
                                    resources=[f"arn:{p}:ecr:{r}:{a}:repository/{name}"]),
                iam.PolicyStatement(actions=["ecr:GetAuthorizationToken"], resources=["*"]),
            ])
        boundary_set = {"StringEquals": {"iam:PermissionsBoundary": boundary.managed_policy_arn}}
        roles = f"arn:{p}:iam::{a}:role/{name}"

        deploy = iam.Role(
            self, "DeployRole", role_name=DEPLOY_ROLE,
            description="InfraPilot: CloudFormation creates and deletes infrapilot-* stacks as this role",
            assumed_by=iam.ServicePrincipal("cloudformation.amazonaws.com",
                                            conditions={"StringEquals": {"aws:SourceAccount": a}}))
        deploy.add_managed_policy(iam.ManagedPolicy(self, "DeployPolicy", statements=[
            # Roles: only infrapilot-* ones, and only while they carry the boundary.
            iam.PolicyStatement(actions=["iam:CreateRole", "iam:PutRolePolicy", "iam:AttachRolePolicy",
                                         "iam:DetachRolePolicy", "iam:DeleteRolePolicy", "iam:UpdateAssumeRolePolicy",
                                         "iam:PutRolePermissionsBoundary"],
                                resources=[roles], conditions=boundary_set),
            iam.PolicyStatement(actions=["iam:GetRole", "iam:GetRolePolicy", "iam:ListRolePolicies",
                                         "iam:ListAttachedRolePolicies", "iam:ListRoleTags", "iam:TagRole",
                                         "iam:UntagRole", "iam:DeleteRole"], resources=[roles]),
            iam.PolicyStatement(actions=["iam:PassRole"], resources=[roles], conditions={"StringEquals": {
                "iam:PassedToService": ["lambda.amazonaws.com", "scheduler.amazonaws.com",
                                        "ecs-tasks.amazonaws.com", "codebuild.amazonaws.com"]}}),
            # First OpenSearch domain or ECS cluster in an account needs AWS's own role for it.
            iam.PolicyStatement(actions=["iam:CreateServiceLinkedRole"], resources=["*"], conditions={
                "StringEquals": {"iam:AWSServiceName": ["opensearchservice.amazonaws.com", "ecs.amazonaws.com"]}}),
            # Named resources: infrapilot-* only.
            iam.PolicyStatement(actions=["s3:*"], resources=[f"arn:{p}:s3:::{name}", f"arn:{p}:s3:::{name}/*"]),
            iam.PolicyStatement(actions=["sqs:*"], resources=[f"arn:{p}:sqs:{r}:{a}:{name}"]),
            iam.PolicyStatement(actions=["es:*"], resources=[f"arn:{p}:es:{r}:{a}:domain/{name}"]),
            iam.PolicyStatement(actions=["lambda:*"], resources=[f"arn:{p}:lambda:{r}:{a}:function:{name}"]),
            iam.PolicyStatement(actions=["logs:*"], resources=[f"arn:{p}:logs:{r}:{a}:log-group:{name}",
                                                               f"arn:{p}:logs:{r}:{a}:log-group:/aws/lambda/{name}"]),
            iam.PolicyStatement(actions=["logs:DescribeLogGroups"], resources=["*"]),
            iam.PolicyStatement(actions=["cloudwatch:PutMetricAlarm", "cloudwatch:DeleteAlarms",
                                         "cloudwatch:DescribeAlarms", "cloudwatch:TagResource",
                                         "cloudwatch:UntagResource", "cloudwatch:ListTagsForResource"],
                                resources=[f"arn:{p}:cloudwatch:{r}:{a}:alarm:{name}"]),
            iam.PolicyStatement(actions=["scheduler:*"], resources=[f"arn:{p}:scheduler:{r}:{a}:schedule/default/{name}"]),
            iam.PolicyStatement(actions=["ecr:*"], resources=[f"arn:{p}:ecr:{r}:{a}:repository/{name}"]),
            iam.PolicyStatement(actions=["codebuild:CreateProject", "codebuild:UpdateProject", "codebuild:DeleteProject",
                                         "codebuild:BatchGetProjects"],
                                resources=[f"arn:{p}:codebuild:{r}:{a}:project/{name}"]),
            iam.PolicyStatement(actions=["ecs:*"], resources=[f"arn:{p}:ecs:{r}:{a}:cluster/{name}",
                                                              f"arn:{p}:ecs:{r}:{a}:service/{name}/*",
                                                              f"arn:{p}:ecs:{r}:{a}:task-definition/{name}:*"]),
            # These have no names to limit by. CloudFormation only uses this role for infrapilot-*
            # stacks, and only changes what those stacks contain.
            iam.PolicyStatement(actions=["ecs:RegisterTaskDefinition", "ecs:DeregisterTaskDefinition",
                                         "ecs:DescribeTaskDefinition", "ecs:DescribeClusters", "ecs:DescribeServices",
                                         "ecs:ListTaskDefinitions", "es:DescribeDomains", "es:ListDomainNames",
                                         "es:ListVersions", "sqs:ListQueues", "cloudwatch:DescribeAlarms"],
                                resources=["*"]),
            iam.PolicyStatement(actions=[
                "ec2:CreateVpc", "ec2:DeleteVpc", "ec2:ModifyVpcAttribute", "ec2:DescribeVpcs",
                "ec2:DescribeVpcAttribute", "ec2:CreateInternetGateway", "ec2:DeleteInternetGateway",
                "ec2:AttachInternetGateway", "ec2:DetachInternetGateway", "ec2:DescribeInternetGateways",
                "ec2:CreateRouteTable", "ec2:DeleteRouteTable", "ec2:DescribeRouteTables", "ec2:CreateRoute",
                "ec2:DeleteRoute", "ec2:ReplaceRoute", "ec2:AssociateRouteTable", "ec2:DisassociateRouteTable",
                "ec2:CreateSubnet", "ec2:DeleteSubnet", "ec2:ModifySubnetAttribute", "ec2:DescribeSubnets",
                "ec2:CreateSecurityGroup", "ec2:DeleteSecurityGroup", "ec2:DescribeSecurityGroups",
                "ec2:DescribeSecurityGroupRules", "ec2:AuthorizeSecurityGroupIngress",
                "ec2:AuthorizeSecurityGroupEgress", "ec2:RevokeSecurityGroupIngress",
                "ec2:RevokeSecurityGroupEgress", "ec2:CreateTags", "ec2:DeleteTags",
                "ec2:DescribeAvailabilityZones", "ec2:DescribeAccountAttributes", "ec2:DescribeNetworkInterfaces"],
                resources=["*"]),
            iam.PolicyStatement(
                actions=["cloudfront:*Distribution*", "cloudfront:*OriginAccessControl*", "cloudfront:TagResource",
                         "cloudfront:UntagResource", "cloudfront:ListTagsForResource"],
                resources=[f"arn:{p}:cloudfront::{a}:distribution/*", f"arn:{p}:cloudfront::{a}:origin-access-control/*"]),
            iam.PolicyStatement(
                actions=["apigateway:GET", "apigateway:POST", "apigateway:PUT", "apigateway:PATCH",
                         "apigateway:DELETE"],  # tags go through these too
                resources=[f"arn:{p}:apigateway:{r}::/apis", f"arn:{p}:apigateway:{r}::/apis/*",
                           f"arn:{p}:apigateway:{r}::/tags/*"]),
            # OpenSearch's encryption at rest uses the account's AWS-managed key.
            iam.PolicyStatement(actions=["kms:DescribeKey", "kms:CreateGrant", "kms:ListGrants"], resources=["*"],
                                conditions={"StringLike": {"kms:ViaService": f"es.{r}.amazonaws.com"}}),
        ]))

        stacks = [f"arn:{p}:cloudformation:{r}:{a}:stack/{name}/*"]
        uses_deploy_role = {"StringEquals": {"cloudformation:RoleArn": deploy.role_arn}}
        access = iam.Role(
            self, "AccessRole", role_name=ACCESS_ROLE,
            description="InfraPilot: assumed by InfraPilot (with your external ID) to manage infrapilot-* stacks",
            max_session_duration=cdk.Duration.hours(1),
            assumed_by=iam.AccountPrincipal(infrapilot_account).with_conditions(
                {"StringEquals": {"sts:ExternalId": external_id.value_as_string}}))
        access.add_managed_policy(iam.ManagedPolicy(self, "AccessPolicy", statements=[
            # Changes happen only as change sets on infrapilot-* stacks, run by the deploy role. Running
            # an approved change set has no role to check (AWS doesn't offer that condition there); the
            # change set itself was made with the deploy role.
            iam.PolicyStatement(actions=["cloudformation:CreateChangeSet", "cloudformation:DeleteStack"],
                                resources=stacks, conditions=uses_deploy_role),
            iam.PolicyStatement(actions=["cloudformation:ExecuteChangeSet",
                                         "cloudformation:DescribeChangeSet", "cloudformation:DeleteChangeSet",
                                         "cloudformation:DescribeStacks", "cloudformation:DescribeStackEvents",
                                         "cloudformation:DescribeStackResource", "cloudformation:DescribeStackResources",
                                         "cloudformation:ListStackResources", "cloudformation:GetTemplate"],
                                resources=stacks),
            iam.PolicyStatement(actions=["cloudformation:ListStacks", "cloudformation:ValidateTemplate"],
                                resources=["*"]),
            iam.PolicyStatement(actions=["iam:PassRole"], resources=[deploy.role_arn],
                                conditions={"StringEquals": {"iam:PassedToService": "cloudformation.amazonaws.com"}}),
            # Actions: put files in a bucket (and a site's files), empty a bucket before deleting it.
            iam.PolicyStatement(actions=["s3:PutObject", "s3:GetObject", "s3:DeleteObject", "s3:ListBucket",
                                         "s3:ListBucketVersions", "s3:DeleteObjectVersion"],
                                resources=[f"arn:{p}:s3:::{name}", f"arn:{p}:s3:::{name}/*"]),
            iam.PolicyStatement(actions=["sqs:SendMessage", "sqs:GetQueueAttributes", "sqs:GetQueueUrl"],
                                resources=[f"arn:{p}:sqs:{r}:{a}:{name}"]),
            iam.PolicyStatement(actions=["cloudfront:CreateInvalidation"],
                                resources=[f"arn:{p}:cloudfront::{a}:distribution/*"]),
            # A site built from its repo: start its build and read how it went (decision 008).
            iam.PolicyStatement(actions=["codebuild:StartBuild", "codebuild:BatchGetBuilds",
                                         "codebuild:BatchGetProjects"],
                                resources=[f"arn:{p}:codebuild:{r}:{a}:project/{name}"]),
            # Status: where a container is running.
            iam.PolicyStatement(actions=["ecs:ListTasks", "ecs:DescribeTasks", "ec2:DescribeNetworkInterfaces"],
                                resources=["*"]),
        ]))

        CfnOutput(self, "RoleArn", value=access.role_arn,
                  description="Paste this into InfraPilot's Setup page to finish connecting")
        CfnOutput(self, "Version", value=TEMPLATE_VERSION, description="InfraPilot access template version")


def customer_access_template(infrapilot_account: str) -> dict:
    """The template as a dict, synthesized in its own CDK app (it isn't deployed by us)."""
    app = cdk.App()
    stack = CustomerAccessStack(app, STACK_NAME, infrapilot_account=infrapilot_account,
                                description="InfraPilot access: lets InfraPilot manage infrapilot-* stacks "
                                            "in this account after you approve each change")
    return app.synth().get_stack_by_name(stack.stack_name).template
