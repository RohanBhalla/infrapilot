"""Emails to users when their deploy request changes (notifier.py). Fake Cognito and SES, no AWS."""

from __future__ import annotations

import json

import pytest
from boto3.dynamodb.types import TypeSerializer

from infrapilot_api.notifier import Notifier, email, what_changed

_ser = TypeSerializer().serialize
SITE = "https://infrapilot.example"


def image(**fields) -> dict:
    return {k: _ser(v) for k, v in fields.items()}


def record(old: dict, new: dict, event="MODIFY") -> dict:
    return {"eventName": event, "dynamodb": {"OldImage": image(**old), "NewImage": image(**new)}}


def req(status="deployed", **extra) -> dict:
    return {"id": "abc123defg", "user_id": "sub-alice", "summary": "Static site on S3 + CloudFront",
            "intent": "deploy_static_site", "status": status, "target": "sandbox",
            "teardown_at": "2026-12-11T21:30:00+00:00", "outputs": json.dumps({"SiteUrl": "https://d1.cloudfront.net"}),
            **extra}


class FakeCognito:
    def __init__(self, users=None):
        self.users = users if users is not None else {"sub-alice": {"email": "alice@example.com",
                                                                   "email_verified": "true"}}
        self.calls = []

    def list_users(self, UserPoolId, Filter, Limit):
        self.calls.append(Filter)
        sub = Filter.split('"')[1]
        attrs = self.users.get(sub)
        return {"Users": [{"Attributes": [{"Name": k, "Value": v} for k, v in attrs.items()]}] if attrs else []}


class FakeSes:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def send_email(self, FromEmailAddress, Destination, Content):
        if self.fail:
            raise RuntimeError("Email address is not verified")
        self.sent.append({"from": FromEmailAddress, "to": Destination["ToAddresses"],
                          "subject": Content["Simple"]["Subject"]["Data"],
                          "body": Content["Simple"]["Body"]["Text"]["Data"]})


@pytest.fixture
def notifier():
    return Notifier("pool-1", "infrapilot@example.com", SITE, cognito=FakeCognito(), ses=FakeSes())


# --- Which changes send an email ---------------------------------------------------------------

@pytest.mark.parametrize("before,after", [("deploying", "deployed"), ("deploying", "failed"),
                                          ("previewing", "review"), ("tearing_down", "torn_down")])
def test_status_changes_worth_knowing_send_one_email(notifier, before, after):
    assert notifier.handle(record(req(before), req(after))) == after
    [sent] = notifier.ses.sent
    assert sent["to"] == ["alice@example.com"] and sent["from"] == "infrapilot@example.com"


@pytest.mark.parametrize("before,after", [("pending", "deploying"), ("deployed", "tearing_down"),
                                          ("deployed", "deployed")])
def test_steps_in_between_send_nothing(notifier, before, after):
    assert notifier.handle(record(req(before), req(after))) is None and notifier.ses.sent == []


def test_new_requests_and_locks_send_nothing(notifier):
    assert notifier.handle(record({}, req("pending"), event="INSERT")) is None
    lock = {"id": "ACTIVE#sub-alice", "request_id": "abc123defg"}  # the one-sandbox lock has no user_id
    assert notifier.handle(record(lock, {**lock, "request_id": "zzz"})) is None
    assert notifier.ses.sent == []


def test_the_janitors_mark_sends_the_expiry_warning_once(notifier):
    before, after = req(), req(expiry_warned_at="2026-12-11T20:45:00+00:00")
    assert notifier.handle(record(before, after)) == "expiring"
    assert notifier.handle(record(after, {**after, "updated_at": "later"})) is None  # already warned
    assert len(notifier.ses.sent) == 1 and "ends within the hour" in notifier.ses.sent[0]["subject"]


# --- Who gets it -------------------------------------------------------------------------------

def test_slack_users_and_unknown_users_are_skipped(notifier):
    assert notifier.handle(record(req("deploying", user_id="slack-T9-U1"), req("deployed", user_id="slack-T9-U1"))) is None
    assert notifier.handle(record(req("deploying", user_id="sub-gone"), req("deployed", user_id="sub-gone"))) is None
    assert notifier.ses.sent == [] and notifier.cognito.calls == ['sub = "sub-gone"']  # Slack isn't even looked up


def test_an_unverified_email_is_not_used():
    n = Notifier("pool", "from@example.com", cognito=FakeCognito({"sub-alice": {"email": "a@x.com",
                                                                               "email_verified": "false"}}),
                 ses=FakeSes())
    assert n.handle(record(req("deploying"), req("deployed"))) is None and n.ses.sent == []


def test_a_failed_send_raises_so_lambda_retries_it():
    n = Notifier("pool", "from@example.com", cognito=FakeCognito(), ses=FakeSes(fail=True))
    with pytest.raises(RuntimeError, match="not verified"):
        n.handle(record(req("deploying"), req("deployed")))


# --- What it says ------------------------------------------------------------------------------

def test_deployed_email_has_the_outputs_and_when_it_ends():
    subject, body = email("deployed", req(), SITE)
    assert subject == "InfraPilot: your sandbox is live"
    assert "SiteUrl: https://d1.cloudfront.net" in body and "21:30 UTC on Dec 11" in body
    assert f"Open InfraPilot, then Deploys, to see it: {SITE}" in body


def test_failed_email_gives_the_reason():
    subject, body = email("failed", req("failed", error="The container kept stopping: exit code 1"))
    assert subject == "InfraPilot: your sandbox failed"
    assert "Reason: The container kept stopping: exit code 1" in body and "deleted automatically" in body


def test_own_account_emails_talk_about_their_account():
    subject, body = email("deployed", req(target="account", teardown_at=None))
    assert subject == "InfraPilot: your deploy to your AWS account is live" and "deleted automatically" not in body
    subject, body = email("review", req("review", target="account"))
    assert subject == "InfraPilot: your change preview is ready" and "Nothing has been created yet" in body


def test_a_missing_teardown_time_still_reads_well():
    _, body = email("expiring", req(teardown_at=None))
    assert "deleted at the end of its 4 hours" in body
