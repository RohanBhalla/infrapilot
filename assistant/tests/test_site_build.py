"""Building a static site from the user's repo in their own account (decision 008): which repos get a
build, the buildspec, and the template resources `prepare` adds (which must pass cfn-lint)."""

from __future__ import annotations

import json
import subprocess

import pytest
import yaml

from infrapilot_assistant import sandbox, site_build
from infrapilot_assistant.generators import generate
from infrapilot_assistant.generators.static_site import site_source
from infrapilot_assistant.generators.validate import _find
from infrapilot_assistant.plan import SiteSource

from test_github_actions import VERSIONS

BOUNDARY = "arn:aws:iam::088850687383:policy/InfraPilotBoundary"
REACT = {"framework": "react", "source_dir": "dist", "app_dir": "project", "spa_routing": True, "ci_deploy": True}


def read(repo="github.com/acme/site", **facts):
    return {"repo": repo, "facts": facts, "notes": [], "error": None}


def test_the_source_comes_from_the_linked_repo():
    s = site_source(REACT, read(package_manager="pnpm", runtime_version="20"))
    assert s == SiteSource(repo="acme/site", app_dir="project", site_dir="project/dist", package_manager="pnpm",
                           node_version="20")
    assert site_source(REACT, None) is None
    assert site_source(REACT, {**read(), "error": "not found"}) is None
    plain = {"framework": "plain", "source_dir": "site"}
    assert site_source(plain, read()).package_manager is None  # plain files: nothing to build
    assert site_source({"framework": "plain", "source_dir": "."}, read()) is None  # the whole repo: no


def test_the_buildspec_builds_in_the_app_folder_then_uploads():
    spec = yaml.safe_load(site_build.buildspec(site_source(REACT, read(package_manager="npm", runtime_version="16"))))
    assert spec["phases"]["install"]["runtime-versions"] == {"nodejs": "22"}  # 16 isn't offered: the newest
    assert spec["phases"]["install"]["commands"][0] == 'cd "$CODEBUILD_SRC_DIR/project"'
    build = spec["phases"]["build"]["commands"]
    assert build[1] == "npm run build" and 's3 sync "$CODEBUILD_SRC_DIR/project/dist"' in build[3]
    assert "create-invalidation" in build[4]

    plain = yaml.safe_load(site_build.buildspec(site_source({"framework": "plain", "source_dir": "site"}, read())))
    assert "install" not in plain["phases"] and "s3 sync" in plain["phases"]["build"]["commands"][1]


def plan(source=True):
    p = generate("deploy_static_site", REACT, VERSIONS)
    if source:
        p.source = site_source(REACT, read(package_manager="npm"))
    return p


def test_prepare_adds_the_build_only_for_the_users_account():
    b = sandbox.prepare(plan(), "abcdefghij", BOUNDARY, target="account", build=True)
    r = b.template["Resources"]
    assert {"SourceBucket", "BuildLogs", "BuildRole", "SiteBuild"} <= set(r)
    assert r["BuildRole"]["Properties"]["PermissionsBoundary"] == BOUNDARY
    assert r["SiteBuild"]["Properties"]["Name"] == {"Fn::Sub": "${AWS::StackName}-build"}  # infrapilot-*
    assert b.site_build.repo == "acme/site" and "being built" in b.uploads["index.html"]

    for kwargs in ({"target": "account"}, {"build": True}):  # not asked, or the sandbox: never
        b = sandbox.prepare(plan(), "abcdefghij", BOUNDARY, **kwargs)
        assert "SiteBuild" not in b.template["Resources"] and b.site_build is None
    b = sandbox.prepare(plan(source=False), "abcdefghij", BOUNDARY, target="account", build=True)
    assert "SiteBuild" not in b.template["Resources"]


@pytest.mark.skipif(not _find("cfn-lint"), reason="cfn-lint not installed")
def test_the_template_with_the_build_passes_cfn_lint(tmp_path):
    b = sandbox.prepare(plan(), "abcdefghij", BOUNDARY, target="account", build=True)
    path = tmp_path / "site.json"
    path.write_text(json.dumps(b.template))
    out = subprocess.run([_find("cfn-lint"), str(path)], capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
