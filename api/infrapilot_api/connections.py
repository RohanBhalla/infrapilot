"""A user's connections (TA feedback steps 2 and 3): their GitHub App installations and their
AWS account. Kept in the sessions table next to their chats:

- `USER#<id> / CONN#github`: {login, installations: [{id, account}]}
- `USER#<id> / OAUTH#<state>`: a one-time value for the GitHub round trip, gone after 15 minutes
- `USER#<id> / CONN#aws`: {external_id, and once verified: role_arn, account_id}

The `state` value is how we know the browser coming back from GitHub is the one that left from
InfraPilot (it stops a forged link from connecting someone else's GitHub to your account).

AWS works like other SaaS tools: the user creates our template's stack in their account (one
click, with their external ID filled in), then pastes the role ARN it outputs. We assume the role
with their external ID to prove it works. The external ID is per user and only we know it, so
nobody else using InfraPilot can get us to act in this account by pasting its role ARN.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
import urllib.parse

from pydantic import BaseModel, ConfigDict, Field

from .github_app import GitHubApp
from .github_pr import GitHub, GitHubError
from .service import BadRequest, NotFound, Unavailable, UpstreamError

log = logging.getLogger(__name__)
STATE_SECONDS = 15 * 60
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class GitHubCallbackIn(BaseModel):
    model_config = ConfigDict(extra="ignore")  # GitHub also sends installation_id and setup_action
    code: str = Field(min_length=1, max_length=100)
    state: str = Field(min_length=1, max_length=100)


ROLE_ARN = re.compile(r"arn:aws:iam::(\d{12}):role/InfraPilotAccess")
REGION = "us-east-1"


class AwsRoleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role_arn: str = Field(min_length=20, max_length=200)


class Connections:
    def __init__(self, table, app: GitHubApp | None, clock=time.time, access_template_url: str | None = None,
                 sts=None):
        self.table, self.app, self.clock = table, app, clock
        self.access_template_url = access_template_url  # the customer template (customer_access.py)
        self._sts = sts

    @staticmethod
    def _key(user: str, sk: str) -> dict:
        return {"PK": f"USER#{user}", "SK": sk}

    def _app(self) -> GitHubApp:
        if self.app is None:
            raise Unavailable("the GitHub App isn't set up here")
        return self.app

    # Reading ----------------------------------------------------------------------------------

    def _github(self, user: str) -> dict | None:
        return self.table.get_item(Key=self._key(user, "CONN#github"), ConsistentRead=True).get("Item")

    def _aws(self, user: str) -> dict | None:
        return self.table.get_item(Key=self._key(user, "CONN#aws"), ConsistentRead=True).get("Item")

    def get(self, user: str) -> dict:
        gh, aws = self._github(user), self._aws(user)
        return {"github": {"login": gh["login"], "installations": [
                    {"id": int(i["id"]), "account": i["account"]} for i in gh["installations"]]} if gh else None,
                "github_app": self.app.slug if self.app else None,
                "aws": {"account_id": aws["account_id"], "role_arn": aws["role_arn"]}
                if aws and aws.get("account_id") else None,
                "aws_available": bool(self.access_template_url)}

    def repos(self, user: str) -> list[dict]:
        gh = self._github(user)
        if not gh:
            raise NotFound("GitHub isn't connected")
        out = []
        try:
            for inst in gh["installations"]:
                out += self._app().repos(int(inst["id"]))
        except GitHubError as exc:
            if exc.status in (401, 403, 404):  # uninstalled on GitHub since
                raise BadRequest("GitHub says InfraPilot isn't installed there any more. Connect GitHub again.") \
                    from exc
            raise UpstreamError("GitHub didn't answer. Try again.") from exc
        return sorted(out, key=lambda r: r["full_name"].lower())

    def client_for(self, user: str, repo: str) -> GitHub | None:
        """A GitHub client for one of the user's own repos, or None if InfraPilot can't reach it
        through one of *their* installations (so nobody can write to a repo they didn't give us)."""
        if not REPO.fullmatch(repo):
            return None
        gh = self._github(user)
        if not gh:
            return None
        mine = {int(i["id"]) for i in gh["installations"]}
        installation = self._app().repo_installation(repo)
        if installation is None or installation not in mine:
            return None
        return self._app().client(installation)

    def token_for(self, user: str, repo: str) -> str | None:
        """An installation token for reading one of the user's repos in the chat (private ones too)."""
        try:
            client = self.client_for(user, repo)
        except (GitHubError, Unavailable, OSError) as exc:
            log.warning("no GitHub token for %s: %r", repo, exc)
            return None
        return client.token if client else None

    # Connecting -------------------------------------------------------------------------------

    def start_github(self, user: str) -> dict:
        app = self._app()
        state, now = secrets.token_urlsafe(24), int(self.clock())
        self.table.put_item(Item={**self._key(user, f"OAUTH#{state}"), "expires_at": now + STATE_SECONDS})
        return {"install_url": app.install_url(state), "authorize_url": app.authorize_url(state)}

    def finish_github(self, user: str, body: GitHubCallbackIn) -> dict:
        app = self._app()
        # One use only, and only by the user who started it (the key includes their id).
        old = self.table.delete_item(Key=self._key(user, f"OAUTH#{body.state}"), ReturnValues="ALL_OLD")
        item = old.get("Attributes")
        if not item or int(item["expires_at"]) < self.clock():
            raise BadRequest("This GitHub link has expired or was already used. Start again from InfraPilot.")
        try:
            login, installations = app.user_installations(body.code)
        except GitHubError as exc:
            log.warning("GitHub sign-in failed: %s", exc)
            raise BadRequest("GitHub didn't accept the sign-in. Start again from InfraPilot.") from exc
        except OSError as exc:
            raise UpstreamError("GitHub didn't answer. Try again.") from exc
        if not installations:
            # Signed in, but not installed yet: send them to the install page next. A new install
            # comes back here too (user authorization during installation), with a fresh state.
            return {**self.get(user), "install_url": self.start_github(user)["install_url"]}
        self.table.put_item(Item={**self._key(user, "CONN#github"), "login": login,
                                  "installations": installations, "connected_at": int(self.clock())})
        log.info("github connected", extra={"installations": len(installations)})
        return self.get(user)

    # AWS -----------------------------------------------------------------------------------

    def _sts_client(self):
        if self._sts is None:
            import boto3

            self._sts = boto3.client("sts", region_name=REGION)
        return self._sts

    def start_aws(self, user: str) -> dict:
        """The quick-create link for the user's account, with their external ID in it. The ID stays
        the same across tries, so a stack made from an earlier link still works."""
        if not self.access_template_url:
            raise Unavailable("connecting AWS isn't set up here")
        item = self._aws(user)
        external_id = item["external_id"] if item else secrets.token_urlsafe(24)
        if not item:
            self.table.put_item(Item={**self._key(user, "CONN#aws"), "external_id": external_id},
                                ConditionExpression="attribute_not_exists(PK)")
        query = urllib.parse.urlencode({"templateURL": self.access_template_url, "stackName": "InfraPilotAccess",
                                        "param_ExternalId": external_id})
        return {"launch_url": f"https://console.aws.amazon.com/cloudformation/home?region={REGION}"
                              f"#/stacks/quickcreate?{query}"}

    def _assume(self, role_arn: str, external_id: str, user: str, seconds: int = 900) -> dict:
        creds = self._sts_client().assume_role(
            RoleArn=role_arn, ExternalId=external_id, DurationSeconds=seconds,
            RoleSessionName=f"infrapilot-{re.sub(r'[^A-Za-z0-9=,.@-]', '', user)[:40]}")["Credentials"]
        return {"aws_access_key_id": creds["AccessKeyId"], "aws_secret_access_key": creds["SecretAccessKey"],
                "aws_session_token": creds["SessionToken"], "region_name": REGION}

    def finish_aws(self, user: str, body: AwsRoleIn) -> dict:
        m = ROLE_ARN.fullmatch(body.role_arn.strip())
        if not m:
            raise BadRequest("That doesn't look like the role from the InfraPilotAccess stack. Copy the RoleArn "
                             "value from the stack's Outputs tab (it ends in :role/InfraPilotAccess).")
        item = self._aws(user)
        if not item:
            raise BadRequest("Start from the Connect AWS button first, so your stack gets your external ID.")
        import boto3
        from botocore.exceptions import ClientError

        try:
            creds = self._assume(m.group(0), item["external_id"], user)
            account = boto3.client("sts", **creds).get_caller_identity()["Account"]
        except ClientError as exc:
            log.info("aws verify failed: %s", exc.response["Error"]["Code"])
            raise BadRequest("InfraPilot couldn't use that role. Check that the InfraPilotAccess stack finished "
                             "(CREATE_COMPLETE) and that you created it from this page's link, which carries "
                             "your external ID.") from exc
        if account != m.group(1):
            raise BadRequest("That role answered from a different account.")
        self.table.update_item(Key=self._key(user, "CONN#aws"),
                               UpdateExpression="SET role_arn = :r, account_id = :a, connected_at = :t",
                               ExpressionAttributeValues={":r": m.group(0), ":a": account, ":t": int(self.clock())})
        log.info("aws connected")
        return self.get(user)

    def account_id(self, user: str) -> str:
        item = self._aws(user)
        if not item or not item.get("account_id"):
            raise BadRequest("Connect your AWS account on the Setup page first.")
        return item["account_id"]

    def aws_session(self, user: str, seconds: int = 3600):
        """A boto3 Session in the user's account, through their InfraPilotAccess role (later steps)."""
        import boto3

        item = self._aws(user)
        if not item or not item.get("role_arn"):
            raise BadRequest("Connect your AWS account on the Setup page first.")
        from botocore.exceptions import ClientError

        try:
            return boto3.Session(**self._assume(item["role_arn"], item["external_id"], user, seconds))
        except ClientError as exc:  # e.g. the InfraPilotAccess stack was deleted
            raise BadRequest(f"InfraPilot can't reach AWS account {item['account_id']} any more. Check the "
                             "InfraPilotAccess stack there, or connect AWS again on the Setup page.") from exc

    # Disconnecting ---------------------------------------------------------------------------

    def disconnect(self, user: str, kind: str) -> dict:
        if kind not in ("github", "aws"):
            raise NotFound("unknown connection")
        self.table.delete_item(Key=self._key(user, f"CONN#{kind}"))
        return self.get(user)
