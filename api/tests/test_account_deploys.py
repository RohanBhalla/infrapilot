"""Deploying into the user's own AWS account (TA feedback step 4): DeployService's account flow and
the ops Lambda's account steps (account_ops.py), with a fake workflow and a fake CloudFormation."""

from __future__ import annotations

import pytest

from infrapilot_api import account_ops, sandbox_handler
from infrapilot_api.artifacts import InMemoryPlanStore
from infrapilot_api.deploy_requests import InMemoryRequestStore
from infrapilot_api.deploys import ConflictError, DeployService, DryRunDeployer, NotDeployableError
from infrapilot_api.service import BadRequest
from infrapilot_assistant import sandbox

from test_deploys import lambda_plan

ACCOUNT = "088850687383"


class FakeAccountDeployer:
    def __init__(self, fail=False):
        self.saved, self.runs, self.fail = {}, [], fail

    def save(self, req, bundle):
        self.saved[req.id] = bundle

    def run(self, req, mode):
        if self.fail:
            raise RuntimeError("states down")
        self.runs.append((req.id, mode))

    def logs(self, req, after):
        raise AssertionError("not used")


def account_of(user):
    if user != "alice":
        raise BadRequest("Connect your AWS account on the Setup page first.")
    return ACCOUNT


def service(deployer=None, plan=None):
    plans = InMemoryPlanStore()
    plans.save("alice", "s1", "m1", plan or lambda_plan())
    plans.save("bob", "s1", "m1", plan or lambda_plan())
    return DeployService(InMemoryRequestStore(), plans, DryRunDeployer(), account_deployer=deployer or FakeAccountDeployer(),
                         account_of=account_of)


def test_account_deploys_are_previewed_then_approved():
    deployer = FakeAccountDeployer()
    svc = service(deployer)
    req = svc.create("alice", "s1", "m1", target="account")
    assert req.target == "account" and req.account_id == ACCOUNT and req.stack_name == f"infrapilot-{req.id}"

    req = svc.approve("alice", req.id)  # first approval: a preview, nothing created yet
    assert req.status == "previewing" and deployer.runs == [(req.id, "preview")]
    bundle = deployer.saved[req.id]
    roles = [r for r in bundle.template["Resources"].values() if r["Type"] == "AWS::IAM::Role"]
    assert roles and all(r["Properties"]["PermissionsBoundary"] == f"arn:aws:iam::{ACCOUNT}:policy/InfraPilotBoundary"
                         for r in roles)

    with pytest.raises(ConflictError):  # can't approve while the preview runs
        svc.approve("alice", req.id)
    svc.requests.transition(req.id, {"previewing"}, status="review", changes=[{"action": "Add"}])
    req = svc.approve("alice", req.id)  # second approval: run the previewed changes
    assert req.status == "deploying" and deployer.runs[-1] == (req.id, "apply")
    assert req.teardown_at is None  # the user's own resources: never deleted automatically


def test_saying_no_to_the_preview_discards_it():
    deployer = FakeAccountDeployer()
    svc = service(deployer)
    req = svc.approve("alice", svc.create("alice", "s1", "m1", target="account").id)
    svc.requests.transition(req.id, {"previewing"}, status="review")
    req = svc.reject("alice", req.id, "too big")
    assert req.status == "rejected" and req.feedback == "too big" and deployer.runs[-1] == (req.id, "discard")


def test_deleting_from_the_account():
    deployer = FakeAccountDeployer()
    svc = service(deployer)
    req = svc.create("alice", "s1", "m1", target="account")
    with pytest.raises(ConflictError):
        svc.teardown("alice", req.id)
    svc.requests.transition(req.id, {"pending"}, status="deployed")
    req = svc.teardown("alice", req.id)
    assert req.status == "tearing_down" and deployer.runs[-1] == (req.id, "delete")


def test_account_deploys_dont_take_the_sandbox_lock():
    svc = service()
    sandbox_req = svc.approve("alice", svc.create("alice", "s1", "m1").id)
    assert sandbox_req.status == "deployed"  # dry run: the sandbox is up and holds the lock
    req = svc.approve("alice", svc.create("alice", "s1", "m1", target="account").id)
    assert req.status == "previewing"


def test_a_step_that_doesnt_start_puts_the_request_back():
    svc = service(FakeAccountDeployer(fail=True))
    req = svc.create("alice", "s1", "m1", target="account")
    with pytest.raises(RuntimeError):
        svc.approve("alice", req.id)
    assert svc.requests.get(req.id).status == "pending"


def test_without_a_connected_account_the_request_is_refused():
    svc = service()
    with pytest.raises(BadRequest, match="Connect your AWS account"):
        svc.create("bob", "s1", "m1", target="account")


def test_a_running_container_isnt_deployed_to_the_account_but_its_repository_is():
    from infrapilot_assistant.generators import generate

    from test_api import VERSIONS

    ecs = generate("containerize", {"language": "node", "app_port": 3000, "deploy_to_ecs": True, "ci_deploy": False}, VERSIONS)
    with pytest.raises(NotDeployableError, match="needs its image in your ECR"):
        service(plan=ecs).create("alice", "s1", "m1", target="account")
    ecr = generate("containerize", {"language": "node", "app_port": 3000, "deploy_to_ecs": False, "ci_deploy": False}, VERSIONS)
    assert service(plan=ecr).create("alice", "s1", "m1", target="account").stack_name.startswith("infrapilot-")


def test_account_resource_types_include_the_new_services():
    assert {"AWS::SQS::Queue", "AWS::OpenSearchService::Domain"} <= sandbox.ACCOUNT_RESOURCE_TYPES
    assert "AWS::ECS::Service" not in sandbox.ACCOUNT_RESOURCE_TYPES


# The ops Lambda's account steps ---------------------------------------------------------------

class FakeCfn:
    class exceptions:
        from botocore.exceptions import ClientError

    def __init__(self):
        self.calls, self.change_set, self.stack = [], "CREATE_COMPLETE", "CREATE_COMPLETE"

    def create_change_set(self, **kw):
        self.calls.append(("create_change_set", kw))
        return {"StackId": "arn:aws:cloudformation:us-east-1:088850687383:stack/infrapilot-x/1"}

    def describe_change_set(self, **kw):
        return {"Status": self.change_set, "StatusReason": "bad template",
                "Changes": [{"ResourceChange": {"Action": "Add", "LogicalResourceId": "Function",
                                                "ResourceType": "AWS::Lambda::Function"}}]}

    def execute_change_set(self, **kw):
        self.calls.append(("execute_change_set", kw))

    def delete_stack(self, **kw):
        self.calls.append(("delete_stack", kw))

    def describe_stacks(self, StackName):
        if self.stack == "GONE":
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "ValidationError", "Message": "Stack does not exist"}}, "DescribeStacks")
        return {"Stacks": [{"StackStatus": self.stack, "Outputs": [{"OutputKey": "FunctionUrl", "OutputValue": "https://x"}]}]}

    def describe_stack_events(self, **kw):
        return {"StackEvents": [{"LogicalResourceId": "Function", "ResourceStatus": "CREATE_FAILED",
                                 "ResourceStatusReason": "not allowed"}]}

    def get_paginator(self, name):
        class P:
            def paginate(self, **kw):
                return [{"StackResourceSummaries": []}]
        return P()


@pytest.fixture
def ops(monkeypatch):
    deployer = FakeAccountDeployer()
    svc = service(deployer)
    req = svc.approve("alice", svc.create("alice", "s1", "m1", target="account").id)
    cfn = FakeCfn()
    monkeypatch.setattr(sandbox_handler, "_service", lambda: svc)
    monkeypatch.setattr(sandbox_handler, "_bundle", lambda rid: deployer.saved[rid])
    monkeypatch.setattr(account_ops, "_clients", lambda r: (cfn, None))
    return svc, req, cfn


def test_preview_creates_a_change_set_as_the_deploy_role_and_lists_the_changes(ops):
    svc, req, cfn = ops
    account_ops.account_start({"request_id": req.id, "mode": "preview"})
    name, kw = cfn.calls[0]
    assert name == "create_change_set" and kw["ChangeSetType"] == "CREATE" and kw["StackName"] == req.stack_name
    assert kw["RoleARN"] == f"arn:aws:iam::{ACCOUNT}:role/InfraPilotDeploy"
    assert account_ops.account_check({"request_id": req.id, "mode": "preview"}) == {"done": True}
    account_ops.account_finish({"request_id": req.id, "mode": "preview"})
    got = svc.requests.get(req.id)
    assert got.status == "review" and got.changes == [
        {"action": "Add", "resource": "Function", "type": "AWS::Lambda::Function", "replacement": None}]


def test_a_failed_preview_is_reported_and_its_empty_stack_removed(ops):
    svc, req, cfn = ops
    cfn.change_set = "FAILED"
    account_ops.account_finish({"request_id": req.id, "mode": "preview"})
    got = svc.requests.get(req.id)
    assert got.status == "failed" and "bad template" in got.error
    assert cfn.calls[-1][0] == "delete_stack"


def test_apply_records_outputs_or_the_first_failure(ops):
    svc, req, cfn = ops
    svc.requests.transition(req.id, {"previewing"}, status="deploying")
    account_ops.account_start({"request_id": req.id, "mode": "apply"})
    assert cfn.calls[-1][0] == "execute_change_set"
    cfn.stack = "CREATE_IN_PROGRESS"
    assert account_ops.account_check({"request_id": req.id, "mode": "apply"}) == {"done": False}
    cfn.stack = "CREATE_COMPLETE"
    account_ops.account_finish({"request_id": req.id, "mode": "apply"})
    assert svc.requests.get(req.id).outputs == {"FunctionUrl": "https://x"}

    svc.requests.transition(req.id, {"deployed"}, status="deploying")
    cfn.stack = "ROLLBACK_COMPLETE"
    account_ops.account_finish({"request_id": req.id, "mode": "apply"})
    got = svc.requests.get(req.id)
    assert got.status == "failed" and got.error == "Function: not allowed"


def test_delete_empties_buckets_then_deletes_as_the_deploy_role(ops):
    svc, req, cfn = ops
    svc.requests.transition(req.id, {"previewing"}, status="tearing_down")
    account_ops.account_start({"request_id": req.id, "mode": "delete"})
    assert cfn.calls[-1] == ("delete_stack", {"StackName": req.stack_name,
                                              "RoleARN": f"arn:aws:iam::{ACCOUNT}:role/InfraPilotDeploy"})
    cfn.stack = "GONE"
    assert account_ops.account_check({"request_id": req.id, "mode": "delete"}) == {"done": True}
    account_ops.account_finish({"request_id": req.id, "mode": "delete"})
    assert svc.requests.get(req.id).status == "torn_down"


def test_lost_access_is_reported_on_the_card(ops, monkeypatch):
    svc, req, _ = ops

    def lost(r):
        raise BadRequest("InfraPilot can't reach AWS account 088850687383 any more.")
    monkeypatch.setattr(account_ops, "_clients", lost)
    account_ops.account_finish({"request_id": req.id, "mode": "preview",
                                "error": {"Error": "BadRequest", "Cause": "no role"}})
    got = svc.requests.get(req.id)
    assert got.status == "failed" and "no role" in got.error


def test_sandbox_requests_are_refused_by_the_account_steps(ops):
    svc, _, _ = ops
    sandbox_req = svc.create("alice", "s1", "m1")
    with pytest.raises(ValueError, match="isn't an account deploy"):
        account_ops.account_start({"request_id": sandbox_req.id, "mode": "delete"})
