"""Alarms, email alerts, a cost budget and a dashboard for the chat app (plan C16).

Every alarm sends to one SNS topic. Deploy with `-c alertEmail=you@example.com` and that address
gets the alerts (AWS emails a confirmation link first) and the monthly budget is created too; set
`-c monthlyBudgetUsd=30` to change the budget. Cost: the 10 alarms and the dashboard fit in
CloudWatch's free tier (10 alarms, 3 dashboards); the budget and SNS email are free.
"""

from __future__ import annotations

from aws_cdk import Annotations, Duration, Stack
from aws_cdk import aws_budgets as budgets
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from constructs import Construct

FIVE_MIN = Duration.minutes(5)
BUDGET_ALERTS = [("ACTUAL", 50), ("ACTUAL", 80), ("ACTUAL", 100), ("FORECASTED", 100)]


class Monitoring(Construct):
    def __init__(self, scope: Construct, construct_id: str, *, chat_fn, validator, ops, janitor,
                 deploy, teardown, api, worker=None, dead_letters=None, notifier=None) -> None:
        super().__init__(scope, construct_id)
        stack = Stack.of(self)
        email = stack.node.try_get_context("alertEmail")
        budget_usd = float(stack.node.try_get_context("monthlyBudgetUsd") or 30)

        self.topic = sns.Topic(self, "Alerts", display_name="InfraPilot alerts")
        if email:
            self.topic.add_subscription(subs.EmailSubscription(email))
        else:
            Annotations.of(self).add_warning(
                "No alertEmail set, so the alarms have nowhere to send email and no budget is created. "
                "Deploy with -c alertEmail=you@example.com.")

        # Chat runs in two functions: the API (short requests) and the background worker (each message).
        # One alarm watches both, so we stay within the free 10 alarms.
        chat_fns = [chat_fn] + ([worker] if worker else [])

        def total(name: str, metrics: list) -> cw.IMetric:
            if len(metrics) == 1:
                return metrics[0]
            return cw.MathExpression(expression="+".join(f"m{i}" for i in range(len(metrics))), label=name,
                                     using_metrics={f"m{i}": m for i, m in enumerate(metrics)}, period=FIVE_MIN)

        def alarm(name: str, metric: cw.IMetric, threshold: float, what: str) -> cw.Alarm:
            a = cw.Alarm(self, name, metric=metric, threshold=threshold, evaluation_periods=1,
                         comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                         treat_missing_data=cw.TreatMissingData.NOT_BREACHING,  # no traffic isn't a problem
                         alarm_description=f"InfraPilot: {what}")
            a.add_alarm_action(cw_actions.SnsAction(self.topic))
            return a

        # Reliability: a function crashed or timed out, or a sandbox workflow failed. The chat and the
        # validator need 3 in 5 minutes, so one blip doesn't email anyone; the rest alarm on the first.
        alarm("ChatErrors", total("Chat errors", [f.metric_errors(period=FIVE_MIN) for f in chat_fns]), 3,
              "the chat Lambdas (API or worker) failed or timed out 3+ times in 5 minutes")
        alarm("ValidatorErrors", validator.metric_errors(period=FIVE_MIN), 3,
              "the file checker failed 3+ times in 5 minutes")
        alarm("OpsErrors", ops.metric_errors(period=FIVE_MIN), 1, "the sandbox ops Lambda failed")
        # The janitor runs hourly and fails its run when any clean-up failed (api janitor.py).
        alarm("JanitorErrors", janitor.metric_errors(period=Duration.hours(1)), 1,
              "the janitor couldn't clean up a sandbox, so one may still be running and costing money")
        if notifier is not None:  # only when user emails are on (-c notifyFrom); the 11th alarm, ~$0.10/month
            alarm("NotifierErrors", notifier.metric_errors(period=FIVE_MIN), 3,
                  "user emails failed 3+ times in 5 minutes (SES sender or recipient not verified?)")
        alarm("DeployFailed", deploy.metric_failed(period=FIVE_MIN), 1, "a sandbox deploy workflow failed")
        alarm("TeardownFailed", teardown.metric_failed(period=FIVE_MIN), 1,
              "a sandbox teardown failed, so a sandbox may still be running and costing money")
        alarm("ApiServerErrors", api.metric_server_error(period=FIVE_MIN), 5,
              "the API returned 5+ server errors (5xx) in 5 minutes")

        # A chat message failed twice and was moved to the dead-letter queue.
        if dead_letters is not None:
            alarm("ChatDeadLetters", dead_letters.metric_approximate_number_of_messages_visible(
                period=FIVE_MIN, statistic="Maximum"), 1, "a chat message failed twice and is in the dead-letter queue")

        # Scalability: the account runs at most 10 Lambdas at once, so a throttle means a user was turned away.
        alarm("ChatThrottled", total("Chat throttles", [f.metric_throttles(period=FIVE_MIN) for f in chat_fns]), 1,
              "a chat Lambda (API or worker) was throttled (it hit the account's concurrency limit)")

        # Latency: the slowest 5% of API replies take over 20 s (API Gateway's hard limit is 30 s).
        alarm("ApiSlow", api.metric_latency(period=FIVE_MIN, statistic="p95"), 20_000,
              "p95 API latency is over 20 seconds")

        # Cost: a monthly budget, with email at 50%, 80% and 100% of actual spend and 100% of forecast.
        if email:
            subscriber = [budgets.CfnBudget.SubscriberProperty(subscription_type="EMAIL", address=email)]
            budgets.CfnBudget(
                self, "MonthlyBudget",
                budget=budgets.CfnBudget.BudgetDataProperty(
                    budget_name="infrapilot-monthly", budget_type="COST", time_unit="MONTHLY",
                    budget_limit=budgets.CfnBudget.SpendProperty(amount=budget_usd, unit="USD")),
                notifications_with_subscribers=[
                    budgets.CfnBudget.NotificationWithSubscribersProperty(
                        notification=budgets.CfnBudget.NotificationProperty(
                            notification_type=kind, comparison_operator="GREATER_THAN",
                            threshold=pct, threshold_type="PERCENTAGE"),
                        subscribers=subscriber)
                    for kind, pct in BUDGET_ALERTS])

        # One page with what the evaluation asks about: traffic, speed, errors and how busy the chat is.
        dash = cw.Dashboard(self, "Dashboard", dashboard_name="InfraPilot")
        dash.add_widgets(
            cw.GraphWidget(title="API requests and server errors",
                           left=[api.metric_count(period=FIVE_MIN), api.metric_server_error(period=FIVE_MIN)]),
            cw.GraphWidget(title="API latency (p50, p95)",
                           left=[api.metric_latency(period=FIVE_MIN, statistic="p50"),
                                 api.metric_latency(period=FIVE_MIN, statistic="p95")]),
        )
        dash.add_widgets(
            cw.GraphWidget(title="Chat Lambdas: copies running at once, and throttles",
                           left=[m for f in chat_fns for m in (
                               f.metric("ConcurrentExecutions", statistic="Maximum", period=FIVE_MIN),
                               f.metric_throttles(period=FIVE_MIN))]),
            cw.GraphWidget(title="Errors by function",
                           left=[f.metric_errors(period=FIVE_MIN) for f in (*chat_fns, validator, ops, janitor)]),
        )
