"""Email users when their deploy request changes (TA feedback: tell users when things happen).

The requests table has a DynamoDB stream; this Lambda reads it (batch size 1, MODIFY events only)
and emails the request's owner with Amazon SES when the status changes to one worth knowing:

    deployed    the sandbox or the stack in their account is up, with its outputs (site URL...)
    failed      the deploy or the preview failed, with the reason
    review      own-account deploys: the change preview is ready to approve
    torn_down   the sandbox (or the stack in their account) was deleted
    expiring    the janitor set `expiry_warned_at`: the sandbox ends within the hour

Nothing in the deploy flow waits for this or knows about it, so a failed email never blocks a
deploy. A failed send raises, so Lambda retries that one record (twice) and the NotifierErrors
alarm sees it. The user's email comes from Cognito (every account has one, verified at sign-up);
Slack users (`slack-...`) have none and are skipped.

Environment: USER_POOL_ID, NOTIFY_FROM (the verified SES sender), INFRAPILOT_SITE_URL.
"""

from __future__ import annotations

import json
import os
from datetime import datetime

import boto3
from aws_lambda_powertools import Logger
from boto3.dynamodb.types import TypeDeserializer

logger = Logger(service="infrapilot-notifier")
_deserialize = TypeDeserializer().deserialize

SUBJECTS = {
    "deployed": "InfraPilot: your {what} is live",
    "failed": "InfraPilot: your {what} failed",
    "review": "InfraPilot: your change preview is ready",
    "torn_down": "InfraPilot: your {what} was deleted",
    "expiring": "InfraPilot: your sandbox ends within the hour",
}


def _item(image: dict | None) -> dict:
    return {k: _deserialize(v) for k, v in (image or {}).items()}


def what_changed(record: dict) -> tuple[str, dict] | None:
    """(kind, the request after the change) if this stream record deserves an email, else None."""
    if record.get("eventName") != "MODIFY":
        return None
    new, old = _item(record["dynamodb"].get("NewImage")), _item(record["dynamodb"].get("OldImage"))
    if not new.get("user_id"):
        return None  # a user's lock record, not a request
    if new.get("status") != old.get("status") and new.get("status") in ("deployed", "failed", "review", "torn_down"):
        return new["status"], new
    if new.get("expiry_warned_at") and not old.get("expiry_warned_at") and new.get("status") == "deployed":
        return "expiring", new
    return None


def _when(value: str | None) -> str:
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value).strftime("%H:%M UTC on %b %d")
    except ValueError:
        return value


def email(kind: str, req: dict, site_url: str = "") -> tuple[str, str]:
    """The subject and plain-text body for one change."""
    account = req.get("target") == "account"
    what = "deploy to your AWS account" if account else "sandbox"
    summary = req.get("summary") or req.get("intent", "your plan")
    ends = _when(req.get("teardown_at")) or "the end of its 4 hours"
    lines = [f"Plan: {summary}", f"Request: {req.get('id', '')}", ""]
    if kind == "deployed":
        lines.insert(0, "It's up and running." if account else
                     f"It's up and running. It will be deleted automatically at {ends}.")
        outputs = req.get("outputs") or "{}"
        outputs = outputs if isinstance(outputs, dict) else json.loads(outputs)
        if outputs:
            lines += ["What it made:"] + [f"  {k}: {v}" for k, v in outputs.items()] + [""]
    elif kind == "failed":
        lines.insert(0, "It didn't work. Check the live log in InfraPilot for details." if account else
                     "It didn't work. Anything it created is deleted automatically by "
                     f"{ends}, or delete it now from Deploys.")
        lines += [f"Reason: {req.get('error') or 'see the live log in InfraPilot'}", ""]
    elif kind == "review":
        lines.insert(0, "The preview of what will change in your AWS account is ready. Nothing has been "
                        "created yet: review the list and approve it in InfraPilot.")
    elif kind == "torn_down":
        lines.insert(0, "It has been deleted, and everything it created is gone.")
    else:
        lines.insert(0, f"Your sandbox will be deleted at {ends}, in less than an hour. "
                        "If you want to keep what it does, deploy it to your own AWS account from InfraPilot.")
    if site_url:
        lines.append(f"Open InfraPilot, then Deploys, to see it: {site_url}")
    lines += ["", "You're getting this because you started this deploy in InfraPilot."]
    return SUBJECTS[kind].format(what=what), "\n".join(lines)


class Notifier:
    def __init__(self, user_pool_id: str, sender: str, site_url: str = "", cognito=None, ses=None):
        self.pool, self.sender, self.site_url = user_pool_id, sender, site_url
        self.cognito = cognito or boto3.client("cognito-idp")
        self.ses = ses or boto3.client("sesv2")

    def address(self, user_id: str) -> str | None:
        """The user's verified email in Cognito, or None (Slack users, deleted users, no email)."""
        if not user_id or user_id.startswith("slack-"):
            return None
        users = self.cognito.list_users(UserPoolId=self.pool, Filter=f'sub = "{user_id}"', Limit=1)["Users"]
        attrs = {a["Name"]: a["Value"] for a in (users[0]["Attributes"] if users else [])}
        return attrs.get("email") if attrs.get("email_verified", "true") == "true" else None

    def handle(self, record: dict) -> str | None:
        """Email the owner if this change deserves it; returns the kind sent, or None."""
        change = what_changed(record)
        if change is None:
            return None
        kind, req = change
        to = self.address(req["user_id"])
        if not to:
            logger.info("no email for this user; skipped", extra={"request_id": req.get("id"), "kind": kind})
            return None
        subject, body = email(kind, req, self.site_url)
        self.ses.send_email(FromEmailAddress=self.sender, Destination={"ToAddresses": [to]},
                            Content={"Simple": {"Subject": {"Data": subject}, "Body": {"Text": {"Data": body}}}})
        logger.info("emailed", extra={"request_id": req.get("id"), "kind": kind})
        return kind


@logger.inject_lambda_context(clear_state=True)
def handler(event, context):
    notifier = Notifier(os.environ["USER_POOL_ID"], os.environ["NOTIFY_FROM"], os.environ.get("INFRAPILOT_SITE_URL", ""))
    for record in event.get("Records", []):  # batch size 1: a failure retries only this change
        notifier.handle(record)
