"""Deploys into a user's own AWS account (TA feedback step 4), run by the ops Lambda for the
`Account` workflow (infra/infrapilot_infra/deploy_workflow.py):

    Start → [Wait 10 s → Check]* → Finish        (any error: Finish with the error)

Every AWS call here goes through the user's InfraPilotAccess role, assumed with their external ID
(connections.py), and every change CloudFormation makes runs as their InfraPilotDeploy role. The
workflow's input has only ids; credentials never leave this Lambda.

Modes:
- `preview`: create a change set for the new `infrapilot-<id>` stack; the user sees its changes
- `apply`:   run the change set they approved, then upload the site's first page and record outputs
- `delete`:  empty the stack's buckets and delete it (the user's Delete button)
- `discard`: delete the preview's empty stack after the user said no
"""

from __future__ import annotations

import os

from aws_lambda_powertools import Logger

from infrapilot_assistant.sandbox import ACCOUNT_PREFIX

from . import sandbox_handler as ops
from .connections import Connections
from .deploy_requests import DeployRequest
from .service import ChatError

logger = Logger(service="infrapilot-sandbox")
CHANGE_SET = "infrapilot-preview"
CAPABILITIES = ["CAPABILITY_IAM", "CAPABILITY_NAMED_IAM"]
_state: dict = {}


def _connections() -> Connections:
    if "connections" not in _state:
        import boto3

        _state["connections"] = Connections(boto3.resource("dynamodb").Table(os.environ["SESSIONS_TABLE"]), None)
    return _state["connections"]


def _request(event) -> DeployRequest:
    req = ops._service().requests.get(event["request_id"])
    if req is None or req.target != "account" or not req.stack_name.startswith(ACCOUNT_PREFIX):
        raise ValueError(f"{event['request_id']} isn't an account deploy")
    return req


def _clients(req: DeployRequest):
    session = _connections().aws_session(req.user_id, seconds=900)
    return session.client("cloudformation"), session.client("s3")


def deploy_role(req: DeployRequest) -> str:
    return f"arn:aws:iam::{req.account_id}:role/InfraPilotDeploy"


def _stack(cfn, name: str) -> dict | None:
    try:
        found = cfn.describe_stacks(StackName=name)["Stacks"]
    except cfn.exceptions.ClientError as exc:
        if "does not exist" in str(exc):
            return None
        raise
    return found[0] if found else None


def account_start(event) -> dict:
    req, mode = _request(event), event["mode"]
    cfn, s3 = _clients(req)
    if mode == "preview":
        bundle = ops._bundle(req.id)
        out = cfn.create_change_set(
            StackName=req.stack_name, ChangeSetName=CHANGE_SET, ChangeSetType="CREATE",
            TemplateBody=bundle.template_body(), Capabilities=CAPABILITIES, RoleARN=deploy_role(req),
            Parameters=[{"ParameterKey": k, "ParameterValue": v} for k, v in bundle.parameters.items()],
            Description=f"InfraPilot: {req.summary}"[:1024],
            Tags=[{"Key": "created-by", "Value": "infrapilot"}, {"Key": "infrapilot-request", "Value": req.id}])
        ops._service().requests.transition(req.id, {"previewing"}, stack_id=out["StackId"])
    elif mode == "apply":
        cfn.execute_change_set(ChangeSetName=CHANGE_SET, StackName=req.stack_id or req.stack_name)
    elif mode in ("delete", "discard"):
        if mode == "delete":
            ops.empty_buckets(cfn, s3, req.stack_name, ACCOUNT_PREFIX)
        cfn.delete_stack(StackName=req.stack_name, RoleARN=deploy_role(req))
    else:
        raise ValueError(f"unknown mode {mode!r}")
    return {}


def account_check(event) -> dict:
    """{"done": true} once CloudFormation has finished this step, either way."""
    req, mode = _request(event), event["mode"]
    cfn, _ = _clients(req)
    if mode == "preview":
        status = cfn.describe_change_set(ChangeSetName=CHANGE_SET, StackName=req.stack_name)["Status"]
        return {"done": status not in ("CREATE_PENDING", "CREATE_IN_PROGRESS")}
    s = _stack(cfn, req.stack_id or req.stack_name)
    status = s["StackStatus"] if s else "GONE"
    # REVIEW_IN_PROGRESS: the change set hasn't started running yet (apply), so keep waiting.
    return {"done": not status.endswith("_IN_PROGRESS")}


def _changes(cfn, req: DeployRequest) -> list[dict]:
    out, kwargs = [], {"ChangeSetName": CHANGE_SET, "StackName": req.stack_name}
    while True:
        page = cfn.describe_change_set(**kwargs)
        for c in page.get("Changes", []):
            rc = c.get("ResourceChange", {})
            out.append({"action": rc.get("Action"), "resource": rc.get("LogicalResourceId"),
                        "type": rc.get("ResourceType"), "replacement": rc.get("Replacement")})
        if not page.get("NextToken"):
            return out
        kwargs["NextToken"] = page["NextToken"]


def account_finish(event) -> dict:
    """Record how the step ended. `error` is set when an earlier step failed (the workflow's Catch)."""
    req, mode = _request(event), event["mode"]
    store = ops._service().requests
    error = event.get("error")
    if isinstance(error, dict):  # Step Functions' {"Error": ..., "Cause": ...}
        error = f"{error.get('Error', 'Error')}: {error.get('Cause', '')}"[:500]
    try:
        cfn, s3 = _clients(req)
    except ChatError as exc:  # e.g. the user deleted their InfraPilotAccess stack
        cfn = s3 = None
        error = error or str(exc)

    if mode == "discard":
        return {}  # the request is already rejected; nothing else to record

    if mode == "preview":
        cs = None if error or cfn is None else cfn.describe_change_set(ChangeSetName=CHANGE_SET, StackName=req.stack_name)
        if cs and cs["Status"] == "CREATE_COMPLETE":
            store.transition(req.id, {"previewing"}, status="review", changes=_changes(cfn, req))
            return {"status": "review"}
        reason = (cs or {}).get("StatusReason") or error or "The preview failed."
        if cfn is not None:  # remove the empty stack the preview made
            try:
                cfn.delete_stack(StackName=req.stack_name, RoleARN=deploy_role(req))
            except Exception:
                logger.exception("couldn't remove the failed preview stack")
        store.transition(req.id, {"previewing"}, status="failed", error=f"InfraPilot couldn't preview this: {reason}"[:500])
        return {"status": "failed"}

    s = _stack(cfn, req.stack_id or req.stack_name) if cfn is not None else None
    status = s["StackStatus"] if s else "GONE"
    if mode == "apply":
        if not error and status == "CREATE_COMPLETE":
            outputs = {o["OutputKey"]: o["OutputValue"] for o in s.get("Outputs", [])}
            try:
                ops.upload_site(s3, ops._bundle(req.id), outputs, ACCOUNT_PREFIX)
            except Exception as exc:  # the stack is up; say the first page is missing
                logger.exception("site upload failed")
                outputs["Note"] = f"The site's first page couldn't be uploaded ({type(exc).__name__})."
            store.transition(req.id, {"deploying"}, status="deployed", outputs=outputs)
            return {"status": "deployed"}
        reason = (ops._failure_reason(req.stack_id or req.stack_name, cfn) if cfn is not None else None) \
            or error or f"The stack ended as {status}."
        store.transition(req.id, {"deploying"}, status="failed", error=reason[:500])
        return {"status": "failed"}

    # delete
    if not error and status in ("GONE", "DELETE_COMPLETE"):
        store.transition(req.id, {"tearing_down"}, status="torn_down")
        return {"status": "torn_down"}
    reason = (ops._failure_reason(req.stack_id or req.stack_name, cfn) if cfn is not None else None) or error
    store.transition(req.id, {"tearing_down"}, status="failed",
                     error=f"The stack couldn't be deleted: {reason or status}"[:500])
    return {"status": "failed"}


ACTIONS = {f.__name__: f for f in (account_start, account_check, account_finish)}
