"""Deploy requests: from a saved plan to a sandbox and back (plan C12–C14, decision 004–005).

`DeployService` holds the rules (who may do what, and when); the `Deployer` does the AWS work.
Locally the deployer is `DryRunDeployer`, which deploys nothing and reports success at once, so
the whole flow (and the frontend) can be tried without an AWS account. On AWS it's the request
workflow (Step Functions), which records each outcome back through `record`.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Callable, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from infrapilot_assistant import sandbox
from infrapilot_assistant.sandbox import Bundle, NotDeployable

from . import site_zip
from .site_builds import SnapshotError, repo_key
from .artifacts import plan_key, site_key
from .deploy_requests import ACTIVE, Conflict, DeployRequest, RequestStore, new_request_id
from .schemas import utcnow
from .service import ChatError, NotFound

log = logging.getLogger(__name__)

SANDBOX_HOURS = 4
LOCAL_BOUNDARY = "arn:aws:iam::000000000000:policy/local-sandbox-boundary"


class ConflictError(ChatError):
    status = 409


class NotDeployableError(ChatError):
    status = 422


class DeployRequestIn(BaseModel):
    """The chat reply whose plan should be deployed (its `session_id` and `message.id`)."""
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=64)
    message_id: str = Field(min_length=1, max_length=64)
    target: Literal["sandbox", "account"] = Field("sandbox", description="A 4-hour sandbox in the team account, "
                                                  "or the user's own connected AWS account")


class RejectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    feedback: str | None = Field(None, max_length=2000, description="What to change in the plan")


class UploadLink(BaseModel):
    """Where the browser sends the zip: a form POST with `fields` (S3), or a PUT of the file (local)."""
    method: str
    url: str
    fields: dict[str, str] = Field(default_factory=dict)
    max_bytes: int


class StackEvent(BaseModel):
    id: str
    at: str
    resource: str
    status: str
    reason: str | None = None


class Logs(BaseModel):
    events: list[StackEvent] = Field(default_factory=list, description="Oldest first")
    next: str | None = Field(None, description="Pass back as `next` to get only newer events")


class Outcome(BaseModel):
    status: str  # deployed | failed | torn_down
    outputs: dict[str, str] = Field(default_factory=dict)
    error: str | None = None
    stack_gone: bool = False  # a failed deploy whose stack CloudFormation already deleted


class Deployer(Protocol):
    def start(self, req: DeployRequest, bundle: Bundle) -> Outcome | None:
        """Start the deploy. None: it runs on its own and reports through `record`."""

    def teardown(self, req: DeployRequest) -> Outcome | None: ...

    def logs(self, req: DeployRequest, after: str | None) -> Logs: ...


class DryRunDeployer:
    """Local development: no AWS, every deploy succeeds immediately with a made-up URL."""

    def start(self, req: DeployRequest, bundle: Bundle) -> Outcome:
        outputs = {k: f"dry-run-{req.stack_name}" for k in bundle.template.get("Outputs") or {}}
        return Outcome(status="deployed", outputs=outputs)

    def teardown(self, req: DeployRequest) -> Outcome:
        return Outcome(status="torn_down")

    def logs(self, req: DeployRequest, after: str | None) -> Logs:
        events = [StackEvent(id=f"{req.id}-{i}", at=req.updated_at.isoformat(), resource=r, status=s)
                  for i, (r, s) in enumerate([(req.stack_name, "CREATE_IN_PROGRESS"),
                                              (req.stack_name, "CREATE_COMPLETE")])]
        if after:
            ids = [e.id for e in events]
            events = events[ids.index(after) + 1:] if after in ids else events
        return Logs(events=events, next=events[-1].id if events else after)


class DeployService:
    def __init__(self, requests: RequestStore, plans, deployer: Deployer, boundary_arn: str = LOCAL_BOUNDARY,
                 uploads=None, account_deployer=None, account_of: Callable[[str], str] | None = None,
                 builds=None):
        self.requests, self.plans, self.deployer, self.boundary_arn = requests, plans, deployer, boundary_arn
        self.uploads = uploads  # S3SiteUploads on AWS, InMemorySiteUploads locally (artifacts.py)
        # The user's own AWS account (TA feedback step 4): AccountDeployer, and account_of(user) ->
        # their connected account id (raises if they haven't connected one).
        self.account_deployer, self.account_of = account_deployer, account_of
        self.builds = builds  # SiteBuilds: a site built from its repo in the user's account (decision 008)

    # Reading -------------------------------------------------------------------------------

    def get(self, user: str, request_id: str) -> DeployRequest:
        req = self.requests.get(request_id) if sandbox.REQUEST_ID.fullmatch(request_id) else None
        if req is None or req.user_id != user:  # someone else's request looks the same as none
            raise NotFound("request not found")
        return req

    def history(self, user: str) -> list[DeployRequest]:
        return self.requests.list(user)

    def logs(self, user: str, request_id: str, after: str | None = None) -> Logs:
        req = self.get(user, request_id)
        if req.status in ("pending", "rejected") or (req.target == "account" and not req.stack_id):
            return Logs(next=after)
        if req.target == "account":
            return self.account_deployer.logs(req, after)
        return self.deployer.logs(req, after)

    # Changing ------------------------------------------------------------------------------

    def _bundle(self, plan, request_id: str, account_id: str | None = None, build: bool = False) -> Bundle:
        try:
            if account_id:
                return sandbox.prepare(plan, request_id, f"arn:aws:iam::{account_id}:policy/InfraPilotBoundary",
                                       target="account", build=build)
            return sandbox.prepare(plan, request_id, self.boundary_arn)
        except NotDeployable as exc:
            raise NotDeployableError(str(exc)) from exc

    def create(self, user: str, session_id: str, message_id: str, target: str = "sandbox") -> DeployRequest:
        """A pending request for the plan in a chat reply. Refused now, not at approval, if the
        sandbox (or the user's account) can't run it, so the user hears why straight away."""
        account_id = None
        if target == "account":
            if self.account_deployer is None or self.account_of is None:
                raise NotDeployableError("Deploying to your own account isn't set up here.")
            account_id = self.account_of(user)
        if self.plans is None:
            raise NotFound("plans aren't saved here")
        key = plan_key(user, session_id, message_id)  # the user's own prefix: no one else's plans
        plan = self.plans.load(key)
        if plan is None:
            raise NotFound("plan not found")
        request_id = new_request_id()
        bundle = self._bundle(plan, request_id, account_id)
        req = DeployRequest(id=request_id, user_id=user, session_id=session_id, message_id=message_id,
                            plan_key=key, intent=plan.intent, summary=plan.summary.split("\n", 1)[0],
                            stack_name=bundle.stack_name, target=target, account_id=account_id,
                            build_repo=plan.source.repo if (account_id and plan.source and self.builds is not None
                                                            and plan.intent == "deploy_static_site") else None)
        self.requests.create(req)
        log.info("deploy requested", extra={"request_id": req.id, "intent": req.intent})
        return req

    # The user's own site (decision 006) --------------------------------------------------------

    def _pending_site(self, user: str, request_id: str) -> DeployRequest:
        req = self.get(user, request_id)
        if self.uploads is None:
            raise NotFound("uploads aren't available here")
        if req.intent != "deploy_static_site":
            raise NotDeployableError("Only a static site can use your own files.")
        if req.status != "pending":
            raise ConflictError(f"Files can only be added before the deploy starts (it's {req.status}).")
        return req

    def upload_link(self, user: str, request_id: str) -> UploadLink:
        req = self._pending_site(user, request_id)
        return UploadLink(**self.uploads.link(req.id, site_zip.MAX_ZIP_BYTES))

    def check_upload(self, user: str, request_id: str) -> DeployRequest:
        """Check the zip the browser just uploaded; the request remembers it only if it passes."""
        req = self._pending_site(user, request_id)
        data = self.uploads.read(req.id, site_zip.MAX_ZIP_BYTES)
        if data is None:
            raise NotFound("No upload found. Upload the zip again.")
        try:
            site = site_zip.check(data)
        except site_zip.SiteRefused as exc:
            self.requests.transition(req.id, {"pending"}, site_files=None, site_bytes=None)
            raise NotDeployableError(str(exc)) from exc
        return self.requests.transition(req.id, {"pending"}, site_files=len(site.files), site_bytes=site.size)

    def _account(self, req: DeployRequest, mode: str, before: str, during: str) -> DeployRequest:
        """Move an account request into `during` and start the workflow step; put it back if it didn't start."""
        try:
            req = self.requests.transition(req.id, {before}, status=during,
                                           **({"deploy_started_at": utcnow()} if mode == "apply" else {}))
        except Conflict as exc:
            raise ConflictError(f"This can't be done now: it's {req.status}.") from exc
        try:
            self.account_deployer.run(req, mode)
        except Exception:
            log.exception("account step didn't start")
            self.requests.transition(req.id, {during}, status=before)
            raise
        return req

    def approve(self, user: str, request_id: str) -> DeployRequest:
        """Sandbox: deploy. Account: a pending request is previewed first (a change set); approving
        the previewed changes runs them."""
        req = self.get(user, request_id)
        if req.target == "account" and req.status == "review":
            return self._account(req, "apply", "review", "deploying")
        plan = self.plans.load(req.plan_key)
        if plan is None:  # plans expire after 30 days
            raise NotFound("this plan has expired; ask for it again")
        build = self._build_from_repo(user, req) if req.target == "account" and req.status == "pending" else False
        bundle = self._bundle(plan, req.id, req.account_id if req.target == "account" else None, build=build)
        if build:
            bundle.source_zip = repo_key(req.id)
        if req.site_files:
            if not (self.uploads and self.uploads.exists(req.id)):  # uploads are deleted after a day
                raise NotFound("Your uploaded site has expired. Upload the zip again.")
            bundle.site_zip, bundle.uploads = site_key(req.id), {}
        if req.target == "account":
            if req.status != "pending":
                raise ConflictError(f"This request can't be previewed: it's {req.status}.")
            self.account_deployer.save(req, bundle)
            return self._account(req, "preview", "pending", "previewing")
        now = utcnow()
        try:
            req = self.requests.claim(user, req.id, status="deploying", deploy_started_at=now,
                                      teardown_at=now + timedelta(hours=SANDBOX_HOURS))
        except Conflict as exc:
            if exc.active_id:
                raise ConflictError(f"You already have a sandbox ({exc.active_id}). Tear it down first.") from exc
            raise ConflictError(f"This request can't be approved: it's {req.status}.") from exc
        try:
            outcome = self.deployer.start(req, bundle)
        except Exception as exc:
            log.exception("deploy didn't start")
            self.record(req.id, Outcome(status="failed", error=f"The deploy didn't start ({type(exc).__name__})."))
            self.requests.release(user, req.id)  # nothing was created
            return self.requests.get(req.id)
        return self.record(req.id, outcome) if outcome else req

    def _build_from_repo(self, user: str, req: DeployRequest) -> bool:
        """Whether this preview builds the site from its repo (decision 008). If it can't, the request
        says why, and the site gets the placeholder page as before."""
        if not req.build_repo or self.builds is None:
            return False
        if req.site_files:  # the user uploaded their own build: that wins
            self.requests.transition(req.id, {"pending"}, build_repo=None, build_note=None)
            return False
        note = None
        if not self.builds.can_build(user):
            note = ("Your InfraPilot access stack is an older version that can't build sites. Update it from "
                    "Setup (Update stack, same template link), then deploy again to build your site from its repo.")
        else:
            try:
                self.builds.snapshot(user, req.id, req.build_repo)
            except SnapshotError as exc:
                note = f"InfraPilot couldn't download {req.build_repo}: {exc}."
            except Exception:
                log.exception("repo snapshot failed")
                note = f"InfraPilot couldn't download {req.build_repo}. Try again."
        self.requests.transition(req.id, {"pending"}, build_note=note)
        return note is None

    def reject(self, user: str, request_id: str, feedback: str | None = None) -> DeployRequest:
        req = self.get(user, request_id)
        if req.target == "account" and req.status == "review":  # the user said no to the previewed changes
            req = self.requests.transition(request_id, {"review"}, status="rejected", feedback=feedback)
            try:
                self.account_deployer.run(req, "discard")  # remove the preview's empty stack
            except Exception:
                log.exception("couldn't discard the preview")
            return req
        try:
            return self.requests.transition(request_id, {"pending"}, status="rejected", feedback=feedback)
        except Conflict as exc:
            raise ConflictError(f"Only a pending request can be rejected ({exc}).") from exc

    def teardown(self, user: str, request_id: str) -> DeployRequest:
        req = self.get(user, request_id)
        if req.target == "account":
            if req.status not in ("deployed", "failed"):
                raise ConflictError(f"There's nothing to delete (it's {req.status}).")
            return self._account(req, "delete", req.status, "tearing_down")
        before = req.status
        try:
            req = self.requests.transition(req.id, {"deployed", "failed"}, status="tearing_down")
        except Conflict as exc:
            raise ConflictError(f"There's nothing to tear down ({exc}).") from exc
        try:
            outcome = self.deployer.teardown(req)
        except Exception:
            self.requests.transition(req.id, {"tearing_down"}, status=before)  # so it can be tried again
            raise
        return self.record(req.id, outcome) if outcome else req

    def record(self, request_id: str, outcome: Outcome) -> DeployRequest:
        """An outcome from the deployer. Releases the user's lock once the stack is gone.
        `failed` from `tearing_down` means the delete failed: the stack is still there."""
        allowed = {"deployed": {"deploying"}, "failed": {"deploying", "tearing_down"}}.get(outcome.status, ACTIVE)
        fields = {"status": outcome.status}
        if outcome.outputs:
            fields["outputs"] = outcome.outputs
        if outcome.error:
            fields["error"] = outcome.error
        req = self.requests.transition(request_id, allowed, **fields)
        if req.status == "torn_down" or outcome.stack_gone:
            self.requests.release(req.user_id, req.id)
        log.info("deploy outcome", extra={"request_id": req.id, "status": req.status})
        return req

