"""Open a generated GitHub Actions workflow as a pull request (plan step 7.3).

The target is one team-owned sample repo (`GITHUB_SAMPLE_REPO`), never a user's repo. The token is
a fine-grained one that can only write to that repo (Contents, Pull requests and Workflows), kept
in SSM Parameter Store and read once per Lambda instance.

Only what InfraPilot generated is written: the saved plan's workflow files under
`.github/workflows/`, on a branch named after the chat reply. Asking twice for the same reply
returns the pull request that's already open instead of opening another one.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from pydantic import BaseModel, ConfigDict, Field

from .artifacts import plan_key
from .deploys import NotDeployableError
from .service import BadRequest, NotFound, Unavailable, UpstreamError

log = logging.getLogger(__name__)

API = "https://api.github.com"
TIMEOUT_S = 15
INTENT = "cicd_github_actions"
WORKFLOW_PATH = re.compile(r"\.github/workflows/[A-Za-z0-9._-]+\.ya?ml")
MESSAGE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class PullRequestIn(BaseModel):
    """The chat reply whose workflow should be opened as a pull request."""
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=64)
    message_id: str = Field(min_length=1, max_length=64)


class PullRequestOut(BaseModel):
    url: str
    number: int
    repo: str
    branch: str
    existing: bool = Field(False, description="The pull request was already open for this reply")


class GitHubError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub {status}: {message}")
        self.status = status


class GitHub:
    """The few REST calls needed, with the standard library (no new dependency in the Lambda)."""

    def __init__(self, token: str, urlopen=urllib.request.urlopen):
        self._token, self._urlopen = token, urlopen

    def call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{API}{path}", data=data, method=method, headers={
            "Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "infrapilot",
            **({"Content-Type": "application/json"} if data else {})})
        try:
            with self._urlopen(req, timeout=TIMEOUT_S) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                message = json.loads(exc.read() or b"{}").get("message", "")
            except ValueError:
                message = ""
            raise GitHubError(exc.code, message or exc.reason) from exc
        return json.loads(raw) if raw else None


def _body(plan) -> str:
    lines = ["This pull request was opened by [InfraPilot](https://github.com/RohanBhalla/infrapilot) "
             "from a chat request.", "", "## What it does", "", plan.summary.strip()]
    if plan.setup:
        lines += ["", "## Set up once before merging", ""] + [f"- [ ] {s}" for s in plan.setup]
    if plan.notes:
        lines += ["", "## Notes", ""] + [f"- {n}" for n in plan.notes]
    checks = [f"- {v.tool}: {v.status}" for v in plan.validations]
    if checks:
        lines += ["", "## Checks InfraPilot ran", ""] + checks
    return "\n".join(lines) + "\n"


class PullRequestService:
    def __init__(self, plans, repo: str | None, github: Callable[[], GitHub] | None):
        """`github` builds the client on first use, so the token is read only when needed."""
        self.plans, self.repo, self._github, self._client = plans, repo, github, None

    def _gh(self) -> GitHub:
        if not self.repo or self._github is None:
            raise Unavailable("pull requests aren't set up here")
        if self._client is None:
            self._client = self._github()
        return self._client

    def _plan(self, user: str, session_id: str, message_id: str):
        if not MESSAGE_ID.fullmatch(message_id):
            raise BadRequest("invalid message id")
        plan = self.plans.load(plan_key(user, session_id, message_id)) if self.plans else None
        if plan is None:
            raise NotFound("plan not found")
        if plan.intent != INTENT:
            raise NotDeployableError("Only GitHub Actions workflows can be opened as a pull request.")
        if not plan.valid:
            raise NotDeployableError("The workflow failed a check, so it can't be opened as a pull request. "
                                     "Ask the chat to fix it first.")
        files = [f for f in plan.files if WORKFLOW_PATH.fullmatch(f.path)]
        if not files or len(files) != len(plan.files):
            raise NotDeployableError("This plan has files outside .github/workflows/, which the sample "
                                     "repo doesn't take.")
        return plan, files

    def open(self, user: str, session_id: str, message_id: str) -> PullRequestOut:
        plan, files = self._plan(user, session_id, message_id)
        gh, repo = self._gh(), self.repo
        branch = f"infrapilot/{message_id[:12]}"
        try:
            owner = repo.split("/")[0]
            found = gh.call("GET", f"/repos/{repo}/pulls?state=open&head="
                                   f"{urllib.parse.quote(f'{owner}:{branch}')}")
            if found:
                return PullRequestOut(url=found[0]["html_url"], number=found[0]["number"], repo=repo,
                                      branch=branch, existing=True)
            base = gh.call("GET", f"/repos/{repo}")["default_branch"]
            sha = gh.call("GET", f"/repos/{repo}/git/ref/heads/{urllib.parse.quote(base)}")["object"]["sha"]
            try:
                gh.call("POST", f"/repos/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})
            except GitHubError as exc:
                if exc.status != 422:  # 422: the branch is left from an earlier try; reuse it
                    raise
            for f in files:
                path = urllib.parse.quote(f.path)
                try:
                    current = gh.call("GET", f"/repos/{repo}/contents/{path}?ref={urllib.parse.quote(branch)}")
                except GitHubError as exc:
                    if exc.status != 404:
                        raise
                    current = None
                gh.call("PUT", f"/repos/{repo}/contents/{path}", {
                    "message": f"Add {f.path} (generated by InfraPilot)", "branch": branch,
                    "content": base64.b64encode(f.content.encode()).decode(),
                    **({"sha": current["sha"]} if current else {})})
            pr = gh.call("POST", f"/repos/{repo}/pulls", {
                "title": "InfraPilot: " + plan.summary.splitlines()[0].replace("`", "")[:120], "head": branch, "base": base,
                "body": _body(plan)})
        except GitHubError as exc:
            log.warning("pull request failed", extra={"status": exc.status, "error": str(exc)})
            if exc.status in (401, 403):
                raise Unavailable("The GitHub token was refused. It may have expired.") from exc
            raise UpstreamError("GitHub didn't accept the pull request. Try again.") from exc
        except OSError as exc:  # timeouts, DNS
            raise UpstreamError("GitHub didn't answer. Try again.") from exc
        log.info("pull request opened", extra={"number": pr["number"]})
        return PullRequestOut(url=pr["html_url"], number=pr["number"], repo=repo, branch=branch)


def configured_repo(value: str | None) -> str | None:
    return value if value and REPO.fullmatch(value) else None
