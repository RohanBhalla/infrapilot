"""Actions on what a user deployed to their own AWS account (TA feedback step 5): put a file in their
bucket, send a test message to their queue. Both go through the user's InfraPilotAccess role, which
only allows them on `infrapilot-*` buckets and queues (customer_access.py), and both count against
the "action" rate limit (the API route does that).

The upload goes straight from the browser to the user's bucket with a presigned POST, the same way
a site zip goes to ours (decision 006): the file never passes through InfraPilot. Their bucket has
no CORS rule for our site, so the browser can't read S3's answer; `check_upload` asks S3 instead.
"""

from __future__ import annotations

import re
from typing import Callable

from pydantic import BaseModel, ConfigDict, Field

from infrapilot_assistant.sandbox import ACCOUNT_PREFIX

from .deploys import ConflictError, DeployService
from .service import BadRequest, NotFound

UPLOAD_SECONDS = 900
MAX_UPLOAD_BYTES = 50 * 2**20
UPLOAD_PREFIX = "uploads/"
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class UploadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str = Field(min_length=1, max_length=200)


class UploadCheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1, max_length=300)


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field("Hello from InfraPilot", min_length=1, max_length=2000)


class UploadTarget(BaseModel):
    """A presigned POST: send `fields`, then the file last, as multipart form data to `url`."""
    url: str
    fields: dict[str, str]
    key: str
    bucket: str
    max_bytes: int


class Uploaded(BaseModel):
    bucket: str
    key: str
    size: int
    uri: str


class Sent(BaseModel):
    queue: str
    message_id: str


def object_key(filename: str) -> str:
    """`uploads/<name>`, with anything but letters, digits, dots, dashes and underscores replaced."""
    name = SAFE_NAME.sub("-", filename.replace("\\", "/").split("/")[-1]).strip(".-") or "file"
    return UPLOAD_PREFIX + name[:150]


class ResourceActions:
    def __init__(self, deploys: DeployService, session_for: Callable[[str], object],
                 account_of: Callable[[str], str]):
        # session_for(user): a boto3 Session through their InfraPilotAccess role (connections.py)
        self.deploys, self.session_for, self.account_of = deploys, session_for, account_of

    def _output(self, user: str, request_id: str, output: str, what: str) -> tuple[object, str]:
        """(session, value of `output`) for a live deploy in the user's connected account."""
        req = self.deploys.get(user, request_id)
        if req.target != "account":
            raise BadRequest(f"This works on {what} in your own AWS account, not in a sandbox.")
        if req.status != "deployed":
            raise ConflictError(f"It isn't live (it's {req.status}).")
        value = req.outputs.get(output)
        if not value:
            raise NotFound(f"This deploy has no {what}.")
        if self.account_of(user) != req.account_id:
            raise BadRequest(f"This is in AWS account {req.account_id}, but you're connected to another one now.")
        return self.session_for(user), value

    def upload_link(self, user: str, request_id: str, body: UploadIn) -> UploadTarget:
        session, bucket = self._output(user, request_id, "BucketName", "bucket")
        if not bucket.startswith(ACCOUNT_PREFIX):
            raise BadRequest("InfraPilot only puts files in its own infrapilot-* buckets.")
        key = object_key(body.filename)
        post = session.client("s3").generate_presigned_post(
            Bucket=bucket, Key=key, Conditions=[["content-length-range", 1, MAX_UPLOAD_BYTES]],
            ExpiresIn=UPLOAD_SECONDS)
        return UploadTarget(url=post["url"], fields=post["fields"], key=key, bucket=bucket,
                            max_bytes=MAX_UPLOAD_BYTES)

    def check_upload(self, user: str, request_id: str, body: UploadCheckIn) -> Uploaded:
        session, bucket = self._output(user, request_id, "BucketName", "bucket")
        if not body.key.startswith(UPLOAD_PREFIX) or object_key(body.key) != body.key:
            raise BadRequest("That isn't a file InfraPilot uploaded.")
        s3 = session.client("s3")
        try:
            head = s3.head_object(Bucket=bucket, Key=body.key)
        except s3.exceptions.ClientError as exc:
            raise NotFound("The file isn't in the bucket. Upload it again.") from exc
        return Uploaded(bucket=bucket, key=body.key, size=head["ContentLength"], uri=f"s3://{bucket}/{body.key}")

    def send_message(self, user: str, request_id: str, body: MessageIn) -> Sent:
        session, url = self._output(user, request_id, "QueueUrl", "queue")
        name = url.rstrip("/").rsplit("/", 1)[-1]
        if not name.startswith(ACCOUNT_PREFIX):
            raise BadRequest("InfraPilot only sends to its own infrapilot-* queues.")
        extra = {"MessageGroupId": "infrapilot-test"} if name.endswith(".fifo") else {}
        out = session.client("sqs").send_message(QueueUrl=url, MessageBody=body.body, **extra)
        return Sent(queue=name, message_id=out["MessageId"])
