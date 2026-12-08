"""The GitHub App client (github_app.py) and a user's connections (connections.py), with a fake
GitHub and moto's in-memory DynamoDB."""

from __future__ import annotations

import io
import json
import urllib.error

import boto3
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from moto import mock_aws

from infrapilot_api.connections import AwsRoleIn, Connections, GitHubCallbackIn
from infrapilot_api.github_app import GitHubApp
from infrapilot_api.service import BadRequest, NotFound

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption()).decode()
NOW = 1_800_000_000


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeGitHub:
    """Answers the few GitHub endpoints the app uses; records every request."""

    def __init__(self, installations=({"id": 11, "account": {"login": "me"}},), repo_installation=11):
        self.requests, self.installations, self.repo_installation = [], list(installations), repo_installation

    def __call__(self, req, timeout=None):
        url, auth = req.full_url, req.get_header("Authorization")
        self.requests.append((req.get_method(), url, auth))
        if url == "https://github.com/login/oauth/access_token":
            body = dict(x.split("=") for x in req.data.decode().split("&"))
            if body["code"] != "good-code":
                return Resp(json.dumps({"error": "bad_verification_code"}).encode())
            assert body["client_secret"] == "shh"
            return Resp(json.dumps({"access_token": "user-token"}).encode())
        path = url.removeprefix("https://api.github.com")
        if path == "/user":
            assert auth == "Bearer user-token"
            return Resp(json.dumps({"login": "octo"}).encode())
        if path.startswith("/user/installations"):
            return Resp(json.dumps({"installations": self.installations}).encode())
        if path.startswith("/app/installations/") and path.endswith("/access_tokens"):
            claims = jwt.decode(auth.removeprefix("Bearer "), KEY.public_key(), algorithms=["RS256"],
                                options={"verify_exp": False, "verify_iat": False})
            assert claims["iss"] == "Iv-client"
            return Resp(json.dumps({"token": f"inst-{path.split('/')[3]}"}).encode())
        if path.startswith("/installation/repositories"):
            assert auth.startswith("Bearer inst-")
            return Resp(json.dumps({"repositories": [
                {"full_name": "me/app", "private": True, "default_branch": "main"},
                {"full_name": "me/site", "private": False, "default_branch": "trunk"}]}).encode())
        if path.endswith("/installation"):
            if self.repo_installation is None:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"{}"))
            return Resp(json.dumps({"id": self.repo_installation}).encode())
        raise AssertionError(path)


def make_app(fake=None, clock=lambda: NOW):
    fake = fake or FakeGitHub()
    return GitHubApp("6105837", "Iv-client", "infrapilot-nyu", lambda: PEM, lambda: "shh",
                     urlopen=fake, clock=clock), fake


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        yield boto3.resource("dynamodb").create_table(
            TableName="sessions", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                                  {"AttributeName": "SK", "AttributeType": "S"}])


# The app ----------------------------------------------------------------------------------------

def test_app_jwt_is_short_and_signed_with_the_private_key():
    app, _ = make_app()
    claims = jwt.decode(app._jwt(), KEY.public_key(), algorithms=["RS256"], options={"verify_exp": False,
                                                                                       "verify_iat": False})
    assert claims["iss"] == "Iv-client" and claims["exp"] - claims["iat"] <= 600


def test_installation_tokens_are_reused_until_near_expiry():
    t = [NOW]
    app, fake = make_app(clock=lambda: t[0])
    assert app.installation_token(11) == app.installation_token(11) == "inst-11"
    assert sum(1 for _, url, _ in fake.requests if url.endswith("/access_tokens")) == 1
    t[0] += 51 * 60
    app.installation_token(11)
    assert sum(1 for _, url, _ in fake.requests if url.endswith("/access_tokens")) == 2


def test_install_and_authorize_links_carry_the_state():
    app, _ = make_app()
    assert app.install_url("abc") == "https://github.com/apps/infrapilot-nyu/installations/new?state=abc"
    assert "client_id=Iv-client" in app.authorize_url("abc") and "state=abc" in app.authorize_url("abc")


# Connections ------------------------------------------------------------------------------------

def connect(table, fake=None):
    app, fake = make_app(fake)
    conns = Connections(table, app, clock=lambda: NOW)
    start = conns.start_github("alice")
    state = start["install_url"].split("state=")[1]
    return conns, fake, state


def test_connecting_github_checks_the_installation_and_saves_it(table):
    conns, fake, state = connect(table)
    out = conns.finish_github("alice", GitHubCallbackIn(code="good-code", state=state, installation_id="11"))
    assert out["github"] == {"login": "octo", "installations": [{"id": 11, "account": "me"}]}
    assert conns.get("alice")["github"]["login"] == "octo" and conns.get("bob")["github"] is None
    assert not any("user-token" in str(i) for i in table.scan()["Items"])  # the user token isn't kept


def test_the_state_works_once_and_only_for_the_user_who_started(table):
    conns, _, state = connect(table)
    with pytest.raises(BadRequest, match="expired or was already used"):
        conns.finish_github("mallory", GitHubCallbackIn(code="good-code", state=state))
    conns.finish_github("alice", GitHubCallbackIn(code="good-code", state=state))
    with pytest.raises(BadRequest):
        conns.finish_github("alice", GitHubCallbackIn(code="good-code", state=state))


def test_an_expired_state_is_refused(table):
    conns, _, state = connect(table)
    conns.clock = lambda: NOW + 16 * 60
    with pytest.raises(BadRequest, match="expired"):
        conns.finish_github("alice", GitHubCallbackIn(code="good-code", state=state))


def test_a_bad_code_or_no_installation_is_refused(table):
    conns, _, state = connect(table)
    with pytest.raises(BadRequest, match="didn't accept"):
        conns.finish_github("alice", GitHubCallbackIn(code="stolen", state=state))
    conns, _, state = connect(table, FakeGitHub(installations=()))
    out = conns.finish_github("alice", GitHubCallbackIn(code="good-code", state=state))
    # Signed in but not installed: not connected, and sent on to install it (with a new state).
    assert out["github"] is None and out["install_url"].startswith("https://github.com/apps/infrapilot-nyu/")
    assert out["install_url"].split("state=")[1] != state


def test_repos_come_from_the_users_installations(table):
    conns, _, state = connect(table)
    with pytest.raises(NotFound):
        conns.repos("alice")
    conns.finish_github("alice", GitHubCallbackIn(code="good-code", state=state))
    repos = conns.repos("alice")
    assert [r["full_name"] for r in repos] == ["me/app", "me/site"]
    assert repos[0] == {"full_name": "me/app", "private": True, "default_branch": "main", "installation_id": 11}


def test_a_repo_client_only_for_the_users_own_installation(table):
    conns, fake, state = connect(table)
    assert conns.client_for("alice", "me/app") is None  # not connected yet
    conns.finish_github("alice", GitHubCallbackIn(code="good-code", state=state))
    assert conns.client_for("alice", "me/app").token == "inst-11"
    assert conns.token_for("alice", "me/app") == "inst-11"
    fake.repo_installation = 99  # installed, but by someone else
    assert conns.client_for("alice", "other/app") is None
    fake.repo_installation = None  # not installed at all
    assert conns.token_for("alice", "other/app") is None
    assert conns.client_for("alice", "not a repo") is None


def test_disconnecting_removes_github(table):
    conns, _, state = connect(table)
    conns.finish_github("alice", GitHubCallbackIn(code="good-code", state=state))
    assert conns.disconnect("alice", "github")["github"] is None
    with pytest.raises(NotFound):
        conns.disconnect("alice", "slack")


def test_the_chat_reads_a_linked_repo_with_the_users_app_token():
    from infrapilot_api.service import ChatService
    from infrapilot_api.sessions import InMemorySessionStore

    asked = []

    def token(user, repo):
        asked.append((user, repo))
        return "inst-11" if repo == "me/app" else None

    chat = ChatService(InMemorySessionStore(), lambda: None, lambda llm: None, repo_token=token)
    reader = chat._reader("alice", "Containerize https://github.com/me/app please")
    assert reader.token == "inst-11" and asked == [("alice", "me/app")]
    assert chat._reader("alice", "Containerize github.com/other/repo") is None  # public reader then
    assert chat._reader("alice", "no link here") is None


# AWS ------------------------------------------------------------------------------------------

TEMPLATE = "https://infrapilot-public.s3.amazonaws.com/onboarding/infrapilot-access.json"
ROLE = "arn:aws:iam::123456789012:role/InfraPilotAccess"  # moto's account


class RefusingSts:
    def __init__(self):
        self.calls = []

    def assume_role(self, **kw):
        from botocore.exceptions import ClientError

        self.calls.append(kw)
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "AssumeRole")


def test_connect_aws_link_carries_a_stable_per_user_external_id(table):
    import urllib.parse

    conns = Connections(table, None, clock=lambda: NOW, access_template_url=TEMPLATE)
    first = conns.start_aws("alice")["launch_url"]
    assert first.startswith("https://console.aws.amazon.com/cloudformation/home?region=us-east-1#/stacks/quickcreate?")
    q = urllib.parse.parse_qs(first.split("quickcreate?")[1])
    assert q["templateURL"] == [TEMPLATE] and q["stackName"] == ["InfraPilotAccess"]
    assert len(q["param_ExternalId"][0]) >= 16
    assert conns.start_aws("alice")["launch_url"] == first  # same ID on a second try
    assert conns.start_aws("bob")["launch_url"] != first  # every user has their own
    assert conns.get("alice")["aws"] is None and conns.get("alice")["aws_available"] is True


def test_verifying_assumes_the_role_with_the_users_external_id(table):
    conns = Connections(table, None, clock=lambda: NOW, access_template_url=TEMPLATE)
    link = conns.start_aws("alice")["launch_url"]
    external_id = link.split("param_ExternalId=")[1]
    out = conns.finish_aws("alice", AwsRoleIn(role_arn=f"  {ROLE} "))
    assert out["aws"] == {"account_id": "123456789012", "role_arn": ROLE}
    session = conns.aws_session("alice")
    assert session.get_credentials().access_key  # temporary keys from the role
    sts = RefusingSts()
    conns._sts = sts
    with pytest.raises(BadRequest, match="can't reach AWS account 123456789012"):  # e.g. stack deleted
        conns.aws_session("alice")
    assert sts.calls[0]["ExternalId"] == external_id and sts.calls[0]["RoleArn"] == ROLE


def test_a_role_that_refuses_us_or_a_wrong_arn_is_not_saved(table):
    conns = Connections(table, None, clock=lambda: NOW, access_template_url=TEMPLATE, sts=RefusingSts())
    with pytest.raises(BadRequest, match="Start from the Connect AWS button"):
        conns.finish_aws("alice", AwsRoleIn(role_arn=ROLE))
    conns.start_aws("alice")
    with pytest.raises(BadRequest, match="couldn't use that role"):
        conns.finish_aws("alice", AwsRoleIn(role_arn=ROLE))
    with pytest.raises(BadRequest, match="doesn't look like"):
        conns.finish_aws("alice", AwsRoleIn(role_arn="arn:aws:iam::123456789012:role/Admin"))
    assert conns.get("alice")["aws"] is None
    with pytest.raises(BadRequest, match="Connect your AWS account"):
        conns.aws_session("alice")


def test_disconnecting_aws(table):
    conns = Connections(table, None, clock=lambda: NOW, access_template_url=TEMPLATE)
    conns.start_aws("alice")
    conns.finish_aws("alice", AwsRoleIn(role_arn=ROLE))
    assert conns.disconnect("alice", "aws")["aws"] is None


def test_without_the_template_connecting_aws_is_not_offered(table):
    from infrapilot_api.service import Unavailable

    conns = Connections(table, None)
    assert conns.get("alice")["aws_available"] is False
    with pytest.raises(Unavailable):
        conns.start_aws("alice")
