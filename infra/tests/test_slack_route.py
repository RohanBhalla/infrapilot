"""Slack "@infrapilot" in the chat stack: off by default, on with `-c slack=true`."""

import json

import aws_cdk as cdk
from aws_cdk.assertions import Template

from infrapilot_infra.chat_stack import SLACK_BOT_TOKEN_PARAM, SLACK_SIGNING_SECRET_PARAM, ChatStack

KB_ARN = "arn:aws:bedrock:us-east-1:123456789012:knowledge-base/KB123"


def synth(tmp_path, **context):
    dist = tmp_path / "dist"
    dist.mkdir(exist_ok=True)
    (dist / "index.html").write_text("<!doctype html>")
    app = cdk.App(context={"aws:cdk:bundling-stacks": [], **context})  # don't pip-install in unit tests
    stack = ChatStack(app, "Test", frontend_dist=dist, knowledge_base_id="KB123", knowledge_base_arn=KB_ARN,
                      env=cdk.Environment(account="123456789012", region="us-east-1"))
    return Template.from_stack(stack)


def routes(t):
    return {r["Properties"]["RouteKey"]: r["Properties"] for r in t.find_resources("AWS::ApiGatewayV2::Route").values()}


def functions(t):
    return {f["Properties"]["Handler"]: f["Properties"] for f in t.find_resources("AWS::Lambda::Function").values()
            if "Handler" in f["Properties"]}


def test_slack_is_off_by_default(tmp_path):
    t = synth(tmp_path)
    assert "POST /slack/events" not in routes(t)
    assert "SLACK_BOT_TOKEN_PARAM" not in json.dumps(t.to_json())


def test_slack_route_uses_slacks_signature_not_cognito(tmp_path):
    found = routes(synth(tmp_path, slack="true"))
    slack = found["POST /slack/events"]
    assert slack.get("AuthorizationType", "NONE") == "NONE"  # Slack signs requests; checked in slack.py
    assert found["POST /sessions/{session_id}/messages"]["AuthorizationType"] == "JWT"  # the rest still need Cognito


def test_api_reads_both_secrets_and_the_worker_only_the_bot_token(tmp_path):
    t = synth(tmp_path, slack="true")
    fns = functions(t)
    api, worker = fns["infrapilot_api.lambda_handler.lambda_handler"], fns["infrapilot_api.message_jobs.handler"]
    for fn in (api, worker):
        env = fn["Environment"]["Variables"]
        assert env["SLACK_BOT_TOKEN_PARAM"] == SLACK_BOT_TOKEN_PARAM
        assert env["INFRAPILOT_SITE_URL"]  # linked from replies
    policies = json.dumps(t.find_resources("AWS::IAM::Policy"))
    assert "parameter/infrapilot/slack-signing-secret" in policies
    assert "parameter/infrapilot/slack-bot-token" in policies
    worker_role = worker["Role"]["Fn::GetAtt"][0]
    worker_policies = [p for p in t.find_resources("AWS::IAM::Policy").values()
                       if {"Ref": worker_role} in p["Properties"]["Roles"]]
    worker_text = json.dumps(worker_policies)
    assert "slack-bot-token" in worker_text and "slack-signing-secret" not in worker_text
    assert SLACK_SIGNING_SECRET_PARAM.startswith("/infrapilot/")
