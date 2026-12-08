"""Actions on resources in the user's own account (TA feedback step 5): upload a file to their bucket,
send a test message to their queue, and "what's in my account?" in the chat. AWS is moto; the
user's role session is a plain boto3 Session."""

from __future__ import annotations

import boto3
import pytest
from moto import mock_aws

from infrapilot_api.actions import MessageIn, ResourceActions, UploadCheckIn, UploadIn, object_key
from infrapilot_api.deploys import ConflictError
from infrapilot_api.service import BadRequest, ChatService, NotFound
from infrapilot_api.sessions import InMemorySessionStore
from infrapilot_assistant.generators import generate

from test_account_deploys import ACCOUNT, service

REGION = "us-east-1"


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    with mock_aws():
        yield boto3.Session(region_name=REGION)


def deployed(svc, intent, outputs):
    svc.plans.save("alice", "s2", intent, generate(intent, {"cost_ack": True}, {}))
    req = svc.create("alice", "s2", intent, target="account")
    return svc.requests.transition(req.id, {"pending"}, status="deployed", outputs=outputs)


def actions(svc, session, account=ACCOUNT):
    return ResourceActions(svc, lambda user: session, lambda user: account)


def test_a_file_goes_straight_to_the_users_bucket(aws):
    s3 = aws.client("s3")
    s3.create_bucket(Bucket="infrapilot-abcdefghij-bucket-1")
    svc = service()
    req = deployed(svc, "create_s3_bucket", {"BucketName": "infrapilot-abcdefghij-bucket-1"})
    act = actions(svc, aws)

    link = act.upload_link("alice", req.id, UploadIn(filename="../My Report (final).pdf"))
    assert link.key == "uploads/My-Report-final-.pdf" and link.bucket == "infrapilot-abcdefghij-bucket-1"
    assert link.fields["key"] == link.key and "policy" in link.fields  # a presigned POST with a size limit

    with pytest.raises(NotFound, match="isn't in the bucket"):
        act.check_upload("alice", req.id, UploadCheckIn(key=link.key))
    s3.put_object(Bucket=link.bucket, Key=link.key, Body=b"hello")  # what the browser's POST does
    got = act.check_upload("alice", req.id, UploadCheckIn(key=link.key))
    assert got.size == 5 and got.uri == "s3://infrapilot-abcdefghij-bucket-1/uploads/My-Report-final-.pdf"

    with pytest.raises(BadRequest, match="isn't a file InfraPilot uploaded"):
        act.check_upload("alice", req.id, UploadCheckIn(key="secrets/key.pem"))


def test_a_test_message_goes_to_the_users_queue(aws):
    sqs = aws.client("sqs")
    url = sqs.create_queue(QueueName="infrapilot-abcdefghij-Queue-1")["QueueUrl"]
    fifo = sqs.create_queue(QueueName="infrapilot-abcdefghij-Queue-2.fifo",
                            Attributes={"FifoQueue": "true", "ContentBasedDeduplication": "true"})["QueueUrl"]
    svc = service()
    act = actions(svc, aws)

    sent = act.send_message("alice", deployed(svc, "create_sqs_queue", {"QueueUrl": url}).id, MessageIn())
    assert sent.queue == "infrapilot-abcdefghij-Queue-1"
    body = sqs.receive_message(QueueUrl=url)["Messages"][0]["Body"]
    assert body == "Hello from InfraPilot"

    act.send_message("alice", deployed(svc, "create_sqs_queue", {"QueueUrl": fifo}).id, MessageIn(body="in order"))
    assert sqs.receive_message(QueueUrl=fifo)["Messages"][0]["Body"] == "in order"  # FIFO needs a group id


def test_actions_only_on_the_users_own_live_infrapilot_resources(aws):
    svc = service()
    act = actions(svc, aws)
    with pytest.raises(NotFound):  # someone else's request looks like none
        act.send_message("bob", deployed(svc, "create_sqs_queue", {"QueueUrl": "https://q/infrapilot-x"}).id,
                         MessageIn())
    with pytest.raises(BadRequest, match="infrapilot-"):
        act.send_message("alice", deployed(svc, "create_sqs_queue", {"QueueUrl": "https://q/prod-orders"}).id,
                         MessageIn())
    with pytest.raises(NotFound, match="no queue"):
        act.send_message("alice", deployed(svc, "create_s3_bucket", {"BucketName": "infrapilot-b"}).id, MessageIn())

    req = deployed(svc, "create_sqs_queue", {"QueueUrl": "https://q/infrapilot-x"})
    svc.requests.transition(req.id, {"deployed"}, status="tearing_down")
    with pytest.raises(ConflictError, match="isn't live"):
        act.send_message("alice", req.id, MessageIn())

    sandbox = svc.create("alice", "s1", "m1")
    with pytest.raises(BadRequest, match="not in a sandbox"):
        act.send_message("alice", sandbox.id, MessageIn())

    moved = actions(svc, aws, account="111122223333")  # the user connected another account since
    with pytest.raises(BadRequest, match="another one"):
        moved.send_message("alice", deployed(svc, "create_sqs_queue", {"QueueUrl": "https://q/infrapilot-x"}).id,
                           MessageIn())


def test_object_keys_stay_under_uploads():
    assert object_key("photo.jpg") == "uploads/photo.jpg"
    assert object_key("C:\\Users\\me\\a b.txt") == "uploads/a-b.txt"
    assert object_key("...") == "uploads/file"


def test_the_chat_lists_what_is_in_the_users_account():
    svc = service()
    chat = ChatService(InMemorySessionStore(), lambda: None, lambda llm: None, deploys=svc)
    assert "nothing from InfraPilot in your AWS account" in chat._resources("alice")

    deployed(svc, "create_sqs_queue", {"QueueUrl": "https://sqs/infrapilot-q", "QueueArn": "arn:x"})
    svc.create("alice", "s1", "m1")  # a sandbox: not listed
    text = chat._resources("alice")
    assert f"In your AWS account ({ACCOUNT})" in text and "**SQS queue**" in text
    assert "QueueUrl: `https://sqs/infrapilot-q`" in text and "QueueArn" not in text
    assert "Send a test message" in text
