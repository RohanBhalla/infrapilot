"""The sandbox ops Lambda: the small jobs the deploy and teardown workflows can't do with a plain
AWS call (infra/infrapilot_infra/deploy_workflow.py). Each event is `{"action": ..., ...}`:

- `status` {stack}: the stack's status, or GONE once it's deleted
- `started` {request_id, stack_id}: remember the stack id (its events stay readable after delete)
- `build_params` {request_id, stack}: for a container sandbox (step 7.4), the stack's repository and
  the parameters that start the service with the image CodeBuild is about to push
- `deployed` {request_id, stack}: upload the bundle's sample files, or the user's checked site zip
  (decision 006), and record the stack outputs; for a container sandbox, the task's address
- `failed` {request_id, stack, error?}: record why (the first failed resource), and whether
  CloudFormation already deleted the stack
- `empty` {stack}: delete every object in the stack's buckets, so DeleteStack can remove them
- `torn_down` {request_id}, `teardown_failed` {request_id, error?}

Environment: REQUESTS_TABLE, ARTIFACTS_BUCKET.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from aws_lambda_powertools import Logger

from infrapilot_assistant.sandbox import STACK_PREFIX, Bundle

from . import site_zip
from .aws_deployer import bundle_key
from .deploy_requests import DynamoRequestStore
from .deploys import DeployService, Outcome

logger = Logger(service="infrapilot-sandbox")

_clients: dict = {}


def client(name: str):
    if name not in _clients:
        import boto3

        _clients[name] = boto3.client(name)
    return _clients[name]


def _service() -> DeployService:
    if "service" not in _clients:
        _clients["service"] = DeployService(DynamoRequestStore(os.environ["REQUESTS_TABLE"]), None, None)
    return _clients["service"]


def _stack(stack: str) -> dict | None:
    try:
        found = client("cloudformation").describe_stacks(StackName=stack)["Stacks"]
    except client("cloudformation").exceptions.ClientError as exc:
        if "does not exist" in str(exc):
            return None
        raise
    return found[0] if found else None


START_LIMIT_S = 25 * 60  # a container sandbox's whole deploy: create, build, start


def status(event) -> dict:
    s = _stack(event["stack"])
    gone = s is None or s["StackStatus"] == "DELETE_COMPLETE"
    if not gone and s["StackStatus"] == "UPDATE_IN_PROGRESS" and event.get("since"):
        # A container that keeps stopping can leave the service update waiting for hours (ECS rolls
        # back to the placeholder image, which can't start either). Past the limit, give up.
        started = datetime.fromisoformat(event["since"].replace("Z", "+00:00"))
        if (datetime.now(timezone.utc) - started).total_seconds() > START_LIMIT_S:
            client("cloudformation").cancel_update_stack(StackName=event["stack"])
            return {"status": "UPDATE_ROLLBACK_IN_PROGRESS"}
    return {"status": "GONE" if gone else s["StackStatus"]}


def started(event) -> dict:
    _service().requests.transition(event["request_id"], {"deploying"}, stack_id=event["stack_id"])
    return {}


IMAGE_TAG = "sandbox"


def _bundle(request_id: str) -> Bundle:
    body = client("s3").get_object(Bucket=os.environ["ARTIFACTS_BUCKET"], Key=bundle_key(request_id))
    return Bundle.model_validate_json(body["Body"].read())


def build_params(event) -> dict:
    s = _stack(event["stack"]) or {}
    outputs = {o["OutputKey"]: o["OutputValue"] for o in s.get("Outputs", [])}
    repo = outputs.get("RepositoryUri", "")
    if f"/{STACK_PREFIX}" not in repo:  # CloudFormation names it after the stack; CodeBuild may push only there
        raise ValueError(f"repository {repo!r} isn't a sandbox repository")
    params = [{"ParameterKey": p["ParameterKey"], "UsePreviousValue": True}
              for p in s.get("Parameters", []) if p["ParameterKey"] != "ImageTag"]
    params.append({"ParameterKey": "ImageTag", "ParameterValue": IMAGE_TAG})
    return {"repo_uri": repo, "tag": IMAGE_TAG, "parameters": params}


def _app_url(outputs: dict, port: int) -> str | None:
    """The running task's public address: the sandbox has no load balancer (about $16/month)."""
    ecs = client("ecs")
    cluster, service = outputs.get("ClusterName"), outputs.get("ServiceName")
    arns = ecs.list_tasks(cluster=cluster, serviceName=service, desiredStatus="RUNNING")["taskArns"]
    if not arns:
        return None
    task = ecs.describe_tasks(cluster=cluster, tasks=arns[:1])["tasks"][0]
    eni = next((d["value"] for a in task.get("attachments", []) for d in a.get("details", [])
                if d["name"] == "networkInterfaceId"), None)
    if not eni:
        return None
    found = client("ec2").describe_network_interfaces(NetworkInterfaceIds=[eni])["NetworkInterfaces"]
    ip = found[0].get("Association", {}).get("PublicIp") if found else None
    return f"http://{ip}:{port}" if ip else None


def deployed(event) -> dict:
    s = _stack(event["stack"]) or {}
    outputs = {o["OutputKey"]: o["OutputValue"] for o in s.get("Outputs", [])}
    bundle = _bundle(event["request_id"])
    if bundle.app_port:
        url = _app_url(outputs, bundle.app_port)
        if url:
            outputs = {"AppUrl": url, **outputs}
    upload_site(client("s3"), bundle, outputs, STACK_PREFIX)
    _service().record(event["request_id"], Outcome(status="deployed", outputs=outputs))
    return {"outputs": outputs}


def upload_site(s3, bundle: Bundle, outputs: dict, prefix: str) -> None:
    """Put the bundle's sample files, or the user's checked site zip, into the stack's site bucket.
    `s3` writes to that bucket (ours for a sandbox, the user's role for their account)."""
    if not ((bundle.uploads or bundle.site_zip) and bundle.upload_to):
        return
    bucket = outputs[bundle.upload_to]
    if not bucket.startswith(prefix):  # the boundary or the user's role would refuse it anyway
        raise ValueError(f"upload bucket {bucket!r} isn't an InfraPilot bucket")
    files = {k: v.encode() for k, v in bundle.uploads.items()}
    if bundle.site_zip:
        # Checked again here: the upload link could have been used again after the first check.
        data = client("s3").get_object(Bucket=os.environ["ARTIFACTS_BUCKET"], Key=bundle.site_zip)["Body"]
        files = site_zip.check(data.read(site_zip.MAX_ZIP_BYTES + 1)).files

    def put(item):
        s3.put_object(Bucket=bucket, Key=item[0], Body=item[1], ContentType=site_zip.content_type(item[0]))
    with ThreadPoolExecutor(16) as pool:  # a site can have up to 1,000 files
        list(pool.map(put, files.items()))


def _failure_reason(stack: str, cfn=None) -> str | None:
    """The first resource that failed, oldest first, skipping the ones cancelled because of it."""
    cfn, events, kwargs = cfn or client("cloudformation"), [], {"StackName": stack}
    try:
        while True:  # every page: a failed create plus its delete can be more than one
            page = cfn.describe_stack_events(**kwargs)
            events += page["StackEvents"]
            if not page.get("NextToken"):
                break
            kwargs["NextToken"] = page["NextToken"]
    except cfn.exceptions.ClientError:
        return None
    for e in reversed(events):
        reason = e.get("ResourceStatusReason") or ""
        if e["ResourceStatus"].endswith("_FAILED") and "cancelled" not in reason.lower():
            return f"{e['LogicalResourceId']}: {reason}"[:500]
    return None


def _container_failure(stack: str) -> str | None:
    """Why a container sandbox's task stopped (its last stopped task), for the user."""
    try:
        cluster = client("cloudformation").describe_stack_resource(
            StackName=stack, LogicalResourceId="Cluster")["StackResourceDetail"]["PhysicalResourceId"]
        ecs = client("ecs")
        arns = ecs.list_tasks(cluster=cluster, desiredStatus="STOPPED")["taskArns"]
        tasks = ecs.describe_tasks(cluster=cluster, tasks=arns[:10])["tasks"] if arns else []
    except Exception:  # no cluster (an ECR-only plan), or it's gone
        return None
    tasks = [t for t in tasks if ":none" not in str(t.get("stoppedReason"))]  # the placeholder, after a rollback
    if not tasks:
        return None
    t = max(tasks, key=lambda t: t.get("stoppedAt") or 0)
    code = (t.get("containers") or [{}])[0].get("exitCode")
    return (f"The container didn't stay up: {t.get('stoppedReason', 'it stopped')}"
            + (f" (exit code {code})" if code is not None else "")
            + ". Its output is in the stack's log group.")[:500]


def failed(event) -> dict:
    stack = event.get("stack")
    reason = ((_container_failure(stack) if stack else None) or (_failure_reason(stack) if stack else None)
              or event.get("error") or "The deploy failed.")
    gone = stack is None or status({"stack": stack})["status"] == "GONE"
    _service().record(event["request_id"], Outcome(status="failed", error=reason, stack_gone=gone))
    return {"error": reason}


def empty(event) -> dict:
    return {"emptied": empty_buckets(client("cloudformation"), client("s3"), event["stack"], STACK_PREFIX)}


def empty_buckets(cfn, s3, stack: str, prefix: str) -> list[str]:
    """Delete every object (and old version) in the stack's buckets, so DeleteStack can remove them."""
    emptied = []
    try:
        pages = cfn.get_paginator("list_stack_resources").paginate(StackName=stack)
        buckets = [r["PhysicalResourceId"] for page in pages for r in page["StackResourceSummaries"]
                   if r["ResourceType"] == "AWS::S3::Bucket" and r.get("PhysicalResourceId", "").startswith(prefix)
                   and r["ResourceStatus"] != "DELETE_COMPLETE"]
    except cfn.exceptions.ClientError as exc:
        if "does not exist" in str(exc):
            return []
        raise
    for bucket in buckets:
        try:
            for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket):
                keys = [{"Key": o["Key"], "VersionId": o["VersionId"]}
                        for o in page.get("Versions", []) + page.get("DeleteMarkers", [])]
                if keys:
                    s3.delete_objects(Bucket=bucket, Delete={"Objects": keys, "Quiet": True})
        except s3.exceptions.NoSuchBucket:
            continue
        emptied.append(bucket)
    return emptied


def torn_down(event) -> dict:
    _service().record(event["request_id"], Outcome(status="torn_down"))
    return {}


def teardown_failed(event) -> dict:
    _service().record(event["request_id"], Outcome(status="failed", error=event.get("error") or
                                                   "The sandbox couldn't be deleted; it will be retried."))
    return {}


ACTIONS = {f.__name__: f for f in (status, started, build_params, deployed, failed, empty, torn_down, teardown_failed)}


def _account_actions():  # account_ops imports this module, so add its actions lazily
    from . import account_ops

    return account_ops.ACTIONS


@logger.inject_lambda_context(clear_state=True)
def handler(event, context):
    logger.append_keys(action=event.get("action"), request_id=event.get("request_id"))
    action = event["action"]
    return (ACTIONS[action] if action in ACTIONS else _account_actions()[action])(event)
