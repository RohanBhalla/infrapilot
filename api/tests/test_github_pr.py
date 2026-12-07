"""Opening a generated workflow as a pull request in the team sample repo, against a fake GitHub."""

from __future__ import annotations

import base64

import pytest

from infrapilot_api.artifacts import InMemoryPlanStore
from infrapilot_api.deploys import NotDeployableError
from infrapilot_api.github_pr import GitHubError, PullRequestService
from infrapilot_api.service import BadRequest, NotFound, Unavailable, UpstreamError
from infrapilot_assistant.plan import Plan, PlanFile, Validation

REPO = "team/sample"
MID = "0123456789abcdef0123456789abcdef"


class FakeGitHub:
    def __init__(self, open_prs=None, fail=None):
        self.calls, self.files, self.open_prs, self.fail = [], {}, open_prs or [], fail or {}

    def call(self, method, path, body=None):
        self.calls.append((method, path))
        for (m, prefix), status in self.fail.items():
            if m == method and path.startswith(prefix):
                raise GitHubError(status, "nope")
        if method == "GET" and "/pulls?" in path:
            return self.open_prs
        if method == "GET" and path == f"/repos/{REPO}":
            return {"default_branch": "main"}
        if method == "GET" and "/git/ref/heads/" in path:
            return {"object": {"sha": "abc"}}
        if method == "POST" and path.endswith("/git/refs"):
            assert body == {"ref": f"refs/heads/infrapilot/{MID[:12]}", "sha": "abc"}
            return {}
        if method == "GET" and "/contents/" in path:
            raise GitHubError(404, "Not Found")
        if method == "PUT":
            self.files[path] = (body, base64.b64decode(body["content"]).decode())
            return {}
        if method == "POST" and path.endswith("/pulls"):
            self.pr = body
            return {"html_url": "https://github.com/team/sample/pull/7", "number": 7}
        raise AssertionError((method, path))


def plan(intent="cicd_github_actions", files=None, status="pass"):
    return Plan(intent=intent, params={}, summary="Node.js CI: lint, test, build\nmore",
                files=files or [PlanFile(path=".github/workflows/ci.yml", content="name: CI\n")],
                setup=["Add the secret `AWS_ROLE_ARN`."], validations=[Validation(tool="actionlint", status=status)])


def service(p=None, gh=None):
    plans = InMemoryPlanStore()
    if p is not None:
        plans.save("u1", "s1", MID, p)
    gh = gh or FakeGitHub()
    return PullRequestService(plans, REPO, lambda: gh), gh


def test_opens_a_pull_request_with_the_workflow():
    svc, gh = service(plan())
    out = svc.open("u1", "s1", MID)
    assert out.url.endswith("/pull/7") and out.number == 7 and not out.existing
    assert out.branch == f"infrapilot/{MID[:12]}"
    body, content = gh.files[f"/repos/{REPO}/contents/.github/workflows/ci.yml"]
    assert content == "name: CI\n" and body["branch"] == out.branch and "sha" not in body
    assert gh.pr["title"] == "InfraPilot: Node.js CI: lint, test, build"
    assert gh.pr["base"] == "main" and "- [ ] Add the secret `AWS_ROLE_ARN`." in gh.pr["body"]
    assert "actionlint: pass" in gh.pr["body"]


def test_asking_again_returns_the_open_pull_request():
    gh = FakeGitHub(open_prs=[{"html_url": "https://github.com/team/sample/pull/3", "number": 3}])
    svc, _ = service(plan(), gh)
    out = svc.open("u1", "s1", MID)
    assert out.existing and out.number == 3
    assert [m for m, _ in gh.calls] == ["GET"]  # nothing written


def test_a_branch_left_from_an_earlier_try_is_reused():
    svc, gh = service(plan(), FakeGitHub(fail={("POST", f"/repos/{REPO}/git/refs"): 422}))
    assert svc.open("u1", "s1", MID).number == 7


def test_someone_elses_or_a_missing_plan_is_not_found():
    svc, _ = service(plan())
    with pytest.raises(NotFound):
        svc.open("u2", "s1", MID)


@pytest.mark.parametrize("p", [
    plan(intent="deploy_lambda"),
    plan(status="fail"),
    plan(files=[PlanFile(path=".github/workflows/ci.yml", content="x"), PlanFile(path="Dockerfile", content="x")]),
    plan(files=[PlanFile(path="../.github/workflows/ci.yml", content="x")]),
])
def test_only_passing_workflow_only_plans_are_opened(p):
    svc, gh = service(p)
    with pytest.raises(NotDeployableError):
        svc.open("u1", "s1", MID)
    assert gh.calls == []


def test_refused_token_and_github_errors():
    svc, _ = service(plan(), FakeGitHub(fail={("GET", f"/repos/{REPO}/pulls"): 401}))
    with pytest.raises(Unavailable, match="refused"):
        svc.open("u1", "s1", MID)
    svc, _ = service(plan(), FakeGitHub(fail={("POST", f"/repos/{REPO}/pulls"): 422}))
    with pytest.raises(UpstreamError):
        svc.open("u1", "s1", MID)


def test_not_set_up_without_a_repo_or_token():
    plans = InMemoryPlanStore()
    plans.save("u1", "s1", MID, plan())
    with pytest.raises(Unavailable):
        PullRequestService(plans, None, None).open("u1", "s1", MID)


def test_local_app_route_without_a_token_says_not_set_up(monkeypatch):
    from test_deploys import CI, ready_reply

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    client, sid, mid = ready_reply(CI)
    r = client.post("/pull-requests", json={"session_id": sid, "message_id": mid})
    assert r.status_code == 503


# The user's own repo, through the GitHub App ------------------------------------------------

def own(p, allowed=("me/app",)):
    plans = InMemoryPlanStore()
    plans.save("u1", "s1", MID, p)
    gh = FakeGitHub()
    asked = []

    def user_client(user, repo):
        asked.append((user, repo))
        return gh if repo in allowed else None

    return PullRequestService(plans, REPO, None, user_client), gh, asked


def container_plan():
    return plan(intent="containerize", files=[
        PlanFile(path="Dockerfile", content="FROM node\n"), PlanFile(path=".dockerignore", content="node_modules\n"),
        PlanFile(path="infra/container.yaml", content="Resources: {}\n"),
        PlanFile(path=".github/workflows/deploy-container.yml", content="name: d\n")])


def test_any_valid_plan_can_go_to_the_users_own_repo(monkeypatch):
    import test_github_pr as me

    monkeypatch.setattr(me, "REPO", "me/app")  # the fake answers for this repo
    svc, gh, asked = own(container_plan())
    out = svc.open("u1", "s1", MID, "me/app")
    assert out.repo == "me/app" and asked == [("u1", "me/app")]
    assert {p.split("/contents/")[1] for p in gh.files} == {
        "Dockerfile", ".dockerignore", "infra/container.yaml", ".github/workflows/deploy-container.yml"}


def test_a_repo_without_the_app_is_refused():
    svc, gh, _ = own(container_plan(), allowed=())
    with pytest.raises(BadRequest, match="isn't installed on someone/else"):
        svc.open("u1", "s1", MID, "someone/else")
    assert gh.calls == []


def test_files_outside_the_known_folders_are_never_written_to_a_users_repo():
    p = plan(intent="containerize", files=[PlanFile(path="src/evil.js", content="x")])
    svc, gh, _ = own(p)
    with pytest.raises(NotDeployableError):
        svc.open("u1", "s1", MID, "me/app")
    assert gh.calls == []


def test_a_failed_check_blocks_the_pull_request_to_a_users_repo_too():
    svc, gh, _ = own(plan(status="fail"))
    with pytest.raises(NotDeployableError):
        svc.open("u1", "s1", MID, "me/app")
