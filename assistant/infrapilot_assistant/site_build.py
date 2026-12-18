"""Build a static site from the user's repo in their own AWS account (decision 008).

`add_build` adds four resources to a static-site template that is going to the user's account:

- `SourceBucket`: where InfraPilot puts a snapshot of the repo (deleted after a day);
- `BuildLogs`: the build's log group, named after the stack;
- `BuildRole`: what the build can do: read the snapshot, write the site bucket, clear the CloudFront
  cache, write its logs. `prepare` gives it the InfraPilotBoundary like every role;
- `SiteBuild`: a CodeBuild project that installs, builds and uploads the site.

The build runs the repo's own scripts (`npm run build`), so it runs only in the user's account, the
one their code is going to anyway, and never in ours (decision 006 still holds for the sandbox).
"""

from __future__ import annotations

import yaml

from .plan import SiteSource

IMAGE = "aws/codebuild/amazonlinux-x86_64-standard:5.0"
NODE_VERSIONS = ("18", "20", "22")  # what that image offers
DEFAULT_NODE = "22"
SOURCE_KEY = "source.zip"
INSTALL = {
    "npm": "if [ -f package-lock.json ]; then npm ci; else npm install; fi",
    "yarn": "corepack enable && yarn install",
    "pnpm": "corepack enable && pnpm install --frozen-lockfile",
}
BUILD = {"npm": "npm run build", "yarn": "yarn build", "pnpm": "pnpm run build"}


def node_version(source: SiteSource) -> str:
    return source.node_version if source.node_version in NODE_VERSIONS else DEFAULT_NODE


def buildspec(source: SiteSource) -> str:
    """Install and build in the app's folder, then upload the built folder and clear the cache."""
    src = "$CODEBUILD_SRC_DIR"
    app = f'"{src}/{source.app_dir}"' if source.app_dir else f'"{src}"'
    site = f'"{src}/{source.site_dir}"'  # folder names are checked (static_site.SITE_DIR): no quoting needed
    build = []
    install: dict = {}
    if source.package_manager:
        install = {"runtime-versions": {"nodejs": node_version(source)},
                   "commands": [f"cd {app}", INSTALL[source.package_manager]]}
        build = [f"cd {app}", BUILD[source.package_manager]]
    build += [
        f'test -f {site}/index.html || {{ echo "No index.html in {source.site_dir} after the build"; exit 1; }}',
        f'aws s3 sync {site} "s3://$SITE_BUCKET" --delete',
        'aws cloudfront create-invalidation --distribution-id "$DISTRIBUTION" --paths "/*"',
    ]
    phases = ({"install": install} if install else {}) | {"build": {"commands": build}}
    return yaml.safe_dump({"version": 0.2, "phases": phases}, sort_keys=False, width=200)


def add_build(template: dict, source: SiteSource) -> None:
    """Add the build to a static-site template (one with `SiteBucket` and `Distribution`)."""
    resources = template.setdefault("Resources", {})
    if "SiteBucket" not in resources or "Distribution" not in resources:
        raise ValueError("not a static-site template")
    stack = {"Fn::Sub": "${AWS::StackName}-build"}
    resources["SourceBucket"] = {
        "Type": "AWS::S3::Bucket",
        "Properties": {
            "PublicAccessBlockConfiguration": {"BlockPublicAcls": True, "BlockPublicPolicy": True,
                                               "IgnorePublicAcls": True, "RestrictPublicBuckets": True},
            "BucketEncryption": {"ServerSideEncryptionConfiguration": [
                {"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]},
            "LifecycleConfiguration": {"Rules": [{"Id": "snapshots", "Status": "Enabled", "ExpirationInDays": 1}]},
        },
    }
    resources["BuildLogs"] = {
        "Type": "AWS::Logs::LogGroup",
        "Properties": {"LogGroupName": stack, "RetentionInDays": 14},
    }
    site_bucket = {"Fn::GetAtt": ["SiteBucket", "Arn"]}
    resources["BuildRole"] = {
        "Type": "AWS::IAM::Role",
        "Properties": {
            "AssumeRolePolicyDocument": {"Version": "2012-10-17", "Statement": [{
                "Effect": "Allow", "Principal": {"Service": "codebuild.amazonaws.com"}, "Action": "sts:AssumeRole",
                "Condition": {"StringEquals": {"aws:SourceAccount": {"Ref": "AWS::AccountId"}}}}]},
            "Policies": [{"PolicyName": "site-build", "PolicyDocument": {"Version": "2012-10-17", "Statement": [
                {"Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                 "Resource": [{"Fn::GetAtt": ["BuildLogs", "Arn"]},
                              {"Fn::Sub": "${BuildLogs.Arn}:*"}]},
                {"Effect": "Allow", "Action": ["s3:GetObject", "s3:GetObjectVersion"],
                 "Resource": {"Fn::Sub": "${SourceBucket.Arn}/*"}},
                {"Effect": "Allow", "Action": ["s3:GetBucketAcl", "s3:GetBucketLocation"],
                 "Resource": {"Fn::GetAtt": ["SourceBucket", "Arn"]}},
                {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": site_bucket},
                {"Effect": "Allow", "Action": ["s3:PutObject", "s3:DeleteObject"],
                 "Resource": {"Fn::Sub": "${SiteBucket.Arn}/*"}},
                {"Effect": "Allow", "Action": ["cloudfront:CreateInvalidation"],
                 "Resource": {"Fn::Sub": "arn:${AWS::Partition}:cloudfront::${AWS::AccountId}:distribution/${Distribution}"}},
            ]}}],
        },
    }
    resources["SiteBuild"] = {
        "Type": "AWS::CodeBuild::Project",
        "Properties": {
            "Name": stack,
            "Description": f"InfraPilot: builds {source.repo} and uploads it to this site",
            "ServiceRole": {"Fn::GetAtt": ["BuildRole", "Arn"]},
            "Source": {"Type": "S3", "Location": {"Fn::Sub": f"${{SourceBucket}}/{SOURCE_KEY}"},
                       "BuildSpec": buildspec(source)},
            "Artifacts": {"Type": "NO_ARTIFACTS"},
            "Environment": {
                "Type": "LINUX_CONTAINER", "ComputeType": "BUILD_GENERAL1_SMALL", "Image": IMAGE,
                "EnvironmentVariables": [{"Name": "SITE_BUCKET", "Value": {"Ref": "SiteBucket"}},
                                         {"Name": "DISTRIBUTION", "Value": {"Ref": "Distribution"}}]},
            "TimeoutInMinutes": 15,
            "LogsConfig": {"CloudWatchLogs": {"Status": "ENABLED", "GroupName": {"Ref": "BuildLogs"}}},
        },
    }
    outputs = template.setdefault("Outputs", {})
    outputs["SourceBucket"] = {"Description": "Where InfraPilot puts the repo snapshot", "Value": {"Ref": "SourceBucket"}}
    outputs["BuildProject"] = {"Description": "The CodeBuild project that builds the site", "Value": {"Ref": "SiteBuild"}}
