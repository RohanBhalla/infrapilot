"""Emails to users about their requests (api notifier.py): off by default, on with `-c notifyFrom=...`."""

import json

import aws_cdk as cdk
from aws_cdk.assertions import Template

from infrapilot_infra.chat_stack import ChatStack

KB_ARN = "arn:aws:bedrock:us-east-1:123456789012:knowledge-base/KB123"


def synth(tmp_path, **context):
    dist = tmp_path / "dist"
    dist.mkdir(exist_ok=True)
    (dist / "index.html").write_text("<!doctype html>")
    app = cdk.App(context={"aws:cdk:bundling-stacks": [], **context})  # don't pip-install in unit tests
    stack = ChatStack(app, "Test", frontend_dist=dist, knowledge_base_id="KB123", knowledge_base_arn=KB_ARN,
                      env=cdk.Environment(account="123456789012", region="us-east-1"))
    return Template.from_stack(stack)


def of_type(t, kind):
    return [r["Properties"] for r in t.find_resources(kind).values()]


def requests_table(t):
    return next(p for p in of_type(t, "AWS::DynamoDB::Table") if p["KeySchema"][0]["AttributeName"] == "id")


def test_emails_are_off_by_default(tmp_path):
    t = synth(tmp_path)
    assert "StreamSpecification" not in requests_table(t)
    assert of_type(t, "AWS::SES::EmailIdentity") == []
    assert "infrapilot_api.notifier.handler" not in json.dumps(t.to_json())


def test_on_the_requests_stream_feeds_the_notifier_one_change_at_a_time(tmp_path):
    t = synth(tmp_path, notifyFrom="team@example.com")
    assert requests_table(t)["StreamSpecification"] == {"StreamViewType": "NEW_AND_OLD_IMAGES"}
    [sender] = of_type(t, "AWS::SES::EmailIdentity")
    assert sender["EmailIdentity"] == "team@example.com"
    [fn] = [p for p in of_type(t, "AWS::Lambda::Function") if p.get("Handler") == "infrapilot_api.notifier.handler"]
    assert fn["Environment"]["Variables"]["NOTIFY_FROM"] == "team@example.com"
    assert {"USER_POOL_ID", "INFRAPILOT_SITE_URL"} <= fn["Environment"]["Variables"].keys()
    [mapping] = [p for p in of_type(t, "AWS::Lambda::EventSourceMapping") if "StartingPosition" in p]
    assert mapping["BatchSize"] == 1 and mapping["MaximumRetryAttempts"] == 2
    assert "MODIFY" in json.dumps(mapping["FilterCriteria"])  # only changes, not new requests


def test_the_notifier_can_only_look_up_users_and_send_email(tmp_path):
    t = synth(tmp_path, notifyFrom="team@example.com")
    policies = json.dumps(of_type(t, "AWS::IAM::Policy"))
    assert "cognito-idp:ListUsers" in policies and "ses:SendEmail" in policies
    names = [a["AlarmDescription"] for a in of_type(t, "AWS::CloudWatch::Alarm")]
    assert any("user emails failed" in n for n in names)
