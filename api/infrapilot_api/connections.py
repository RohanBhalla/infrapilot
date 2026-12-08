"""A user's connections (TA feedback steps 2 and 3): their GitHub App installations, and later
their AWS account. Kept in the sessions table next to their chats:

- `USER#<id> / CONN#github`: {login, installations: [{id, account}]}
- `USER#<id> / OAUTH#<state>`: a one-time value for the GitHub round trip, gone after 15 minutes

The `state` value is how we know the browser coming back from GitHub is the one that left from
InfraPilot (it stops a forged link from connecting someone else's GitHub to your account).
"""

from __future__ import annotations

import logging
import re
import secrets
import time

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


class Connections:
    def __init__(self, table, app: GitHubApp | None, clock=time.time):
        self.table, self.app, self.clock = table, app, clock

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

    def get(self, user: str) -> dict:
        gh = self._github(user)
        return {"github": {"login": gh["login"], "installations": [
                    {"id": int(i["id"]), "account": i["account"]} for i in gh["installations"]]} if gh else None,
                "github_app": self.app.slug if self.app else None}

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

    def disconnect(self, user: str, kind: str) -> dict:
        if kind != "github":
            raise NotFound("unknown connection")
        self.table.delete_item(Key=self._key(user, f"CONN#{kind}"))
        return self.get(user)
