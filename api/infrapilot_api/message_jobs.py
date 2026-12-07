"""Background chat using the existing sessions table and artifacts bucket.

The API queues a Lambda invocation and returns a job ID. The worker runs ChatService
unchanged and saves the reply in S3; the browser polls the authenticated job route.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid

import boto3
from botocore.exceptions import ClientError

from .schemas import MessageIn
from .service import ChatError, NotFound, Unavailable

log = logging.getLogger(__name__)
JOB_SECONDS = 300  # covers the one-minute queue window and three-minute worker timeout


class MessageBusy(ChatError):
    status = 409


class MessageJobs:
    def __init__(self, chat, bucket: str, worker: str = "", s3=None, lambda_client=None):
        self.chat, self.table = chat, chat.store.table
        self.bucket, self.worker = bucket, worker
        self.s3 = s3 or boto3.client("s3")
        self.lambda_client = lambda_client

    @staticmethod
    def _key(user, session_id, job_id):
        return {"PK": f"USER#{user}", "SK": f"JOB#{session_id}#{job_id}"}

    @staticmethod
    def _session_key(user, session_id):
        return {"PK": f"USER#{user}", "SK": f"SESSION#{session_id}#META"}

    @staticmethod
    def _result_key(user, session_id, job_id):
        return f"message-jobs/{user}/{session_id}/{job_id}.json"

    def _release(self, user, session_id, job_id):
        try:
            self.table.update_item(
                Key=self._session_key(user, session_id),
                UpdateExpression="REMOVE job_id, job_until",
                ConditionExpression="job_id = :id",
                ExpressionAttributeValues={":id": job_id})
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise

    def submit(self, user: str, session_id: str, body: MessageIn) -> dict:
        # Read only session metadata; recent(..., 0) does not load message history.
        if self.chat.store.recent(user, session_id, 0) is None:
            raise NotFound("session not found")
        job_id, now = uuid.uuid4().hex, int(time.time())
        deadline = now + JOB_SECONDS
        try:
            self.table.update_item(
                Key=self._session_key(user, session_id),
                UpdateExpression="SET job_id = :id, job_until = :until",
                ConditionExpression="attribute_exists(PK) AND (attribute_not_exists(job_id) OR job_until < :now)",
                ExpressionAttributeValues={":id": job_id, ":until": deadline, ":now": now})
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise MessageBusy("A message is still being processed in this conversation. Please wait.") from exc
            raise
        try:
            self.table.put_item(Item={**self._key(user, session_id, job_id), "status": "pending",
                                      "deadline": deadline, "expires_at": now + 30 * 86400})
            client = self.lambda_client or boto3.client("lambda")
            client.invoke(FunctionName=self.worker, InvocationType="Event", Payload=json.dumps({
                "user": user, "session_id": session_id, "job_id": job_id,
                "body": body.model_dump(mode="json")}).encode())
        except Exception as exc:
            # An invoke response can be lost after AWS accepts it. Do not unlock a
            # job that the worker has already claimed, or process a queued failure later.
            try:
                self.table.update_item(
                    Key=self._key(user, session_id, job_id),
                    UpdateExpression="SET #status = :failed",
                    ConditionExpression="#status = :pending",
                    ExpressionAttributeNames={"#status": "status"},
                    ExpressionAttributeValues={":failed": "failed", ":pending": "pending"})
            except ClientError as update_error:
                if update_error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise
                row = self.table.get_item(Key=self._key(user, session_id, job_id),
                                          ConsistentRead=True).get("Item")
                if row and row["status"] in ("running", "complete"):
                    return {"id": job_id, "status": row["status"]}
            self._release(user, session_id, job_id)
            log.exception("could not queue chat message")
            raise Unavailable("The message could not be queued. Please try again.") from exc
        return {"id": job_id, "status": "pending"}

    def get(self, user: str, session_id: str, job_id: str) -> dict:
        if not re.fullmatch(r"[a-f0-9]{32}", job_id):
            raise NotFound("message job not found")
        row = self.table.get_item(Key=self._key(user, session_id, job_id), ConsistentRead=True).get("Item")
        if row is None:
            raise NotFound("message job not found")
        out = {"id": job_id, "status": row["status"]}
        if out["status"] == "complete":
            result = self.s3.get_object(Bucket=self.bucket, Key=self._result_key(user, session_id, job_id))
            out["result"] = json.loads(result["Body"].read())
        elif out["status"] == "failed" or int(row["deadline"]) <= time.time():
            out.update(status="failed", detail="Processing did not finish. Reload the conversation before retrying.")
        return out

    def process(self, event: dict) -> None:
        user, session_id, job_id = event["user"], event["session_id"], event["job_id"]
        key = self._key(user, session_id, job_id)
        try:
            # Only the first delivery may process this job; duplicate events do nothing.
            self.table.update_item(
                Key=key, UpdateExpression="SET #status = :running",
                ConditionExpression="#status = :pending AND deadline > :now",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={":running": "running", ":pending": "pending", ":now": int(time.time())})
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return
            raise
        status = "failed"
        try:
            reply = self.chat.post_message(user, session_id, MessageIn.model_validate(event["body"]))
            self.s3.put_object(Bucket=self.bucket, Key=self._result_key(user, session_id, job_id),
                               Body=reply.model_dump_json().encode(), ContentType="application/json")
            status = "complete"
        except Exception:
            log.exception("background chat failed", extra={"job_id": job_id})
            # Fail the invocation too (after `finally` records it), so the ChatErrors alarm sees it.
            # Async retries are off, so the message isn't processed twice.
            raise
        finally:
            try:
                self.table.update_item(Key=key, UpdateExpression="SET #status = :status",
                                       ExpressionAttributeNames={"#status": "status"},
                                       ExpressionAttributeValues={":status": status})
            finally:
                self._release(user, session_id, job_id)


def handler(event, context):
    # Reuse the existing service setup, including SSM key loading and the Knowledge Base.
    import os
    from .lambda_handler import chat

    MessageJobs(chat, os.environ["ARTIFACTS_BUCKET"]).process(event)
