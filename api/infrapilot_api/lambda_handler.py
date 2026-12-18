"""Chat API on AWS Lambda behind API Gateway (HTTP API, payload v2) with a Cognito JWT authorizer.

Powertools routes the request; the logic is the same ChatService the local FastAPI app uses.
API Gateway checks the token and adds the CORS headers, so neither happens here.

Environment: SESSIONS_TABLE, OPENAI_KEY_PARAM (SSM SecureString name), INFRAPILOT_BACKEND=kb,
INFRAPILOT_KB_ID, INFRAPILOT_DATA_DIR (bundled versions.json), ARTIFACTS_BUCKET (saved plans),
INFRAPILOT_VALIDATOR_FUNCTION (the Lambda that runs the linters on generated files),
REQUESTS_TABLE (deploy requests), SANDBOX_BOUNDARY_ARN (InfraPilotSandbox's permissions boundary),
DEPLOY_STATE_MACHINE and TEARDOWN_STATE_MACHINE (the sandbox workflows), GITHUB_TOKEN_PARAM (SSM
SecureString name) and GITHUB_SAMPLE_REPO (the repo workflows are opened in as pull requests).
GITHUB_APP_ID, GITHUB_APP_CLIENT_ID, GITHUB_APP_SLUG, GITHUB_APP_KEY_PARAM and
GITHUB_APP_SECRET_PARAM (SSM SecureString names) turn on the InfraPilot GitHub App: connecting
GitHub, reading users' private repos and opening pull requests in their own repos.
ACCESS_TEMPLATE_URL (the public S3 URL of the customer access template) turns on connecting AWS.
INFRAPILOT_CHAT_QUEUE (SQS URL) enables queued messages and the authenticated job status route.
SLACK_SIGNING_SECRET_PARAM and SLACK_BOT_TOKEN_PARAM (SSM SecureString names) turn on
POST /slack/events, "@infrapilot" in Slack (slack.py); INFRAPILOT_SITE_URL is linked from its replies.
"""

from __future__ import annotations

import json
import os

from aws_lambda_powertools import Logger
from aws_lambda_powertools.event_handler import APIGatewayHttpResolver, Response, content_types
from aws_lambda_powertools.logging.utils import copy_config_to_registered_loggers
from aws_lambda_powertools.utilities import parameters
from pydantic import ValidationError

from .actions import MessageIn as QueueMessageIn, ResourceActions, UploadCheckIn, UploadIn
from .artifacts import S3PlanStore, S3SiteUploads
from .connections import AwsRoleIn, Connections, GitHubCallbackIn
from .aws_deployer import AccountDeployer, StepFunctionsDeployer
from .deploy_requests import DynamoRequestStore
from .deploys import DeployRequestIn, DeployService, RejectIn
from .site_builds import SiteBuilds
from .dynamo import DynamoSessionStore
from .github_app import GitHubApp
from .github_pr import GitHub, PullRequestIn, PullRequestService, configured_repo
from .message_jobs import MessageJobs
from .rate_limit import RateLimited, RateLimiter
from .schemas import MessageIn
from .service import ChatError, ChatService, Unauthorized, Unavailable, build_answers, build_assistant
from .slack import SlackClient, SlackEvents

logger = Logger(service="infrapilot-chat")
copy_config_to_registered_loggers(source_logger=logger)  # JSON logs from rag/assistant too
app = APIGatewayHttpResolver()


def _answers():
    # Read the key once per Lambda instance; it stays in memory, never in an environment
    # variable that the console would show.
    if not os.environ.get("OPENAI_API_KEY"):
        os.environ["OPENAI_API_KEY"] = parameters.get_parameter(os.environ["OPENAI_KEY_PARAM"], decrypt=True)
    return build_answers()


bucket = os.environ.get("ARTIFACTS_BUCKET")
plans = S3PlanStore(bucket) if bucket else None
chat = ChatService(DynamoSessionStore(os.environ.get("SESSIONS_TABLE", "")), _answers, build_assistant, plans=plans)
queue_url = os.environ.get("INFRAPILOT_CHAT_QUEUE")
jobs = MessageJobs(chat, bucket, queue_url) if queue_url and bucket else None
limits = RateLimiter(chat.store.table)


class _NoDeployer:
    """Until the request workflow is deployed, requests can be made and read but not deployed."""

    def start(self, req, bundle):
        raise Unavailable("sandbox deploys aren't set up yet")

    teardown = start

    def logs(self, req, after):
        raise Unavailable("sandbox deploys aren't set up yet")


deployer = StepFunctionsDeployer(os.environ["DEPLOY_STATE_MACHINE"], os.environ["TEARDOWN_STATE_MACHINE"], bucket) \
    if os.environ.get("DEPLOY_STATE_MACHINE") and bucket else _NoDeployer()

github_app = GitHubApp(
    os.environ["GITHUB_APP_ID"], os.environ["GITHUB_APP_CLIENT_ID"], os.environ["GITHUB_APP_SLUG"],
    lambda: parameters.get_parameter(os.environ["GITHUB_APP_KEY_PARAM"], decrypt=True),
    lambda: parameters.get_parameter(os.environ["GITHUB_APP_SECRET_PARAM"], decrypt=True),
) if os.environ.get("GITHUB_APP_ID") else None
connections = Connections(chat.store.table, github_app,
                          access_template_url=os.environ.get("ACCESS_TEMPLATE_URL"))
account_deployer = AccountDeployer(os.environ["ACCOUNT_STATE_MACHINE"], bucket,
                                   lambda user: connections.aws_session(user, 900)) \
    if os.environ.get("ACCOUNT_STATE_MACHINE") and bucket else None
site_builds = SiteBuilds(lambda user: connections.aws_session(user, 900), connections.token_for, bucket) \
    if github_app and account_deployer else None  # a site built from its repo in the user's account
deploys = DeployService(DynamoRequestStore(os.environ["REQUESTS_TABLE"]), plans, deployer,
                        os.environ.get("SANDBOX_BOUNDARY_ARN", ""), S3SiteUploads(bucket) if bucket else None,
                        account_deployer, connections.account_id, site_builds) \
    if os.environ.get("REQUESTS_TABLE") else None
chat.deploys = deploys  # "delete my site" in the chat
actions = ResourceActions(deploys, lambda user: connections.aws_session(user, 900), connections.account_id) \
    if deploys else None
if github_app:
    chat.repo_token = connections.token_for  # the chat can read the user's private repos
pulls = PullRequestService(
    plans, configured_repo(os.environ.get("GITHUB_SAMPLE_REPO")),
    (lambda: GitHub(parameters.get_parameter(os.environ["GITHUB_TOKEN_PARAM"], decrypt=True)))
    if os.environ.get("GITHUB_TOKEN_PARAM") else None,
    connections.client_for if github_app else None)


def _deploys() -> DeployService:
    if deploys is None:
        raise Unavailable("deploy requests aren't set up")
    return deploys


def _user() -> str:
    claims = app.current_event.request_context.authorizer.jwt_claim or {}
    if not claims.get("sub"):  # only reachable if a route is deployed without the authorizer
        raise Unauthorized("authenticated Cognito user is required")
    return claims["sub"]


def _json(status: int, body) -> Response:
    data = body.model_dump_json() if hasattr(body, "model_dump_json") else json.dumps(body)
    return Response(status_code=status, content_type=content_types.APPLICATION_JSON, body=data)


@app.exception_handler(ChatError)
def _chat_error(exc: ChatError) -> Response:
    return _json(exc.status, {"detail": str(exc)})


@app.exception_handler(RateLimited)
def _rate_limited(exc: RateLimited) -> Response:
    return Response(status_code=429, content_type=content_types.APPLICATION_JSON,
                    body=json.dumps({"detail": str(exc)}), headers={"Retry-After": str(exc.retry_after)})


@app.exception_handler(ValidationError)
def _invalid(exc: ValidationError) -> Response:
    return _json(422, {"detail": exc.errors(include_url=False, include_context=False)})


@app.get("/health")
def health():
    return _json(200, {"status": "ok"})


# Slack (slack.py): "@infrapilot ..." in a channel. No Cognito here: Slack signs every request instead.
slack_events = SlackEvents(
    chat.store.table, chat.store, jobs, limits,
    SlackClient(lambda: parameters.get_parameter(os.environ["SLACK_BOT_TOKEN_PARAM"], decrypt=True)),
    lambda: parameters.get_parameter(os.environ["SLACK_SIGNING_SECRET_PARAM"], decrypt=True),
) if os.environ.get("SLACK_SIGNING_SECRET_PARAM") and os.environ.get("SLACK_BOT_TOKEN_PARAM") and jobs else None


@app.post("/slack/events")
def slack_event():
    if slack_events is None:
        raise Unavailable("the Slack app isn't set up")
    status, body = slack_events.handle(app.current_event.headers or {}, app.current_event.decoded_body or "")
    return _json(status, body)


@app.post("/sessions")
def create_session():
    s = chat.create_session(_user())
    return _json(201, {"id": s.id, "created_at": s.created_at.isoformat()})


@app.get("/sessions/<session_id>")
def read_session(session_id: str):
    return _json(200, chat.get_session(_user(), session_id))


@app.post("/sessions/<session_id>/messages")
def post_message(session_id: str):
    body = MessageIn.model_validate_json(app.current_event.body or "")
    limits.hit(_user(), "message")
    if jobs:
        return _json(202, jobs.submit(_user(), session_id, body))
    return _json(200, chat.post_message(_user(), session_id, body))


@app.get("/sessions/<session_id>/jobs/<job_id>")
def read_message_job(session_id: str, job_id: str):
    if jobs is None:
        raise Unavailable("background chat isn't configured")
    return _json(200, jobs.get(_user(), session_id, job_id))


@app.post("/requests")
def create_request():
    body = DeployRequestIn.model_validate_json(app.current_event.body or "")
    limits.hit(_user(), "deploy")
    return _json(201, _deploys().create(_user(), body.session_id, body.message_id, body.target))


@app.get("/requests")
def list_requests():
    return _json(200, [r.model_dump(mode="json") for r in _deploys().history(_user())])


@app.get("/requests/<request_id>")
def read_request(request_id: str):
    return _json(200, _deploys().get(_user(), request_id))


@app.post("/requests/<request_id>/approve")
def approve_request(request_id: str):
    return _json(200, _deploys().approve(_user(), request_id))


@app.post("/requests/<request_id>/upload")
def upload_link(request_id: str):
    return _json(200, _deploys().upload_link(_user(), request_id))


@app.post("/requests/<request_id>/upload/check")
def check_upload(request_id: str):
    return _json(200, _deploys().check_upload(_user(), request_id))


@app.post("/requests/<request_id>/reject")
def reject_request(request_id: str):
    raw = app.current_event.body
    body = RejectIn.model_validate_json(raw) if raw else RejectIn()
    return _json(200, _deploys().reject(_user(), request_id, body.feedback))


@app.post("/requests/<request_id>/teardown")
def teardown_request(request_id: str):
    return _json(200, _deploys().teardown(_user(), request_id))


@app.get("/requests/<request_id>/logs")
def request_logs(request_id: str):
    after = app.current_event.get_query_string_value("next")
    return _json(200, _deploys().logs(_user(), request_id, after[:200] if after else None))


def _actions() -> ResourceActions:
    if actions is None:
        raise Unavailable("actions aren't set up")
    return actions


@app.post("/requests/<request_id>/actions/upload")
def action_upload_link(request_id: str):
    body = UploadIn.model_validate_json(app.current_event.body or "")
    limits.hit(_user(), "action")
    return _json(200, _actions().upload_link(_user(), request_id, body))


@app.post("/requests/<request_id>/actions/upload/check")
def action_upload_check(request_id: str):
    body = UploadCheckIn.model_validate_json(app.current_event.body or "")
    return _json(200, _actions().check_upload(_user(), request_id, body))


@app.post("/requests/<request_id>/actions/message")
def action_send_message(request_id: str):
    raw = app.current_event.body
    body = QueueMessageIn.model_validate_json(raw) if raw else QueueMessageIn()
    limits.hit(_user(), "action")
    return _json(200, _actions().send_message(_user(), request_id, body))


@app.post("/pull-requests")
def open_pull_request():
    body = PullRequestIn.model_validate_json(app.current_event.body or "")
    limits.hit(_user(), "pull_request")
    return _json(201, pulls.open(_user(), body.session_id, body.message_id, body.repo))


@app.get("/connections")
def read_connections():
    return _json(200, connections.get(_user()))


@app.post("/connections/github/start")
def start_github():
    return _json(200, connections.start_github(_user()))


@app.post("/connections/github")
def finish_github():
    body = GitHubCallbackIn.model_validate_json(app.current_event.body or "")
    return _json(200, connections.finish_github(_user(), body))


@app.post("/connections/aws/start")
def start_aws():
    return _json(200, connections.start_aws(_user()))


@app.post("/connections/aws")
def finish_aws():
    body = AwsRoleIn.model_validate_json(app.current_event.body or "")
    return _json(200, connections.finish_aws(_user(), body))


@app.get("/connections/github/repos")
def github_repos():
    return _json(200, connections.repos(_user()))


@app.delete("/connections/<kind>")
def disconnect(kind: str):
    return _json(200, connections.disconnect(_user(), kind))


@logger.inject_lambda_context(clear_state=True)
def lambda_handler(event, context):
    return app.resolve(event, context)
