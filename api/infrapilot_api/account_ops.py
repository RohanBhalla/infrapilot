"""Deploys into a user's own AWS account (TA feedback step 4), run by the ops Lambda for the
`Account` workflow (infra/infrapilot_infra/deploy_workflow.py):

    Start → [Wait 10 s → Check]* → Finish        (any error: Finish with the error)

Every AWS call here goes through the user's InfraPilotAccess role, assumed with their external ID
(connections.py), and every change CloudFormation makes runs as their InfraPilotDeploy role. The
workflow's input has only ids; credentials never leave this Lambda.

Modes:
- `preview`: create a change set for the new `infrapilot-<id>` stack; the user sees its changes
- `apply`:   run the change set they approved, then upload the site's first page and record outputs.
             A site built from its repo (decision 008): once the stack is up, Check copies the repo
             snapshot to the stack's SourceBucket and starts its CodeBuild project, then waits for it
- `delete`:  empty the stack's buckets and delete it (the user's Delete button)
- `discard`: delete the preview's empty stack after the user said no
"""

from __future__ import annotations

import os
import urllib.parse

from aws_lambda_powertools import Logger

from infrapilot_assistant.sandbox import ACCOUNT_PAGE, ACCOUNT_PREFIX

from . import sandbox_handler as ops
from .connections import Connections
from .deploy_requests import DeployRequest
from .service import ChatError
from .site_builds import repo_key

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


def _session(req: DeployRequest):
    return _connections().aws_session(req.user_id, seconds=900)


def _clients(req: DeployRequest):
    session = _session(req)
    return session.client("cloudformation"), session.client("s3")


def _outputs(stack: dict) -> dict:
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


def build_link(req: DeployRequest, project: str, build_id: str) -> str:
    """The build's page (and logs) in the user's CodeBuild console."""
    return (f"https://us-east-1.console.aws.amazon.com/codesuite/codebuild/{req.account_id}/projects/"
            f"{urllib.parse.quote(project)}/build/{urllib.parse.quote(build_id, safe='')}/?region=us-east-1")


def _start_build(req: DeployRequest, bundle, stack: dict, s3) -> None:
    """Put the building page up, copy the repo snapshot into the SourceBucket, and start the build."""
    outputs = _outputs(stack)
    ops.upload_site(s3, bundle, outputs, ACCOUNT_PREFIX)  # "Your site is being built" until it's done
    source = outputs["SourceBucket"]
    if not source.startswith(ACCOUNT_PREFIX):
        raise ValueError(f"source bucket {source!r} isn't an InfraPilot bucket")
    snapshot = ops.client("s3").get_object(Bucket=os.environ["ARTIFACTS_BUCKET"], Key=repo_key(req.id))["Body"].read()
    s3.put_object(Bucket=source, Key="source.zip", Body=snapshot, ContentType="application/zip")
    build = _session(req).client("codebuild").start_build(projectName=outputs["BuildProject"])["build"]
    ops._service().requests.transition(req.id, {"deploying"}, build_id=build["id"])
    logger.info("site build started", extra={"request_id": req.id})


def _build(req: DeployRequest) -> dict | None:
    builds = _session(req).client("codebuild").batch_get_builds(ids=[req.build_id]).get("builds") or []
    return builds[0] if builds else None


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
    if status.endswith("_IN_PROGRESS"):
        return {"done": False}
    if mode == "apply" and status == "CREATE_COMPLETE":
        bundle = ops._bundle(req.id)
        if bundle.site_build is not None and not req.build_note:  # the site is built from its repo
            if req.build_id is None:
                try:
                    _start_build(req, bundle, s, _clients(req)[1])
                except Exception as exc:  # the stack is up either way; Finish says the build didn't run
                    logger.exception("site build didn't start")
                    ops._service().requests.transition(
                        req.id, {"deploying"}, build_note=f"The build didn't start ({type(exc).__name__}).")
                    return {"done": True}
                return {"done": False}
            build = _build(req)
            return {"done": build is None or build.get("buildStatus") != "IN_PROGRESS"}
    return {"done": True}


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
            outputs = _outputs(s)
            bundle = ops._bundle(req.id)
            built = bundle.site_build is not None and req.build_id is not None
            if built:
                outputs.update(_build_outcome(req, outputs))
            else:
                if bundle.site_build is not None:  # meant to be built, but the build didn't start
                    bundle.uploads = {"index.html": ACCOUNT_PAGE}
                    outputs["Note"] = req.build_note or "Your site wasn't built from its repo."
                try:
                    ops.upload_site(s3, bundle, outputs, ACCOUNT_PREFIX)
                except Exception as exc:  # the stack is up; say the first page is missing
                    logger.exception("site upload failed")
                    outputs["Note"] = f"The site's first page couldn't be uploaded ({type(exc).__name__})."
            for key in ("SourceBucket", "BuildProject"):  # internal; the card shows the site
                outputs.pop(key, None)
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


def _build_outcome(req: DeployRequest, outputs: dict) -> dict:
    """What the card shows about the build: a link to it, and a note if it didn't succeed."""
    out = {"BuildLogs": build_link(req, outputs.get("BuildProject", ""), req.build_id)}
    try:
        build = _build(req)
    except Exception as exc:
        logger.exception("couldn't read the build")
        return {**out, "Note": f"InfraPilot couldn't check your site's build ({type(exc).__name__})."}
    status = (build or {}).get("buildStatus", "UNKNOWN")
    if status == "SUCCEEDED":
        return {**out, "Build": f"Built from {req.build_repo}"}
    failed = next((p for p in (build or {}).get("phases", []) if p.get("phaseStatus") in ("FAILED", "FAULT",
                                                                                         "TIMED_OUT")), {})
    step = {"INSTALL": "installing dependencies", "BUILD": "building or uploading",
            "DOWNLOAD_SOURCE": "reading the repo"}.get(failed.get("phaseType"), "building")
    return {**out, "Note": f"Your site's build failed while {step}, so the site still shows a placeholder. "
                           "Open BuildLogs to see why, fix it in the repo, and deploy again."}


ACTIONS = {f.__name__: f for f in (account_start, account_check, account_finish)}
