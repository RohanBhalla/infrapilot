"""Slack "@infrapilot" (slack.py) against moto's in-memory DynamoDB and S3 (no AWS or Slack calls)."""

from __future__ import annotations

import hashlib
import hmac
import json

import boto3
import pytest
from moto import mock_aws

from infrapilot_api.dynamo import DynamoSessionStore
from infrapilot_api.message_jobs import MessageJobs
from infrapilot_api.rate_limit import RateLimiter
from infrapilot_api.schemas import Message, MessageOut
from infrapilot_api.slack import (SlackClient, SlackEvents, SlackReplies, format_reply, question, to_mrkdwn,
                                  verify)
from infrapilot_assistant.plan import Plan, PlanFile, Validation
from infrapilot_rag.models import Citation

SECRET, NOW = "8f742231b10e8888abcd99yyyzzz85a5", 1_765_000_000
BUCKET = "artifacts"


def sign(body: str, stamp: int = NOW, secret: str = SECRET) -> dict:
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{stamp}:{body}".encode(), hashlib.sha256).hexdigest()
    return {"X-Slack-Request-Timestamp": str(stamp), "X-Slack-Signature": sig}


def mention(text="<@U0BOT> how do I cache npm in GitHub Actions?", event_id="Ev1", ts="1765000000.000100",
            thread_ts=None, user="U123", **extra) -> str:
    event = {"type": "app_mention", "user": user, "text": text, "channel": "C42", "ts": ts, **extra}
    if thread_ts:
        event["thread_ts"] = thread_ts
    return json.dumps({"type": "event_callback", "team_id": "T9", "event_id": event_id, "event": event})


class FakeSlack:
    def __init__(self):
        self.posts = []

    def post(self, channel, thread_ts, text):
        self.posts.append((channel, thread_ts, text))


class FakeSqs:
    def __init__(self):
        self.events = []

    def send_message(self, QueueUrl, MessageBody):
        self.events.append(json.loads(MessageBody))


def reply(content="Use **actions/setup-node** with `cache: npm` [1].", type_="answer", plan=None, citations=None):
    return MessageOut(
        session_id="s1", type=type_, intent="qa", confidence=0.9, standalone_question="q", model="m",
        latency_ms=1200, cost_usd=0.001, plan=plan,
        message=Message(id="m1", role="assistant", content=content,
                        citations=citations if citations is not None else
                        [Citation(n=1, title="Caching dependencies", url="https://docs.github.com/cache",
                                  chunk_id="c1")]))


class FakeChat:
    def __init__(self, store):
        self.store, self.calls, self.fail = store, [], False

    def post_message(self, user, session_id, body):
        self.calls.append((user, session_id, body.content))
        if self.fail:
            raise RuntimeError("model timed out")
        return reply()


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
        slack, sqs, chat = FakeSlack(), FakeSqs(), FakeChat(store)
        jobs = MessageJobs(chat, BUCKET, "https://sqs/chat", s3=s3, sqs=sqs,
                           slack=SlackReplies(slack, "https://infrapilot.example"))
        events = SlackEvents(table, store, jobs, RateLimiter(table, clock=lambda: NOW), slack, lambda: SECRET,
                             clock=lambda: NOW)
        yield events, jobs, chat, slack, sqs, store


def send(events, body, **headers):
    return events.handle({**sign(body), **headers}, body)


# --- Signature ---------------------------------------------------------------------------------

def test_signature_checks_secret_body_and_age():
    body = mention()
    assert verify(SECRET, sign(body), body, now=NOW)
    assert verify(SECRET, {k.lower(): v for k, v in sign(body).items()}, body, now=NOW)  # header case
    assert not verify(SECRET, sign(body, secret="wrong"), body, now=NOW)
    assert not verify(SECRET, sign(body), body + " ", now=NOW)  # body changed after signing
    assert not verify(SECRET, sign(body, stamp=NOW - 301), body, now=NOW)  # a replay over 5 minutes old
    assert not verify(SECRET, {}, body, now=NOW)


def test_unsigned_requests_are_refused_and_nothing_is_queued(env):
    events, _, _, slack, sqs, _ = env
    status, out = events.handle(sign(mention(), secret="attacker"), mention())
    assert status == 401 and sqs.events == [] and slack.posts == []


def test_answers_slacks_url_check(env):
    events = env[0]
    body = json.dumps({"type": "url_verification", "challenge": "3eZbrw1aBm2rZgRNFdxV2595E9CY3gmdALWMmHkvFXO7"})
    assert send(events, body) == (200, {"challenge": "3eZbrw1aBm2rZgRNFdxV2595E9CY3gmdALWMmHkvFXO7"})


# --- Mentions ----------------------------------------------------------------------------------

def test_a_mention_is_queued_with_its_thread(env):
    events, _, _, slack, sqs, _ = env
    assert send(events, mention()) == (200, {"ok": True})
    [queued] = sqs.events
    assert queued["user"] == "slack-T9-U123"
    assert queued["body"]["content"] == "how do I cache npm in GitHub Actions?"  # the @mention removed
    assert queued["slack"] == {"channel": "C42", "thread_ts": "1765000000.000100"}
    assert slack.posts == []  # the reply comes from the worker


def test_slack_resending_an_event_queues_it_once(env):
    events, _, _, _, sqs, _ = env
    send(events, mention(event_id="Ev7"))
    send(events, mention(event_id="Ev7"), **{"X-Slack-Retry-Num": "1"})
    assert len(sqs.events) == 1


def test_bots_and_other_events_are_ignored(env):
    events, _, _, slack, sqs, _ = env
    send(events, mention(event_id="Ev2", bot_id="B1"))  # our own (or another bot's) message
    send(events, mention(event_id="Ev3", subtype="message_changed"))
    send(events, json.dumps({"type": "event_callback", "team_id": "T9", "event_id": "Ev4",
                             "event": {"type": "reaction_added"}}))
    assert sqs.events == [] and slack.posts == []


def test_an_empty_mention_gets_help_in_the_thread(env):
    events, _, _, slack, sqs, _ = env
    send(events, mention(text="<@U0BOT>"))
    assert sqs.events == [] and "Ask me about CI/CD and AWS" in slack.posts[0][2]


def test_one_thread_is_one_conversation(env):
    events, jobs, _, _, sqs, _ = env
    send(events, mention(event_id="Ev10", ts="100.1"))
    first = sqs.events[-1]
    jobs.process(first)  # the worker answers, which frees the conversation for the next message
    send(events, mention(text="<@U0BOT> and for pnpm?", event_id="Ev11", ts="100.9", thread_ts="100.1"))
    send(events, mention(event_id="Ev12", ts="200.1"))  # a new top-level mention: a new thread
    second, third = sqs.events[-2:]
    assert second["session_id"] == first["session_id"] and second["slack"]["thread_ts"] == "100.1"
    assert third["session_id"] != first["session_id"]


def test_each_slack_user_has_their_own_conversation(env):
    events, _, _, _, sqs, _ = env
    send(events, mention(event_id="Ev20", ts="300.1", user="UA"))
    send(events, mention(event_id="Ev21", ts="300.5", thread_ts="300.1", user="UB"))
    a, b = sqs.events
    assert a["user"] == "slack-T9-UA" and b["user"] == "slack-T9-UB" and a["session_id"] != b["session_id"]


def test_rate_limits_apply_and_are_explained_in_the_thread(env):
    events, _, _, slack, sqs, _ = env
    events.limits = RateLimiter(events.table, limits={"message": [(300, 1)]}, clock=lambda: NOW)
    send(events, mention(event_id="Ev30", ts="400.1"))
    send(events, mention(event_id="Ev31", ts="500.1"))
    assert len(sqs.events) == 1
    assert slack.posts[-1][1] == "500.1" and "limit of 1 messages per 5 minutes" in slack.posts[-1][2]


def test_a_second_message_while_one_runs_is_told_to_wait(env):
    events, _, _, slack, sqs, _ = env
    send(events, mention(event_id="Ev40", ts="600.1"))
    send(events, mention(event_id="Ev41", ts="600.2", thread_ts="600.1"))  # first still queued
    assert len(sqs.events) == 1 and "still working on your last message" in slack.posts[-1][2]


# --- The worker's reply ------------------------------------------------------------------------

def test_the_worker_posts_the_reply_in_the_thread(env):
    events, jobs, chat, slack, sqs, _ = env
    send(events, mention(event_id="Ev50", ts="700.1"))
    jobs.process(sqs.events[-1])
    [(channel, thread, text)] = slack.posts
    assert (channel, thread) == ("C42", "700.1")
    assert "*actions/setup-node*" in text  # **bold** became Slack bold
    assert "[1] <https://docs.github.com/cache|Caching dependencies>" in text
    assert chat.calls == [(sqs.events[-1]["user"], sqs.events[-1]["session_id"],
                           "how do I cache npm in GitHub Actions?")]


def test_a_failed_job_says_so_in_the_thread(env):
    events, jobs, chat, slack, sqs, _ = env
    chat.fail = True
    send(events, mention(event_id="Ev60", ts="800.1"))
    with pytest.raises(RuntimeError):
        jobs.process(sqs.events[-1])
    assert slack.posts == [("C42", "800.1", "Sorry, I couldn't finish that one. Please try again in a moment.")]


def test_web_messages_never_post_to_slack(env):
    _, jobs, _, slack, sqs, store = env
    session = store.create("web-user").id
    from infrapilot_api.schemas import MessageIn
    jobs.submit("web-user", session, MessageIn(content="hi"))
    jobs.process(sqs.events[-1])
    assert "slack" not in sqs.events[-1] and slack.posts == []


# --- Formatting --------------------------------------------------------------------------------

def test_question_text_is_cleaned_up():
    assert question("<@U0BOT> add CI for <https://github.com/a/b|github.com/a/b> &amp; deploy") == \
        "add CI for https://github.com/a/b & deploy"


def test_markdown_becomes_slack_mrkdwn():
    md = "## Steps\n- Use **setup-node**\n- See [the docs](https://x.dev/a)\n```yaml\nkey: **raw**\n```\na < b"
    out = to_mrkdwn(md)
    assert out.startswith("*Steps*\n• Use *setup-node*\n• See <https://x.dev/a|the docs>")
    assert "```yaml\nkey: **raw**\n```" in out  # code blocks untouched
    assert out.endswith("a &lt; b")  # Slack's control characters escaped


def test_generated_files_are_shown_with_a_link_to_the_web_app():
    plan = Plan(intent="cicd_github_actions", params={}, summary="CI",
                files=[PlanFile(path=".github/workflows/ci.yml", content="name: ci\n" + "x" * 2000)],
                validations=[Validation(tool="actionlint", status="fail", findings=["bad"])])
    out = format_reply(reply("Here's your workflow.", type_="ready", plan=plan, citations=[]),
                       "https://infrapilot.example")
    assert "*Generated files (1)*" in out and "`.github/workflows/ci.yml`" in out
    assert "… (cut short)" in out  # long files are trimmed in the thread
    assert "1 check(s) failed" in out
    assert "<https://infrapilot.example|InfraPilot>" in out


def test_very_long_replies_are_cut_with_a_pointer():
    out = format_reply(reply("word " * 2000, citations=[]), "https://infrapilot.example")
    assert len(out) < 4100 and out.endswith("<https://infrapilot.example|InfraPilot>)")


# --- Slack's API -------------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, body):
        self.body = body

    def read(self):
        return json.dumps(self.body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_client_posts_in_the_thread_with_the_bot_token():
    sent = []

    def opener(req, timeout):
        sent.append(req)
        return FakeResponse({"ok": True})

    reads = []
    client = SlackClient(lambda: reads.append(1) or "xoxb-test", opener=opener)
    client.post("C42", "1.2", "hi")
    client.post("C42", "1.2", "again")
    req = sent[0]
    assert req.full_url == "https://slack.com/api/chat.postMessage"
    assert req.get_header("Authorization") == "Bearer xoxb-test"
    assert json.loads(req.data) == {"channel": "C42", "thread_ts": "1.2", "text": "hi", "unfurl_links": False}
    assert reads == [1]  # the token is read once


def test_client_raises_when_slack_says_no():
    client = SlackClient(lambda: "xoxb", opener=lambda req, timeout: FakeResponse({"ok": False,
                                                                                   "error": "not_in_channel"}))
    with pytest.raises(RuntimeError, match="not_in_channel"):
        client.post("C42", "1.2", "hi")
