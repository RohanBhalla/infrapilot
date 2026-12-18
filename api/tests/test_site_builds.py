"""A static site built from its repo in the user's own account (decision 008): the repo snapshot, the
access check, the deploy service's choice to build, and the ops Lambda starting and following the build."""

from __future__ import annotations

import io
import urllib.error
import zipfile

import pytest
from botocore.exceptions import ClientError

from infrapilot_api import account_ops, sandbox_handler, site_builds
from infrapilot_api.artifacts import InMemoryPlanStore
from infrapilot_api.deploy_requests import InMemoryRequestStore
from infrapilot_api.deploys import DeployService, DryRunDeployer
from infrapilot_api.site_builds import SiteBuilds, SnapshotError, repo_key, strip_top
from infrapilot_assistant.generators import generate
from infrapilot_assistant.generators.static_site import site_source

from test_account_deploys import ACCOUNT, FakeAccountDeployer, FakeCfn, account_of
from test_api import VERSIONS

REPO = "RohanBhalla/obeano-landing"
PARAMS = {"framework": "react", "source_dir": "dist", "app_dir": "project", "spa_routing": True, "ci_deploy": True}


def site_plan(repo=True):
    plan = generate("deploy_static_site", PARAMS, VERSIONS)
    if repo:
        plan.source = site_source(PARAMS, {"repo": f"github.com/{REPO}", "facts": {"package_manager": "npm"}})
    return plan


def zipball(files: dict[str, bytes], top="RohanBhalla-obeano-landing-abc123/") -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(top, b"")
        for name, body in files.items():
            z.writestr(top + name, body)
    return out.getvalue()


# The snapshot ---------------------------------------------------------------------------------

def test_the_snapshot_drops_githubs_top_folder():
    data = strip_top(zipball({"project/package.json": b"{}", "project/src/App.jsx": b"x", "../evil": b"no"}))
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert sorted(z.namelist()) == ["project/package.json", "project/src/App.jsx"]


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_download_uses_the_installation_token_and_refuses_huge_repos(monkeypatch):
    seen = {}

    def urlopen(req, timeout):
        seen["url"], seen["auth"] = req.full_url, req.headers["Authorization"]
        return Response(zipball({"index.html": b"<h1>hi</h1>"}))

    data = site_builds.download("tok", REPO, urlopen)
    assert seen == {"url": f"https://api.github.com/repos/{REPO}/zipball", "auth": "Bearer tok"}
    assert zipfile.ZipFile(io.BytesIO(data)).namelist() == ["index.html"]

    monkeypatch.setattr(site_builds, "MAX_REPO_BYTES", 10)
    with pytest.raises(SnapshotError, match="over"):
        site_builds.download("tok", REPO, urlopen)

    def refused(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
    with pytest.raises(SnapshotError, match="404"):
        site_builds.download("tok", REPO, refused)


class FakeS3:
    def __init__(self, objects=None):
        self.objects, self.puts = dict(objects or {}), []

    def put_object(self, Bucket, Key, Body, **kw):
        self.puts.append((Bucket, Key))
        self.objects[(Bucket, Key)] = Body

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}


class FakeCodeBuild:
    def __init__(self, allowed=True):
        self.allowed, self.started, self.status = allowed, [], "IN_PROGRESS"
        self.phases = []

    def batch_get_projects(self, names):
        if not self.allowed:
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "BatchGetProjects")
        return {"projects": []}

    def start_build(self, projectName):
        self.started.append(projectName)
        return {"build": {"id": f"{projectName}:1234"}}

    def batch_get_builds(self, ids):
        return {"builds": [{"id": ids[0], "buildStatus": self.status, "phases": self.phases}]}


class Session:
    def __init__(self, codebuild):
        self.codebuild = codebuild

    def client(self, name):
        assert name == "codebuild"
        return self.codebuild


def test_only_a_version_3_access_role_can_build():
    assert SiteBuilds(lambda u: Session(FakeCodeBuild()), None, "b", s3=FakeS3()).can_build("alice")
    assert not SiteBuilds(lambda u: Session(FakeCodeBuild(allowed=False)), None, "b", s3=FakeS3()).can_build("alice")


# Choosing to build (DeployService) ------------------------------------------------------------

class FakeBuilds:
    def __init__(self, can=True, fail=None):
        self.can, self.fail, self.snapshots = can, fail, []

    def can_build(self, user):
        return self.can

    def snapshot(self, user, request_id, repo):
        if self.fail:
            raise self.fail
        self.snapshots.append((user, request_id, repo))


def service(builds, plan=None, deployer=None):
    plans = InMemoryPlanStore()
    plans.save("alice", "s1", "m1", plan or site_plan())
    return DeployService(InMemoryRequestStore(), plans, DryRunDeployer(), account_deployer=deployer or FakeAccountDeployer(),
                         account_of=account_of, builds=builds)


def test_a_site_with_a_linked_repo_is_built_from_it():
    builds, deployer = FakeBuilds(), FakeAccountDeployer()
    svc = service(builds, deployer=deployer)
    req = svc.create("alice", "s1", "m1", target="account")
    assert req.build_repo == REPO

    req = svc.approve("alice", req.id)
    assert builds.snapshots == [("alice", req.id, REPO)]
    bundle = deployer.saved[req.id]
    assert bundle.site_build.repo == REPO and bundle.source_zip == repo_key(req.id)
    resources = bundle.template["Resources"]
    assert resources["SiteBuild"]["Type"] == "AWS::CodeBuild::Project"
    assert resources["BuildRole"]["Properties"]["PermissionsBoundary"] == \
        f"arn:aws:iam::{ACCOUNT}:policy/InfraPilotBoundary"
    assert "being built" in bundle.uploads["index.html"]


@pytest.mark.parametrize("builds,note", [
    (FakeBuilds(can=False), "older version"),
    (FakeBuilds(fail=SnapshotError("GitHub didn't answer in time")), "didn't answer"),
])
def test_when_it_cant_build_the_card_says_why_and_the_placeholder_is_used(builds, note):
    deployer = FakeAccountDeployer()
    svc = service(builds, deployer=deployer)
    req = svc.approve("alice", svc.create("alice", "s1", "m1", target="account").id)
    assert note in svc.requests.get(req.id).build_note
    bundle = deployer.saved[req.id]
    assert bundle.site_build is None and "SiteBuild" not in bundle.template["Resources"]


def test_an_uploaded_build_wins_over_the_repo():
    builds, deployer = FakeBuilds(), FakeAccountDeployer()
    svc = service(builds, deployer=deployer)
    req = svc.create("alice", "s1", "m1", target="account")
    svc.requests.transition(req.id, {"pending"}, site_files=3, site_bytes=100)
    svc.uploads = type("U", (), {"exists": lambda self, rid: True})()
    svc.approve("alice", req.id)
    assert builds.snapshots == [] and svc.requests.get(req.id).build_repo is None
    assert deployer.saved[req.id].site_build is None


def test_sandboxes_and_sites_without_a_repo_arent_built():
    svc = service(FakeBuilds(), plan=site_plan(repo=False))
    assert svc.create("alice", "s1", "m1", target="account").build_repo is None
    svc = service(FakeBuilds())
    assert svc.create("alice", "s1", "m1").build_repo is None  # the sandbox never runs users' code


# Starting and following the build (account_ops) -----------------------------------------------

@pytest.fixture
def ops(monkeypatch):
    deployer = FakeAccountDeployer()
    svc = service(FakeBuilds(), deployer=deployer)
    req = svc.approve("alice", svc.create("alice", "s1", "m1", target="account").id)
    svc.requests.transition(req.id, {"previewing"}, status="deploying")
    cfn, codebuild = SiteCfn(), FakeCodeBuild()
    user_s3, ours = FakeS3(), FakeS3({("artifacts", repo_key(req.id)): b"zip"})
    monkeypatch.setenv("ARTIFACTS_BUCKET", "artifacts")
    monkeypatch.setattr(sandbox_handler, "_service", lambda: svc)
    monkeypatch.setattr(sandbox_handler, "_bundle", lambda rid: deployer.saved[rid])
    monkeypatch.setattr(sandbox_handler, "client", lambda name: ours)
    monkeypatch.setattr(account_ops, "_clients", lambda r: (cfn, user_s3))
    monkeypatch.setattr(account_ops, "_session", lambda r: Session(codebuild))
    return svc, req, codebuild, user_s3


class SiteCfn(FakeCfn):
    def describe_stacks(self, StackName):
        outputs = {"SiteUrl": "https://d1.cloudfront.net", "BucketName": "infrapilot-x-sitebucket-1",
                   "SourceBucket": "infrapilot-x-sourcebucket-1", "BuildProject": "infrapilot-x-build"}
        return {"Stacks": [{"StackStatus": self.stack,
                            "Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in outputs.items()]}]}


def check(req):
    return account_ops.account_check({"request_id": req.id, "mode": "apply"})


def test_the_build_starts_once_the_stack_is_up_and_is_followed_to_the_end(ops):
    svc, req, codebuild, user_s3 = ops
    assert check(req) == {"done": False}  # stack up: the build starts
    assert codebuild.started == ["infrapilot-x-build"]
    assert ("infrapilot-x-sourcebucket-1", "source.zip") in user_s3.puts
    assert ("infrapilot-x-sitebucket-1", "index.html") in user_s3.puts  # "being built" meanwhile
    assert svc.requests.get(req.id).build_id == "infrapilot-x-build:1234"

    assert check(req) == {"done": False} and len(codebuild.started) == 1  # still building: not started twice
    codebuild.status = "SUCCEEDED"
    assert check(req) == {"done": True}
    account_ops.account_finish({"request_id": req.id, "mode": "apply"})
    got = svc.requests.get(req.id)
    assert got.status == "deployed" and got.outputs["Build"] == f"Built from {REPO}"
    assert got.outputs["BuildLogs"].startswith(f"https://us-east-1.console.aws.amazon.com/codesuite/codebuild/{ACCOUNT}/")
    assert "SourceBucket" not in got.outputs and "BuildProject" not in got.outputs
    assert user_s3.puts.count(("infrapilot-x-sitebucket-1", "index.html")) == 1  # the build's page stays


def test_a_failed_build_says_where_it_failed(ops):
    svc, req, codebuild, _ = ops
    check(req)
    codebuild.status, codebuild.phases = "FAILED", [{"phaseType": "BUILD", "phaseStatus": "FAILED"}]
    assert check(req) == {"done": True}
    account_ops.account_finish({"request_id": req.id, "mode": "apply"})
    got = svc.requests.get(req.id)
    assert got.status == "deployed" and "failed while building" in got.outputs["Note"]


def test_a_build_that_cant_start_still_finishes_the_deploy_with_a_note(ops, monkeypatch):
    svc, req, codebuild, user_s3 = ops

    def broken(name):
        raise RuntimeError("no snapshot")
    monkeypatch.setattr(sandbox_handler, "client", broken)
    assert check(req) == {"done": True}
    account_ops.account_finish({"request_id": req.id, "mode": "apply"})
    got = svc.requests.get(req.id)
    assert got.status == "deployed" and "didn't start" in got.outputs["Note"] and codebuild.started == []
    assert ("infrapilot-x-sitebucket-1", "index.html") in user_s3.puts
