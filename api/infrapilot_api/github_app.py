"""InfraPilot as a GitHub App (TA feedback step 2): users install it on their own repos.

Three kinds of GitHub credentials, none of them stored by us:
- **App JWT:** signed with the app's private key (SSM SecureString), valid 10 minutes. Used only
  to ask GitHub for installation tokens.
- **Installation token:** what reads repos and opens pull requests. GitHub makes it for one
  installation (the repos the user picked) and it expires after an hour; we keep it in memory
  for at most 50 minutes and never write it anywhere.
- **User token:** from "Request user authorization during installation". We use it once, to check
  that the installation really belongs to the person who is signed in to InfraPilot, then drop it.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from .github_pr import API, TIMEOUT_S, GitHub, GitHubError

OAUTH_TOKEN_URL = "https://github.com/login/oauth/access_token"
TOKEN_REUSE_S = 50 * 60  # installation tokens last an hour
MAX_REPOS = 300


class GitHubApp:
    def __init__(self, app_id: str, client_id: str, slug: str, private_key: Callable[[], str],
                 client_secret: Callable[[], str], urlopen=urllib.request.urlopen, clock=time.time):
        """`private_key` and `client_secret` are read only when first needed (from SSM on AWS)."""
        self.app_id, self.client_id, self.slug = app_id, client_id, slug
        self._key, self._secret = private_key, client_secret
        self._urlopen, self._clock = urlopen, clock
        self._tokens: dict[int, tuple[str, float]] = {}

    # Links the browser follows ----------------------------------------------------------------

    def install_url(self, state: str) -> str:
        return f"https://github.com/apps/{self.slug}/installations/new?state={urllib.parse.quote(state)}"

    def authorize_url(self, state: str) -> str:
        """For users who installed the app before: sign in with GitHub, no install page."""
        return ("https://github.com/login/oauth/authorize?"
                + urllib.parse.urlencode({"client_id": self.client_id, "state": state}))

    # Tokens -----------------------------------------------------------------------------------

    def _jwt(self) -> str:
        import jwt  # PyJWT, only needed here

        now = int(self._clock())
        # 60 s back for clock drift; GitHub allows at most 10 minutes.
        return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self.client_id}, self._key(),
                          algorithm="RS256")

    def _as_app(self) -> GitHub:
        return GitHub(self._jwt(), urlopen=self._urlopen)

    def installation_token(self, installation_id: int) -> str:
        cached = self._tokens.get(installation_id)
        if cached and cached[1] > self._clock():
            return cached[0]
        token = self._as_app().call("POST", f"/app/installations/{installation_id}/access_tokens")["token"]
        self._tokens[installation_id] = (token, self._clock() + TOKEN_REUSE_S)
        return token

    def client(self, installation_id: int) -> GitHub:
        return GitHub(self.installation_token(installation_id), urlopen=self._urlopen)

    # Checking who installed it ----------------------------------------------------------------

    def _user_token(self, code: str) -> str:
        data = urllib.parse.urlencode({"client_id": self.client_id, "client_secret": self._secret(),
                                       "code": code}).encode()
        req = urllib.request.Request(OAUTH_TOKEN_URL, data=data, method="POST", headers={
            "Accept": "application/json", "User-Agent": "infrapilot"})
        try:
            with self._urlopen(req, timeout=TIMEOUT_S) as resp:
                body = json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            raise GitHubError(exc.code, "GitHub didn't accept the sign-in code") from exc
        if "access_token" not in body:  # e.g. {"error": "bad_verification_code"}: expired or used
            raise GitHubError(400, body.get("error_description") or body.get("error") or "no token")
        return body["access_token"]

    def user_installations(self, code: str) -> tuple[str, list[dict]]:
        """The signed-in GitHub user's login, and this app's installations they can see."""
        gh = GitHub(self._user_token(code), urlopen=self._urlopen)
        login = gh.call("GET", "/user")["login"]
        found = gh.call("GET", "/user/installations?per_page=100").get("installations", [])
        return login, [{"id": int(i["id"]), "account": i["account"]["login"]} for i in found]

    def repos(self, installation_id: int) -> list[dict]:
        """The repos the user gave this installation (newest first from GitHub, capped)."""
        gh, out, page = self.client(installation_id), [], 1
        while len(out) < MAX_REPOS:
            body = gh.call("GET", f"/installation/repositories?per_page=100&page={page}")
            batch = body.get("repositories", [])
            out += [{"full_name": r["full_name"], "private": bool(r["private"]),
                     "default_branch": r.get("default_branch", "main"), "installation_id": installation_id}
                    for r in batch]
            if len(batch) < 100:
                break
            page += 1
        return out[:MAX_REPOS]

    def repo_installation(self, full_name: str) -> int | None:
        """Which installation covers this repo, if any (asked as the app)."""
        try:
            return int(self._as_app().call("GET", f"/repos/{full_name}/installation")["id"])
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise


__all__ = ["API", "GitHubApp"]
