"""The template users run in their own AWS account (customer_access.py)."""

import pytest

from infrapilot_infra.customer_access import customer_access_template

OURS = "706637772789"


@pytest.fixture(scope="module")
def t():
    return customer_access_template(OURS)


def resources(t, kind):
    return {k: v["Properties"] for k, v in t["Resources"].items() if v["Type"] == kind}


def role(t, name):
    return next(p for p in resources(t, "AWS::IAM::Role").values() if p["RoleName"] == name)


def policy(t, description_start):
    pols = resources(t, "AWS::IAM::ManagedPolicy")
    return next(p for p in pols.values() if p.get("Description", "").startswith(description_start)
                or description_start in str(p.get("ManagedPolicyName", "")))["PolicyDocument"]["Statement"]


def as_list(x):
    return x if isinstance(x, list) else [x]


def test_only_infrapilot_can_assume_the_access_role_and_only_with_the_external_id(t):
    trust = role(t, "InfraPilotAccess")["AssumeRolePolicyDocument"]["Statement"]
    assert len(trust) == 1
    assert OURS in str(trust[0]["Principal"]) and trust[0]["Condition"] == {
        "StringEquals": {"sts:ExternalId": {"Ref": "ExternalId"}}}
    assert t["Parameters"]["ExternalId"]["NoEcho"] is True and t["Parameters"]["ExternalId"]["MinLength"] == 16
    assert role(t, "InfraPilotAccess")["MaxSessionDuration"] == 3600


def access_statements(t):
    access = role(t, "InfraPilotAccess")
    arn = access["ManagedPolicyArns"][0]["Ref"]
    return t["Resources"][arn]["Properties"]["PolicyDocument"]["Statement"]


def test_the_access_role_changes_things_only_through_infrapilot_stacks_and_the_deploy_role(t):
    for st in access_statements(t):
        actions = as_list(st["Action"])
        if {"cloudformation:CreateChangeSet", "cloudformation:DeleteStack"} & set(actions):
            assert "stack/infrapilot-*/*" in str(st["Resource"])
            assert "cloudformation:RoleArn" in st["Condition"]["StringEquals"]
        assert not any(a.startswith("iam:") and a != "iam:PassRole" for a in actions)
        for a in actions:  # writes are limited to infrapilot-* names
            if a.split(":")[1].startswith(("Put", "Delete", "Send", "Create", "Execute")) and a != "cloudfront:CreateInvalidation":
                assert "infrapilot-*" in str(st["Resource"]), (a, st["Resource"])


def test_the_deploy_role_is_only_for_cloudformation_and_roles_need_the_boundary(t):
    deploy = role(t, "InfraPilotDeploy")
    assert deploy["AssumeRolePolicyDocument"]["Statement"][0]["Principal"] == {"Service": "cloudformation.amazonaws.com"}
    statements = t["Resources"][deploy["ManagedPolicyArns"][0]["Ref"]]["Properties"]["PolicyDocument"]["Statement"]
    for st in statements:
        actions = set(as_list(st["Action"]))
        if actions & {"iam:CreateRole", "iam:PutRolePolicy", "iam:AttachRolePolicy"}:
            assert list(st["Condition"]["StringEquals"]) == ["iam:PermissionsBoundary"]
        if any(a.split(":")[0] in ("s3", "sqs", "es", "lambda", "ecr", "scheduler") and a.endswith(":*") for a in actions):
            assert all("infrapilot-*" in str(r) for r in as_list(st["Resource"])), st
    services = {a.split(":")[0] for st in statements for a in as_list(st["Action"])}
    assert {"s3", "sqs", "es", "lambda", "cloudfront", "apigateway", "ecs", "ec2", "ecr", "logs"} <= services


def test_the_boundary_never_allows_iam(t):
    boundary = next(p for p in resources(t, "AWS::IAM::ManagedPolicy").values()
                    if p.get("ManagedPolicyName") == "InfraPilotBoundary")
    actions = [a for st in boundary["PolicyDocument"]["Statement"] for a in as_list(st["Action"])]
    assert not any(a.startswith("iam:") or a.endswith(":*") for a in actions)


def test_no_cdk_bootstrap_needed_in_the_users_account(t):
    assert "BootstrapVersion" not in t.get("Parameters", {}) and "Rules" not in t
    assert list(t["Outputs"]) == ["RoleArn", "Version"]


def test_running_an_approved_change_set_has_no_unsupported_role_condition(t):
    """AWS doesn't support cloudformation:RoleArn on ExecuteChangeSet; with it, every run was denied."""
    for st in access_statements(t):
        if "cloudformation:ExecuteChangeSet" in as_list(st["Action"]):
            assert "Condition" not in st and "stack/infrapilot-*/*" in str(st["Resource"])


def test_version_3_lets_infrapilot_build_a_site_only_in_infrapilot_projects(t):
    """Decision 008: the access role starts builds and the deploy role makes projects, both only infrapilot-*."""
    assert t["Outputs"]["Version"]["Value"] == "3"
    starts = [st for st in access_statements(t) if "codebuild:StartBuild" in as_list(st["Action"])]
    assert len(starts) == 1 and "project/infrapilot-*" in str(starts[0]["Resource"])
    deploy = role(t, "InfraPilotDeploy")
    statements = t["Resources"][deploy["ManagedPolicyArns"][0]["Ref"]]["Properties"]["PolicyDocument"]["Statement"]
    creates = [st for st in statements if "codebuild:CreateProject" in as_list(st["Action"])]
    assert len(creates) == 1 and "project/infrapilot-*" in str(creates[0]["Resource"])
    passes = next(st for st in statements if "iam:PassRole" in as_list(st["Action"]))
    assert "codebuild.amazonaws.com" in passes["Condition"]["StringEquals"]["iam:PassedToService"]
