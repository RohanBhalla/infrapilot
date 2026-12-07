"""Per-user rate limits (rate_limit.py) against moto's in-memory DynamoDB."""

from __future__ import annotations

import boto3
import pytest
from moto import mock_aws

from infrapilot_api.rate_limit import DAY, LIMITS, RateLimited, RateLimiter


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        yield boto3.resource("dynamodb").create_table(
            TableName="sessions", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                                  {"AttributeName": "SK", "AttributeType": "S"}])


class Clock:
    def __init__(self, t=1_000_000_400):  # 200 s into the 5-minute window that starts at 1_000_000_200
        self.t = t

    def __call__(self):
        return self.t


def test_the_limit_stops_the_next_request_and_says_when_to_retry(table):
    clock = Clock()
    limits = RateLimiter(table, {"message": [(300, 3)]}, clock)
    for _ in range(3):
        limits.hit("alice", "message")
    with pytest.raises(RateLimited) as exc:
        limits.hit("alice", "message")
    assert exc.value.status == 429 and exc.value.retry_after == 100
    assert "3 messages per 5 minutes" in str(exc.value) and "2 minutes" in str(exc.value)


def test_a_new_window_starts_fresh(table):
    clock = Clock()
    limits = RateLimiter(table, {"message": [(300, 1)]}, clock)
    limits.hit("alice", "message")
    clock.t += 100  # the next 5-minute window
    limits.hit("alice", "message")


def test_users_and_kinds_are_counted_separately(table):
    limits = RateLimiter(table, {"message": [(300, 1)], "deploy": [(DAY, 1)]}, Clock())
    limits.hit("alice", "message")
    limits.hit("bob", "message")
    limits.hit("alice", "deploy")
    with pytest.raises(RateLimited):
        limits.hit("alice", "deploy")


def test_the_daily_window_also_applies(table):
    clock = Clock()
    limits = RateLimiter(table, {"message": [(300, 5), (DAY, 2)]}, clock)
    limits.hit("alice", "message")
    clock.t += 300
    limits.hit("alice", "message")
    clock.t += 300
    with pytest.raises(RateLimited) as exc:
        limits.hit("alice", "message")
    assert "a day" in str(exc.value) and "hours" in str(exc.value)


def test_counters_expire_after_their_window(table):
    RateLimiter(table, {"message": [(300, 5)]}, Clock()).hit("alice", "message")
    item = table.scan()["Items"][0]
    assert item["SK"].startswith("RATE#message#300#") and int(item["expires_at"]) == 1_000_000_200 + 300 + 60


def test_default_limits():
    assert LIMITS["message"] == [(300, 20), (DAY, 200)] and LIMITS["deploy"] == [(DAY, 10)]
