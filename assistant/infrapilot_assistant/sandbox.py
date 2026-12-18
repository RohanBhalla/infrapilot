"""Sandbox bundles (plan C13, decision 004): turn a validated plan into what the request workflow
deploys as the stack `ip-sbx-<request id>` in the team account.

`prepare` does three things to the plan's CloudFormation template, and refuses plans it can't
deploy safely:
- every IAM role gets the sandbox permissions boundary (the stack's service role can't create a
  role without it);
- the one bucket our generators name themselves (the Lambda upload bucket) is renamed into the
  `ip-sbx-` prefix, so every bucket, function, role and log group starts with the stack name;
- every resource type must be on the allowlist, which matches the service role's permissions.

A container plan with an ECS service also gets a build (step 7.4): the plan's Dockerfile and
.dockerignore around one of the team's sample apps (`samples.py`), never the user's code. Two
lines of the Dockerfile change for that: the start command runs the sample, and `PORT` tells it
the port the plan exposes.
"""

from __future__ import annotations

import json
import re

import yaml
from pydantic import BaseModel, Field

from . import samples, site_build
from .generators import lambda_function
from .plan import Plan, SiteSource

STACK_PREFIX = "ip-sbx-"
ACCOUNT_PREFIX = "infrapilot-"  # stacks in a user's own account (customer_access.py)
REQUEST_ID = re.compile(r"[a-z0-9]{10}")
MAX_TEMPLATE_BYTES = 51_200  # CloudFormation's limit for a template sent in the request body

# What the sandbox service role can create (infra/infrapilot_infra/sandbox_stack.py).
RESOURCE_TYPES = {
    "AWS::ApiGatewayV2::Api",
    "AWS::CloudFront::Distribution",
    "AWS::CloudFront::OriginAccessControl",
    "AWS::EC2::InternetGateway",
    "AWS::EC2::Route",
    "AWS::EC2::RouteTable",
    "AWS::EC2::SecurityGroup",
    "AWS::EC2::Subnet",
    "AWS::EC2::SubnetRouteTableAssociation",
    "AWS::EC2::VPC",
    "AWS::EC2::VPCGatewayAttachment",
    "AWS::ECR::Repository",
    "AWS::ECS::Cluster",
    "AWS::ECS::Service",
    "AWS::ECS::TaskDefinition",
    "AWS::IAM::Role",
    "AWS::Lambda::Function",
    "AWS::Lambda::Permission",
    "AWS::Lambda::Url",
    "AWS::Logs::LogGroup",
    "AWS::S3::Bucket",
    "AWS::S3::BucketPolicy",
    "AWS::Scheduler::Schedule",
}

# What InfraPilotDeploy can create in a user's own account (infra/infrapilot_infra/customer_access.py).
# Running a container needs its image pushed to the user's ECR first (by the generated workflow), so
# an ECS service isn't deployed from here; the repository is.
ACCOUNT_RESOURCE_TYPES = (RESOURCE_TYPES - {"AWS::ECS::Service"}) | {
    "AWS::SQS::Queue",
    "AWS::SQS::QueuePolicy",
    "AWS::OpenSearchService::Domain",
    "AWS::CloudWatch::Alarm",
    "AWS::CodeBuild::Project",  # builds a static site from the user's repo (site_build.py)
}

ACCOUNT_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Deployed by InfraPilot</title></head>
<body style="font-family: system-ui, sans-serif; max-width: 40rem; margin: 4rem auto; padding: 0 1rem">
<h1>Your site is live</h1>
<p>InfraPilot created this S3 + CloudFront site in your AWS account. Replace this page with your
own build: upload it from InfraPilot, or push to your repo and let the generated workflow do it.</p>
</body>
</html>
"""

BUILDING_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="30"><title>Building your site</title></head>
<body style="font-family: system-ui, sans-serif; max-width: 40rem; margin: 4rem auto; padding: 0 1rem">
<h1>Your site is being built</h1>
<p>InfraPilot is building your site from its repo in your AWS account. It usually takes 2 to 4 minutes;
this page reloads by itself.</p>
</body>
</html>
"""

SAMPLE_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Deployed by InfraPilot</title></head>
<body style="font-family: system-ui, sans-serif; max-width: 40rem; margin: 4rem auto; padding: 0 1rem">
<h1>Your site is live</h1>
<p>InfraPilot deployed this S3 + CloudFront site as a sandbox. It is deleted automatically after
4 hours. Use the generated workflow to upload your own build to a stack in your account.</p>
</body>
</html>
"""


class NotDeployable(ValueError):
    """The plan can't run in the sandbox; the message says why, in words for the user."""


class Bundle(BaseModel):
    request_id: str
    stack_name: str
    template: dict
    parameters: dict[str, str] = Field(default_factory=dict)
    # Files uploaded after the stack is created, to the bucket named by the `upload_to` output.
    uploads: dict[str, str] = Field(default_factory=dict)
    upload_to: str | None = None
    # The user's own site (decision 006): a checked zip in the artifacts bucket, copied to the
    # `upload_to` bucket instead of `uploads`.
    site_zip: str | None = None
    # A container plan with an ECS service: the image's build context (path -> text), built by
    # CodeBuild and pushed to the stack's repository before the service is started.
    build_files: dict[str, str] = Field(default_factory=dict)
    app_port: int | None = None
    # A static site built from the user's repo in their own account (decision 008): the repo and how
    # to build it, and the repo snapshot in the artifacts bucket that goes to the stack's SourceBucket.
    site_build: SiteSource | None = None
    source_zip: str | None = None

    def template_body(self) -> str:
        return json.dumps(self.template, separators=(",", ":"))


class _CfnLoader(yaml.SafeLoader):
    """Reads CloudFormation short-form tags (!Ref, !Sub, ...) as their JSON form."""


def _tag(loader, suffix, node):
    name = suffix if suffix in ("Ref", "Condition") else f"Fn::{suffix}"
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
        return {name: value.split(".", 1) if suffix == "GetAtt" else value}
    if isinstance(node, yaml.MappingNode):
        return {name: loader.construct_mapping(node, deep=True)}
    return {name: loader.construct_sequence(node, deep=True)}


_CfnLoader.add_multi_constructor("!", _tag)


def stack_name(request_id: str, target: str = "sandbox") -> str:
    if not REQUEST_ID.fullmatch(request_id):
        raise ValueError(f"bad request id {request_id!r}")
    return (ACCOUNT_PREFIX if target == "account" else STACK_PREFIX) + request_id


def _template_file(plan: Plan):
    templates = [f for f in plan.files if f.path.endswith((".yaml", ".yml")) and "AWSTemplateFormatVersion" in f.content]
    if not templates:
        raise NotDeployable("This plan has no AWS template to deploy: it's files for your repo. "
                            "Add them to your repo and they run there.")
    return templates[0]


def _rename_upload_bucket(node, name: str):
    """The Lambda upload bucket is named `uploads-<account>-<id>`; in the sandbox it starts with the
    stack name instead. Its name appears in several !Join lists (bucket, role policy, notification)."""
    if isinstance(node, dict):
        join = node.get("Fn::Join")
        if (isinstance(join, list) and len(join) == 2 and join[0] == "-" and isinstance(join[1], list)
                and join[1] and join[1][0] == lambda_function.UPLOAD_BUCKET_PREFIX):
            join[1][0] = name
        for value in node.values():
            _rename_upload_bucket(value, name)
    elif isinstance(node, list):
        for value in node:
            _rename_upload_bucket(value, name)


EXPOSE = re.compile(r"^EXPOSE (\d+)$", re.M)
START = re.compile(r"^(CMD|ENTRYPOINT) .*$", re.M)


def _container_build(plan: Plan) -> tuple[dict[str, str], int]:
    """The build context for a container sandbox: the plan's Dockerfile around a sample app."""
    language = plan.params.get("language")
    if language not in samples.APPS:
        raise NotDeployable("The sandbox builds Node.js, Python and Go containers. A Java build takes too long "
                            "for a sandbox, so try this one in your own account with the setup steps.")
    files = {f.path: f.content for f in plan.files}
    dockerfile = files.get("Dockerfile", "")
    port, starts = EXPOSE.search(dockerfile), list(START.finditer(dockerfile))
    if not port or not starts:
        raise NotDeployable("The Dockerfile has no port or start command, so the sandbox can't run it.")
    last = starts[-1]
    start = last.group(0) if language not in samples.START else f"CMD {samples.START[language]}"
    dockerfile = (dockerfile[:last.start()]
                  + f"# Sandbox only: run InfraPilot's sample app on the plan's port.\nENV PORT={port.group(1)}\n"
                  + start + dockerfile[last.end():])
    build = {**samples.APPS[language], "Dockerfile": dockerfile}
    if ".dockerignore" in files:
        build[".dockerignore"] = files[".dockerignore"]
    return build, int(port.group(1))


def prepare(plan: Plan, request_id: str, boundary_arn: str, target: str = "sandbox",
            build: bool = False) -> Bundle:
    """The bundle for a plan: a sandbox in the team account, or `target="account"` for the user's own
    account (an `infrapilot-*` stack, through their InfraPilotAccess role). NotDeployable says why not.
    `build`: a static site with a linked repo is built from it in the user's account (decision 008)."""
    account = target == "account"
    name = stack_name(request_id, target)
    where = "your account" if account else "the sandbox"
    if not plan.valid:
        raise NotDeployable("This plan failed a check, so it can't be deployed. Ask me to fix it first.")
    template = yaml.load(_template_file(plan).content, Loader=_CfnLoader)
    resources = template.get("Resources") or {}

    types = {r.get("Type", "?") for r in resources.values()}
    if account and "AWS::ECS::Service" in types:
        raise NotDeployable("Running the container needs its image in your ECR repository first. Push it with the "
                            "generated workflow, or try the whole thing in a sandbox.")
    unsupported = types - (ACCOUNT_RESOURCE_TYPES if account else RESOURCE_TYPES)
    if unsupported:
        services = sorted({t.split("::")[1] if t.count("::") == 2 else t for t in unsupported})
        if account:
            raise NotDeployable(f"InfraPilot can't create {' and '.join(services)} resources in your account yet, "
                                "so deploy this plan with the setup steps.")
        raise NotDeployable("The sandbox can't create " + " and ".join(services) + " resources yet, so this plan "
                            "can only be deployed to your own account with the setup steps.")
    required = [p for p, spec in (template.get("Parameters") or {}).items() if "Default" not in spec]
    if required:
        raise NotDeployable("This plan needs " + ", ".join(required) + " (for example a certificate for a "
                            f"custom domain), which {where} can't provide. Ask for it without that to try it here.")

    building = account and build and plan.intent == "deploy_static_site" and plan.source is not None
    if building:
        site_build.add_build(template, plan.source)
        resources = template["Resources"]

    for resource in resources.values():
        if resource.get("Type") == "AWS::IAM::Role":
            resource.setdefault("Properties", {})["PermissionsBoundary"] = boundary_arn
    _rename_upload_bucket(resources, name)

    bundle = Bundle(request_id=request_id, stack_name=name, template=template)
    if plan.intent == "deploy_static_site":
        bundle.uploads = {"index.html": BUILDING_PAGE if building else ACCOUNT_PAGE if account else SAMPLE_PAGE}
        bundle.upload_to = "BucketName"
        if building:
            bundle.site_build = plan.source
    if "AWS::OpenSearchService::Domain" in types and "DomainName" in (template.get("Parameters") or {}):
        # A domain's name is its ARN, and the deploy role only manages `infrapilot-*` domains: name it
        # after the stack (21 characters, within OpenSearch's 28).
        bundle.parameters["DomainName"] = name
    if not account and "AWS::ECS::Service" in types:
        bundle.build_files, bundle.app_port = _container_build(plan)
    if len(bundle.template_body().encode()) > MAX_TEMPLATE_BYTES:
        raise NotDeployable(f"This template is too large for {where}.")
    return bundle
