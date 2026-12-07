"""Alarms, alerts, budget and dashboard (monitoring.py), checked on the synthesized template."""

import aws_cdk as cdk
from aws_cdk.assertions import Annotations, Match, Template

from infrapilot_infra.chat_stack import ChatStack

KB_ARN = "arn:aws:bedrock:us-east-1:123456789012:knowledge-base/KB123"
ALARMS = {"ChatErrors", "ValidatorErrors", "OpsErrors", "JanitorErrors", "DeployFailed", "TeardownFailed",
          "ApiServerErrors", "ChatThrottled", "ApiSlow", "ChatDeadLetters"}


def synth(tmp_path, **context):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html>")
    app = cdk.App(context={"aws:cdk:bundling-stacks": [], **context})  # don't pip-install in unit tests
    stack = ChatStack(app, "Test", frontend_dist=dist, knowledge_base_id="KB123", knowledge_base_arn=KB_ARN,
                      env=cdk.Environment(account="123456789012", region="us-east-1"))
    return stack, Template.from_stack(stack)


def alarms(t):
    return {logical: a["Properties"] for logical, a in t.find_resources("AWS::CloudWatch::Alarm").items()}


def test_ten_alarms_all_email_the_alert_topic(tmp_path):
    _, t = synth(tmp_path, alertEmail="team@example.com")
    found = alarms(t)
    assert len(found) == 10  # CloudWatch's free tier covers 10
    assert {name for name in ALARMS if any(name in logical for logical in found)} == ALARMS
    topic = next(iter(t.find_resources("AWS::SNS::Topic")))
    assert all(a["AlarmActions"] == [{"Ref": topic}] for a in found.values())
    assert all(a["TreatMissingData"] == "notBreaching" for a in found.values())  # quiet hours aren't alarms
    t.has_resource_properties("AWS::SNS::Subscription", {"Protocol": "email", "Endpoint": "team@example.com"})


def functions(t):
    """Logical ids of the API function and the background worker."""
    return [logical for logical, f in t.find_resources("AWS::Lambda::Function").items()
            if f["Properties"].get("Handler") in ("infrapilot_api.lambda_handler.lambda_handler",
                                              "infrapilot_api.message_jobs.handler")]


def test_alarms_watch_the_right_things(tmp_path):
    _, t = synth(tmp_path, alertEmail="team@example.com")
    found = alarms(t)

    def one(name):
        return next(a for logical, a in found.items() if name in logical)

    # The chat alarms add up the API function and the background worker.
    for name, metric in (("ChatErrors", "Errors"), ("ChatThrottled", "Throttles")):
        parts = [m["MetricStat"]["Metric"] for m in one(name)["Metrics"] if "MetricStat" in m]
        assert [p["MetricName"] for p in parts] == [metric, metric]
        assert {str(p["Dimensions"][0]["Value"]) for p in parts} == {
            "{'Ref': '" + f + "'}" for f in functions(t)}
    assert one("ChatDeadLetters")["MetricName"] == "ApproximateNumberOfMessagesVisible"
    assert one("JanitorErrors")["MetricName"] == "Errors" and one("JanitorErrors")["Period"] == 3600
    assert one("DeployFailed")["MetricName"] == "ExecutionsFailed"
    assert one("ApiServerErrors")["MetricName"] == "5xx" and one("ApiServerErrors")["Threshold"] == 5
    slow = one("ApiSlow")
    assert slow["MetricName"] == "Latency" and slow["ExtendedStatistic"] == "p95" and slow["Threshold"] == 20000


def test_budget_emails_at_50_80_and_100_percent(tmp_path):
    _, t = synth(tmp_path, alertEmail="team@example.com", monthlyBudgetUsd="25")
    t.has_resource_properties("AWS::Budgets::Budget", {
        "Budget": Match.object_like({"BudgetType": "COST", "TimeUnit": "MONTHLY",
                                     "BudgetLimit": {"Amount": 25, "Unit": "USD"}})})
    budget = next(iter(t.find_resources("AWS::Budgets::Budget").values()))["Properties"]
    alerts = [(n["Notification"]["NotificationType"], n["Notification"]["Threshold"])
              for n in budget["NotificationsWithSubscribers"]]
    assert alerts == [("ACTUAL", 50), ("ACTUAL", 80), ("ACTUAL", 100), ("FORECASTED", 100)]


def test_without_an_email_there_is_no_budget_and_a_warning(tmp_path):
    stack, t = synth(tmp_path)
    t.resource_count_is("AWS::Budgets::Budget", 0)
    t.resource_count_is("AWS::SNS::Subscription", 0)
    assert len(alarms(t)) == 10  # the alarms still exist and show in the console
    Annotations.from_stack(stack).has_warning("*", Match.string_like_regexp("alertEmail"))


def test_dashboard_is_created(tmp_path):
    _, t = synth(tmp_path)
    t.has_resource_properties("AWS::CloudWatch::Dashboard", {"DashboardName": "InfraPilot"})
