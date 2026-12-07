"""Background chat jobs (message_jobs.py) against moto's in-memory DynamoDB and S3 (no AWS calls)."""

from __future__ import annotations

import json
import time

import boto3
import pytest
from moto import mock_aws
from pydantic import BaseModel

from infrapilot_api.dynamo import DynamoSessionStore
from infrapilot_api.message_jobs import MessageBusy, MessageJobs
from infrapilot_api.schemas import MessageIn
from infrapilot_api.service import NotFound, Unavailable

BUCKET = "artifacts"


class Reply(BaseModel):
    text: str


class FakeChat:
    def __init__(self, store):
        self.store, self.calls, self.fail = store, [], False

    def post_message(self, user, session_id, body):
        self.calls.append((user, session_id, body.content))
        if self.fail:
            raise RuntimeError("model timed out")
        return Reply(text=f"reply to {body.content}")


class FakeSqs:
    def __init__(self, fail=False):
        self.events, self.fail = [], fail

    def send_message(self, QueueUrl, MessageBody):
        if self.fail:
            raise RuntimeError("send failed")
        self.events.append(json.loads(MessageBody))


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        table = boto3.resource("dynamodb").create_table(
            TableName="sessions", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                                  {"AttributeName": "SK", "AttributeType": "S"}])
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket=BUCKET)
        store = DynamoSessionStore("sessions", table=table)
        chat, invoker = FakeChat(store), FakeSqs()
        jobs = MessageJobs(chat, BUCKET, "https://sqs/chat", s3=s3, sqs=invoker)
        yield jobs, chat, invoker, store.create("alice").id


def test_a_message_runs_in_the_background_and_the_reply_can_be_read(env):
    jobs, chat, invoker, sid = env
    job = jobs.submit("alice", sid, MessageIn(content="hi"))
    assert job["status"] == "pending" and jobs.get("alice", sid, job["id"])["status"] == "pending"
    jobs.process(invoker.events[0])
    got = jobs.get("alice", sid, job["id"])
    assert got["status"] == "complete" and got["result"] == {"text": "reply to hi"}
    assert chat.calls == [("alice", sid, "hi")]


def test_a_second_message_waits_until_the_first_is_done(env):
    jobs, _, invoker, sid = env
    jobs.submit("alice", sid, MessageIn(content="one"))
    with pytest.raises(MessageBusy):
        jobs.submit("alice", sid, MessageIn(content="two"))
    jobs.process(invoker.events[0])
    assert jobs.submit("alice", sid, MessageIn(content="two"))["status"] == "pending"  # lock released


def test_a_duplicate_delivery_is_processed_once(env):
    jobs, chat, invoker, sid = env
    jobs.submit("alice", sid, MessageIn(content="hi"))
    jobs.process(invoker.events[0])
    jobs.process(invoker.events[0])
    assert len(chat.calls) == 1


def test_a_failure_is_recorded_raised_and_releases_the_lock(env):
    jobs, chat, invoker, sid = env
    chat.fail = True
    job = jobs.submit("alice", sid, MessageIn(content="hi"))
    with pytest.raises(RuntimeError):  # so the Lambda's Errors metric (and the ChatErrors alarm) see it
        jobs.process(invoker.events[0])
    assert jobs.get("alice", sid, job["id"])["status"] == "failed"
    assert jobs.submit("alice", sid, MessageIn(content="again"))["status"] == "pending"


def test_a_job_past_its_deadline_shows_failed_and_is_not_started(env, monkeypatch):
    jobs, chat, invoker, sid = env
    job = jobs.submit("alice", sid, MessageIn(content="hi"))
    later = time.time() + 700  # past the 10-minute job deadline
    monkeypatch.setattr(time, "time", lambda: later)
    assert jobs.get("alice", sid, job["id"])["status"] == "failed"
    jobs.process(invoker.events[0])  # the event arrived too late: ignored
    assert chat.calls == []
    assert jobs.submit("alice", sid, MessageIn(content="again"))["status"] == "pending"  # stale lock expired


def test_if_the_message_cannot_be_queued_the_job_fails_and_the_lock_is_released(env):
    jobs, _, _, sid = env
    jobs.sqs = FakeSqs(fail=True)
    with pytest.raises(Unavailable):
        jobs.submit("alice", sid, MessageIn(content="hi"))
    jobs.sqs = FakeSqs()
    assert jobs.submit("alice", sid, MessageIn(content="hi"))["status"] == "pending"


def test_users_cannot_see_each_others_jobs_or_sessions(env):
    jobs, _, _, sid = env
    job = jobs.submit("alice", sid, MessageIn(content="hi"))
    with pytest.raises(NotFound):
        jobs.get("bob", sid, job["id"])
    with pytest.raises(NotFound):
        jobs.submit("bob", sid, MessageIn(content="hi"))
    with pytest.raises(NotFound):
        jobs.get("alice", sid, "../../etc")  # not a job id


def test_the_worker_reads_jobs_from_sqs_records(env, monkeypatch):
    from infrapilot_api import message_jobs

    jobs, chat, invoker, sid = env
    job = jobs.submit("alice", sid, MessageIn(content="hi"))
    monkeypatch.setenv("ARTIFACTS_BUCKET", BUCKET)
    import sys
    import types
    fake = types.ModuleType("infrapilot_api.lambda_handler")
    fake.chat = chat
    monkeypatch.setitem(sys.modules, "infrapilot_api.lambda_handler", fake)
    monkeypatch.setattr(message_jobs.boto3, "client", lambda name: jobs.s3)
    message_jobs.handler({"Records": [{"body": json.dumps(invoker.events[0])}]}, None)
    assert jobs.get("alice", sid, job["id"])["status"] == "complete"
