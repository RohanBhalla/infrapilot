"""Per-user rate limits, kept as counters in the sessions table (no new service, no cost).

Each kind of request has one or more fixed windows, e.g. 20 messages per 5 minutes and 200 a
day. A counter item per user, kind and window is bumped with one atomic UpdateItem that only
succeeds while the count is under the limit, so two requests at once can't both slip through.
Counters delete themselves (the table's `expires_at` TTL) once their window is over.

API Gateway's stage throttle (10 requests/s for everyone) stays as the overall limit; this one
stops a single user from using up the chat, the deploys or the model budget.
"""

from __future__ import annotations

import time

from botocore.exceptions import ClientError

from .service import ChatError

MINUTE, DAY = 60, 86400

# kind -> [(window in seconds, most requests allowed in it)]
LIMITS: dict[str, list[tuple[int, int]]] = {
    "message": [(5 * MINUTE, 20), (DAY, 200)],
    "deploy": [(DAY, 10)],
    "pull_request": [(DAY, 10)],
    "action": [(DAY, 20)],
}


class RateLimited(ChatError):
    status = 429

    def __init__(self, message: str, retry_after: int):
        super().__init__(message)
        self.retry_after = retry_after


def _wait(seconds: int) -> str:
    if seconds < 90:
        return f"{seconds} seconds"
    if seconds < 2 * 3600:
        return f"{round(seconds / 60)} minutes"
    return f"{round(seconds / 3600)} hours"


class RateLimiter:
    def __init__(self, table, limits: dict[str, list[tuple[int, int]]] | None = None, clock=time.time):
        self.table, self.limits, self.clock = table, limits or LIMITS, clock

    def hit(self, user: str, kind: str) -> None:
        """Count one request of `kind`; raise RateLimited if any of its windows is full."""
        now = int(self.clock())
        for window, limit in self.limits[kind]:
            start = now - now % window
            try:
                self.table.update_item(
                    Key={"PK": f"USER#{user}", "SK": f"RATE#{kind}#{window}#{start}"},
                    UpdateExpression="ADD n :one SET expires_at = :expires",
                    ConditionExpression="attribute_not_exists(n) OR n < :limit",
                    ExpressionAttributeValues={":one": 1, ":limit": limit, ":expires": start + window + 60})
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise
                retry = start + window - now
                what = {"message": "messages", "deploy": "deploys", "pull_request": "pull requests",
                        "action": "actions"}[kind]
                raise RateLimited(f"You've reached the limit of {limit} {what} "
                                  f"{'a day' if window == DAY else f'per {window // MINUTE} minutes'}. "
                                  f"Try again in {_wait(retry)}.", retry) from exc
