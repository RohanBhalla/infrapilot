"""scripts/sync_knowledge.sh refuses a sync that would delete most of the Knowledge Base.

A fake `aws` on PATH stands in for AWS: it says how many files the bucket has and how many the
sync would delete, and logs what the script runs. No AWS calls.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sync_knowledge.sh"

FAKE_AWS = """#!/usr/bin/env bash
echo "$*" >> "$AWS_LOG"
case "$*" in
  "cloudformation describe-stacks"*) echo fake-output ;;
  # Like the real CLI, `s3 ls` exits 1 when there's nothing to list.
  "s3 ls"*) for ((i=1; i<=FAKE_REMOTE; i++)); do echo "2026-12-01 00:00:00 100 kb_export/f$i.md"; done
            [ "$FAKE_REMOTE" -gt 0 ] || exit 1 ;;
  # A C-style loop: `seq 1 0` counts down on macOS instead of printing nothing.
  "s3 sync"*"--dryrun"*) for ((i=1; i<=FAKE_DELETES; i++)); do echo "(dryrun) delete: s3://b/kb_export/f$i.md"; done ;;
  "bedrock-agent start-ingestion-job"*) echo job-1 ;;
  "bedrock-agent get-ingestion-job"*"--output text"*) echo COMPLETE ;;
  *) ;;
esac
"""


@pytest.fixture
def run(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "aws").write_text(FAKE_AWS)
    (bin_dir / "aws").chmod(0o755)
    export = tmp_path / "kb_export"
    export.mkdir()
    log = tmp_path / "aws.log"

    def run(*args, local=10, remote=10, deletes=0, max_pct=None):
        log.unlink(missing_ok=True)  # each run starts with an empty log
        for i in range(local):
            (export / f"f{i}.md").write_text("chunk")
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "AWS_LOG": str(log),
               "KB_EXPORT_DIR": str(export), "FAKE_REMOTE": str(remote), "FAKE_DELETES": str(deletes)}
        if max_pct is not None:
            env["MAX_DELETE_PCT"] = str(max_pct)
        result = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)
        calls = log.read_text().splitlines() if log.exists() else []
        synced = any(c.startswith("s3 sync") and "--dryrun" not in c for c in calls)
        return result, synced

    return run


def test_a_normal_sync_goes_ahead(run):
    result, synced = run(local=100, remote=100, deletes=5)  # 5% deleted: pages that really went away
    assert result.returncode == 0, result.stderr
    assert synced and "would delete: 5" in result.stdout


def test_stops_when_the_sync_would_delete_too_much(run):
    result, synced = run(local=30, remote=100, deletes=70)  # a fetch broke partway
    assert result.returncode == 1 and not synced
    assert "would delete 70 of 100 files, more than 20%" in result.stderr


def test_stops_when_the_local_folder_is_empty(run):
    result, synced = run(local=0, remote=100, deletes=100)
    assert result.returncode == 1 and not synced
    assert "is empty" in result.stderr


def test_force_syncs_anyway(run):
    result, synced = run("--force", local=30, remote=100, deletes=70)
    assert result.returncode == 0 and synced


def test_the_limit_can_be_changed(run):
    assert run(local=60, remote=100, deletes=40, max_pct=50)[1]  # 40% is under a 50% limit
    assert not run(local=60, remote=100, deletes=40)[1]  # but over the default 20%


def test_an_empty_bucket_is_a_first_upload(run):
    result, synced = run(local=10, remote=0, deletes=0)
    assert result.returncode == 0 and synced


def test_unknown_options_are_refused(run):
    result, synced = run("--froce")
    assert result.returncode == 2 and not synced
