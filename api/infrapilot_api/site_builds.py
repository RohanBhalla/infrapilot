"""Building a user's static site from their repo, in their own AWS account (decision 008).

When the user previews "Deploy to my AWS account" for a site with a linked repo, the API:
1. checks their InfraPilotAccess role can start builds (access template version 3 or later);
2. downloads a snapshot of the repo's default branch through the GitHub App (their own installation),
   without its top folder, and keeps it in the artifacts bucket for a day (`uploads/<id>/repo.zip`).

After they approve, the ops Lambda copies it into the stack's SourceBucket and starts the stack's
CodeBuild project (account_ops.py). Nothing from the repo runs in our account or reaches the model.
"""

from __future__ import annotations

import io
import logging
import urllib.error
import urllib.request
import zipfile
from typing import Callable

log = logging.getLogger(__name__)

MAX_REPO_BYTES = 50 * 1024 * 1024  # a site's repo snapshot, zipped; larger ones aren't built
TIMEOUT_S = 15
PROBE_PROJECT = "infrapilot-access-check"  # doesn't exist; only whether the role may ask matters


class SnapshotError(Exception):
    """The repo couldn't be downloaded; the message says why, for the user."""


def repo_key(request_id: str) -> str:
    return f"uploads/{request_id}/repo.zip"  # uploads/ expire after a day, like site zips


def strip_top(data: bytes) -> bytes:
    """GitHub's zipball puts everything under `<owner>-<repo>-<sha>/`; CodeBuild wants the repo itself."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            parts = info.filename.split("/", 1)
            if len(parts) < 2 or not parts[1]:
                continue  # the top folder itself
            name = parts[1]
            if name.startswith("/") or ".." in name.split("/"):
                continue
            new = zipfile.ZipInfo(name, info.date_time)
            new.external_attr, new.compress_type = info.external_attr, zipfile.ZIP_DEFLATED
            dst.writestr(new, b"" if info.is_dir() else src.read(info))
    return out.getvalue()


def download(token: str, repo: str, urlopen=urllib.request.urlopen) -> bytes:
    """The default branch of `owner/name` as a zip, with the GitHub App installation token."""
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/zipball", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "infrapilot"})
    try:
        with urlopen(req, timeout=TIMEOUT_S) as resp:
            data = resp.read(MAX_REPO_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise SnapshotError(f"GitHub refused the download ({exc.code})") from exc
    except OSError as exc:
        raise SnapshotError("GitHub didn't answer in time") from exc
    if len(data) > MAX_REPO_BYTES:
        raise SnapshotError(f"the repo is over {MAX_REPO_BYTES // 2**20} MB zipped")
    return strip_top(data)


class SiteBuilds:
    """What DeployService needs: may this user's role build, and a repo snapshot for a request."""

    def __init__(self, session_for: Callable[[str], object], token_for: Callable[[str, str], str | None],
                 bucket: str, s3=None, urlopen=urllib.request.urlopen):
        if s3 is None:
            import boto3

            s3 = boto3.client("s3")
        self.session_for, self.token_for, self.bucket, self.s3 = session_for, token_for, bucket, s3
        self.urlopen = urlopen

    def can_build(self, user: str) -> bool:
        """True when the user's InfraPilotAccess role may run builds (template version 3+)."""
        try:
            self.session_for(user).client("codebuild").batch_get_projects(names=[PROBE_PROJECT])
            return True
        except Exception as exc:
            if "AccessDenied" in type(exc).__name__ or "AccessDenied" in str(exc):
                return False
            log.warning("couldn't check build access: %r", exc)
            return False

    def snapshot(self, user: str, request_id: str, repo: str) -> None:
        token = self.token_for(user, repo)
        if not token:
            raise SnapshotError(f"InfraPilot can't reach {repo} through your GitHub connection")
        data = download(token, repo, self.urlopen)
        self.s3.put_object(Bucket=self.bucket, Key=repo_key(request_id), Body=data, ContentType="application/zip")
