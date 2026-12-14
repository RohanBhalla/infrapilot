"""Slack: ask InfraPilot by writing "@infrapilot ..." in a channel (proposal stretch goal).

Slack's Events API calls POST /slack/events. That route has no Cognito authorizer, so every
request is checked here instead: the X-Slack-Signature HMAC over the raw body with the app's
signing secret, and a timestamp less than 5 minutes old (no replays). Slack needs an answer within
3 seconds, so the route only queues the mention on the existing chat queue (message_jobs.py), with
the same per-user rate limits, and the worker posts the reply in the mention's thread.

- One Slack thread is one InfraPilot conversation, so replies in the thread keep their context.
- A Slack user is their own InfraPilot user, `slack-<team>-<user>`: the conversation, rate limits
  and history are theirs, and separate from any web account.
- Slack resends an event it thinks was missed; each event ID is handled once.
- Answers come with their sources; generated files come as code blocks, with a link to the web app
  for deploying them.

Environment: SLACK_SIGNING_SECRET_PARAM and SLACK_BOT_TOKEN_PARAM (SSM SecureString names),
INFRAPILOT_SITE_URL (the web app, linked from replies).
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import re
import time
import urllib.request

from botocore.exceptions import ClientError

from .rate_limit import RateLimited
from .schemas import MessageIn

log = logging.getLogger(__name__)

MAX_AGE = 300  # seconds a signed request stays valid
DEDUPE_SECONDS = 86400  # Slack retries within minutes; keep event IDs a day
REPLY_LIMIT = 3900  # Slack shows long messages, but cut ours short and point to the web app
FILE_LIMIT = 1200  # characters of each generated file shown in the thread
HELP = ("Hi! Ask me about CI/CD and AWS, for example: _@infrapilot how do I cache npm in GitHub Actions?_ "
        "or _@infrapilot write a workflow that deploys my React app to S3_. "
        "Reply in this thread to keep the conversation going.")


def verify(secret: str, headers: dict, body: str, now: float | None = None) -> bool:
    """True if Slack signed this request with the app's signing secret in the last 5 minutes."""
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    stamp, signature = headers.get("x-slack-request-timestamp", ""), headers.get("x-slack-signature", "")
    if not stamp.isdigit() or not signature:
        return False
    if abs((now if now is not None else time.time()) - int(stamp)) > MAX_AGE:
        return False
    expected = "v0=" + hmac.new(secret.encode(), f"v0:{stamp}:{body}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def question(text: str) -> str:
    """The mention's text as the user meant it: no @mentions, links as plain URLs, entities decoded."""
    text = re.sub(r"<@[A-Z0-9]+(\|[^>]*)?>", " ", text)  # @infrapilot and other mentions
    text = re.sub(r"<(https?://[^|>]+)(\|[^>]*)?>", r"\1", text)  # <url|label> -> url (repo links)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def to_mrkdwn(markdown: str) -> str:
    """Markdown from the model to Slack's mrkdwn. Code blocks are kept as they are."""
    parts = re.split(r"(```.*?```)", markdown, flags=re.S)
    out = []
    for i, part in enumerate(parts):
        if i % 2:  # a code block
            out.append(part)
            continue
        part = _escape(part)
        part = re.sub(r"^#{1,6}\s*(.+)$", r"*\1*", part, flags=re.M)  # headings
        part = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: f"*{m.group(1) or m.group(2)}*", part)
        part = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"<\2|\1>", part)  # links
        part = re.sub(r"^(\s*)[-*] ", r"\1• ", part, flags=re.M)  # bullets
        out.append(part)
    return "".join(out)


def format_reply(reply, site_url: str = "") -> str:
    """One Slack message for a chat reply (MessageOut): the answer, its sources and any files."""
    lines = [to_mrkdwn(reply.message.content.strip())]
    if reply.message.citations:
        lines.append("*Sources*\n" + "\n".join(
            f"[{c.n}] <{c.url}|{_escape(c.title)}>" for c in reply.message.citations))
    plan = getattr(reply, "plan", None)
    if plan and plan.files:
        lines.append(f"*Generated files ({len(plan.files)})*")
        for f in plan.files:
            body = f.content if len(f.content) <= FILE_LIMIT else f.content[:FILE_LIMIT] + "\n… (cut short)"
            lines.append(f"`{f.path}`\n```{body}```")
        checks = [v for v in getattr(plan, "validations", []) if getattr(v, "status", "") == "fail"]
        if checks:
            lines.append(f":warning: {len(checks)} check(s) failed; open InfraPilot to see them.")
    if site_url and (plan or reply.type in ("ready", "resources")):
        lines.append(f"To download, open a pull request or deploy these, use <{site_url}|InfraPilot>.")
    text = "\n\n".join(x for x in lines if x)
    if len(text) > REPLY_LIMIT:
        text = text[:REPLY_LIMIT].rstrip() + (f"\n… (cut short; the full reply is in <{site_url}|InfraPilot>)"
                                              if site_url else "\n… (cut short)")
    return text


class SlackClient:
    """chat.postMessage with the app's bot token (scope chat:write)."""

    def __init__(self, token_factory, opener=urllib.request.urlopen):
        self._token_factory, self._token, self.open = token_factory, None, opener

    def post(self, channel: str, thread_ts: str, text: str) -> None:
        self._token = self._token or self._token_factory()
        req = urllib.request.Request(
            "https://slack.com/api/chat.postMessage", method="POST",
            data=json.dumps({"channel": channel, "thread_ts": thread_ts, "text": text,
                             "unfurl_links": False}).encode(),
            headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {self._token}"})
        with self.open(req, timeout=10) as resp:
            out = json.loads(resp.read() or b"{}")
        if not out.get("ok"):
            raise RuntimeError(f"Slack chat.postMessage failed: {out.get('error', 'unknown error')}")


class SlackReplies:
    """What the worker does with a finished Slack job (message_jobs.py calls these)."""

    def __init__(self, client: SlackClient, site_url: str = ""):
        self.client, self.site_url = client, site_url

    def done(self, target: dict, reply) -> None:
        self.client.post(target["channel"], target["thread_ts"], format_reply(reply, self.site_url))

    def failed(self, target: dict) -> None:
        self.client.post(target["channel"], target["thread_ts"],
                         "Sorry, I couldn't finish that one. Please try again in a moment.")


class SlackEvents:
    """POST /slack/events: check the signature, answer Slack's URL check, queue each mention once."""

    def __init__(self, table, store, jobs, limits, client: SlackClient, secret_factory, clock=time.time):
        self.table, self.store, self.jobs, self.limits = table, store, jobs, limits
        self.client, self._secret_factory, self._secret, self.clock = client, secret_factory, None, clock

    def handle(self, headers: dict, body: str) -> tuple[int, dict]:
        self._secret = self._secret or self._secret_factory()
        if not verify(self._secret, headers, body, self.clock()):
            return 401, {"detail": "invalid Slack signature"}
        payload = json.loads(body or "{}")
        if payload.get("type") == "url_verification":  # Slack checks the URL when the app is set up
            return 200, {"challenge": payload.get("challenge", "")}
        if payload.get("type") != "event_callback":
            return 200, {"ok": True}
        event, team = payload.get("event") or {}, payload.get("team_id", "")
        if event.get("type") != "app_mention" or event.get("bot_id") or event.get("subtype"):
            return 200, {"ok": True}  # only people mentioning the app; never our own messages
        if not self._first_time(team, payload.get("event_id", "")):
            return 200, {"ok": True}  # Slack resent an event we already queued
        self._mention(team, event)
        return 200, {"ok": True}

    def _first_time(self, team: str, event_id: str) -> bool:
        if not event_id:
            return True
        now = int(self.clock())
        try:
            self.table.put_item(Item={"PK": f"SLACK#{team}", "SK": f"EVENT#{event_id}",
                                      "expires_at": now + DEDUPE_SECONDS},
                                ConditionExpression="attribute_not_exists(PK)")
            return True
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise

    def _session(self, user: str, channel: str, thread_ts: str) -> str:
        """The InfraPilot conversation for this Slack thread, created on the first mention."""
        key = {"PK": f"USER#{user}", "SK": f"SLACKTHREAD#{channel}#{thread_ts}"}
        found = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        if found and self.store.recent(user, found["session_id"], 0) is not None:
            return found["session_id"]
        session_id = self.store.create(user).id
        self.table.put_item(Item={**key, "session_id": session_id,
                                  "expires_at": int(self.clock()) + 30 * DEDUPE_SECONDS})
        return session_id

    def _mention(self, team: str, event: dict) -> None:
        channel, thread_ts = event.get("channel", ""), event.get("thread_ts") or event.get("ts", "")
        text = question(event.get("text", ""))
        user = f"slack-{team}-{event.get('user', 'unknown')}"
        try:
            if not text:
                self.client.post(channel, thread_ts, HELP)
                return
            self.limits.hit(user, "message")
            session_id = self._session(user, channel, thread_ts)
            self.jobs.submit(user, session_id, MessageIn(content=text[:8000]),
                             reply_to={"channel": channel, "thread_ts": thread_ts})
        except RateLimited as exc:
            self._tell(channel, thread_ts, f":hourglass: {exc}")
        except Exception as exc:  # busy thread, queue down: say so in the thread; Slack still gets 200
            busy = type(exc).__name__ == "MessageBusy"
            if not busy:
                log.exception("could not queue a Slack mention")
            self._tell(channel, thread_ts, "I'm still working on your last message in this thread. "
                       "I'll reply here when it's done." if busy else
                       "Sorry, I couldn't take that message right now. Please try again in a moment.")

    def _tell(self, channel: str, thread_ts: str, text: str) -> None:
        try:
            self.client.post(channel, thread_ts, text)
        except Exception:
            log.exception("could not post to Slack")
