"""Open generated files as a pull request (plan step 7.3, then TA feedback step 2).

Two targets:
- **The user's own repo**, through the InfraPilot GitHub App installed on it (connections.py).
  Any valid plan can go there: workflows, Dockerfiles, CloudFormation templates, Kubernetes files.
- **The team sample repo** (`GITHUB_SAMPLE_REPO`) for users who haven't connected GitHub. Only
  GitHub Actions workflows go there, with the fine-grained token in SSM.

Only what InfraPilot generated is written, on a branch named after the chat reply. Asking twice
for the same reply and repo returns the pull request that's already open.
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
# What may be written to a user's repo: everything our generators make, and nothing else.
USER_PATH = re.compile(r"(\.github/workflows/[A-Za-z0-9._-]+\.ya?ml"
                       r"|(infra|k8s)/[A-Za-z0-9._-]+\.(ya?ml|json)"
                       r"|Dockerfile|\.dockerignore)")


class PullRequestIn(BaseModel):
    """The chat reply whose workflow should be opened as a pull request."""
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=64)
    message_id: str = Field(min_length=1, max_length=64)
    repo: str | None = Field(None, max_length=140, description="owner/name of the user's own repo; "
                             "none means the team sample repo")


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

    @property
    def token(self) -> str:
        return self._token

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
    def __init__(self, plans, repo: str | None, github: Callable[[], GitHub] | None,
                 user_client: Callable[[str, str], GitHub | None] | None = None):
        """`github` builds the sample repo's client on first use, so the token is read only when
        needed. `user_client(user, repo)` gives a client for one of the user's own repos, or None."""
        self.plans, self.repo, self._github, self._client = plans, repo, github, None
        self._user_client = user_client

    def _gh(self) -> GitHub:
        if not self.repo or self._github is None:
            raise Unavailable("pull requests aren't set up here")
        if self._client is None:
            self._client = self._github()
        return self._client

    def _plan(self, user: str, session_id: str, message_id: str, own_repo: bool = False):
        if not MESSAGE_ID.fullmatch(message_id):
            raise BadRequest("invalid message id")
        plan = self.plans.load(plan_key(user, session_id, message_id)) if self.plans else None
        if plan is None:
            raise NotFound("plan not found")
        if own_repo:
            if not plan.valid:
                raise NotDeployableError("These files failed a check, so they can't be opened as a pull "
                                         "request. Ask the chat to fix them first.")
            files = [f for f in plan.files if USER_PATH.fullmatch(f.path)]
            if not files or len(files) != len(plan.files):
                raise NotDeployableError("This plan has files InfraPilot doesn't write to repos.")
            return plan, files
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

    def _own(self, user: str, repo: str) -> GitHub:
        if self._user_client is None:
            raise Unavailable("the GitHub App isn't set up here")
        try:
            gh = self._user_client(user, repo) if REPO.fullmatch(repo) else None
        except (GitHubError, OSError) as exc:
            raise UpstreamError("GitHub didn't answer. Try again.") from exc
        if gh is None:
            raise BadRequest(f"InfraPilot isn't installed on {repo}. Add it to the app's repos on GitHub, "
                             "then try again.")
        return gh

    def open(self, user: str, session_id: str, message_id: str, repo: str | None = None) -> PullRequestOut:
        plan, files = self._plan(user, session_id, message_id, own_repo=bool(repo))
        gh, repo = (self._own(user, repo), repo) if repo else (self._gh(), self.repo)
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
                raise Unavailable("GitHub refused InfraPilot's access to this repo. Check the app's "
                                  "permissions on GitHub.") from exc
            raise UpstreamError("GitHub didn't accept the pull request. Try again.") from exc
        except OSError as exc:  # timeouts, DNS
            raise UpstreamError("GitHub didn't answer. Try again.") from exc
        log.info("pull request opened", extra={"number": pr["number"]})
        return PullRequestOut(url=pr["html_url"], number=pr["number"], repo=repo, branch=branch)


def configured_repo(value: str | None) -> str | None:
    return value if value and REPO.fullmatch(value) else None
