
from pathlib import Path

import json
import pytest

from infrapilot_data.s3_sync import sync_incremental_exports


class FakeS3:
    def __init__(self):
        self.uploads = []
        self.deletions = []
        self.operations = []

    def upload_file(self, filename, bucket, key):
        self.uploads.append((Path(filename).name, bucket, key))
        self.operations.append(("upload", key))

    def delete_object(self, Bucket, Key):
        self.deletions.append((Bucket, Key))
        self.operations.append(("delete", Key))


@pytest.fixture
def export_dir(tmp_path):
    folder = tmp_path / "kb_export" / "aws"
    folder.mkdir(parents=True)

    for chunk_id in ("chunk-1", "chunk-2", "chunk-new"):
        (folder / f"{chunk_id}.md").write_text(f"Content for {chunk_id}")
        (folder / f"{chunk_id}.md.metadata.json").write_text(
            '{"metadataAttributes": {}}'
        )

    return tmp_path / "kb_export"


@pytest.fixture
def manifest():
    return {
        "chunk-1": {"s3_key": "kb_export/aws/chunk-1.md"},
        "chunk-2": {"s3_key": "kb_export/aws/chunk-2.md"},
    }


@pytest.fixture
def pending_path(tmp_path):
    return tmp_path / "reports" / "pending_s3_sync.json"


def sync(s3, export_dir, manifest, changes, pending_path):
    return sync_incremental_exports(
        s3_client=s3,
        bucket="test-bucket",
        export_dir=export_dir,
        manifest=manifest,
        changes=changes,
        pending_path=pending_path,
    )


def test_new_chunk_uploads_markdown_and_metadata(
    export_dir, manifest, pending_path
):
    s3 = FakeS3()

    result = sync(
        s3,
        export_dir,
        manifest,
        {"new": ["chunk-1"]},
        pending_path,
    )

    assert len(s3.uploads) == 2
    assert {item[2] for item in s3.uploads} == {
        "kb_export/aws/chunk-1.md",
        "kb_export/aws/chunk-1.md.metadata.json",
    }
    assert result["changed"] is True
    assert result["pending_uploads"] == []


def test_metadata_only_change_uploads_only_metadata(
    export_dir, manifest, pending_path
):
    s3 = FakeS3()

    sync(
        s3,
        export_dir,
        manifest,
        {"metadata_changed": ["chunk-1"]},
        pending_path,
    )

    assert len(s3.uploads) == 1
    assert s3.uploads[0][2] == "kb_export/aws/chunk-1.md.metadata.json"


def test_unchanged_chunk_is_not_uploaded(
    export_dir, manifest, pending_path
):
    s3 = FakeS3()

    result = sync(
        s3,
        export_dir,
        manifest,
        {"unchanged": ["chunk-1"]},
        pending_path,
    )

    assert s3.uploads == []
    assert s3.deletions == []
    assert result["changed"] is False


def test_confirmed_deletion_removes_markdown_and_metadata(pending_path):
    s3 = FakeS3()

    result = sync(
        s3,
        Path("/unused"),
        {},
        {
            "deleted": [
                {
                    "chunk_id": "chunk-1",
                    "s3_key": "kb_export/aws/chunk-1.md",
                    "metadata_key": "kb_export/aws/chunk-1.md.metadata.json",
                }
            ]
        },
        pending_path,
    )

    assert s3.deletions == [
        ("test-bucket", "kb_export/aws/chunk-1.md"),
        ("test-bucket", "kb_export/aws/chunk-1.md.metadata.json"),
    ]
    assert result["changed"] is True


def test_unconfirmed_removed_chunk_is_not_deleted(pending_path):
    s3 = FakeS3()

    result = sync(
        s3,
        Path("/unused"),
        {},
        {"removed": ["chunk-1"]},
        pending_path,
    )

    assert s3.deletions == []
    assert result["changed"] is False


def test_invalid_deletion_key_is_rejected(pending_path):
    s3 = FakeS3()

    with pytest.raises(ValueError, match="Invalid Knowledge Base S3 key"):
        sync(
            s3,
            Path("/unused"),
            {},
            {
                "deleted": [
                    {
                        "chunk_id": "chunk-1",
                        "s3_key": "../outside/file.md",
                        "metadata_key": "kb_export/aws/file.md.metadata.json",
                    }
                ]
            },
            pending_path,
        )

    assert s3.deletions == []


def test_failed_upload_is_saved_for_retry(
    export_dir, manifest, pending_path
):
    class FailingS3(FakeS3):
        def upload_file(self, filename, bucket, key):
            raise RuntimeError("Simulated upload failure")

    s3 = FailingS3()

    with pytest.raises(RuntimeError, match="Simulated upload failure"):
        sync(
            s3,
            export_dir,
            manifest,
            {"new": ["chunk-1"]},
            pending_path,
        )

    pending = json.loads(pending_path.read_text())

    assert set(pending["uploads"]) == {
        "kb_export/aws/chunk-1.md",
        "kb_export/aws/chunk-1.md.metadata.json",
    }
    assert pending["deletes"] == []


def test_successful_uploads_are_not_repeated_when_deletion_fails(
    export_dir, manifest, pending_path
):
    class FailingDeleteS3(FakeS3):
        def delete_object(self, Bucket, Key):
            raise RuntimeError("Simulated deletion failure")

    s3 = FailingDeleteS3()

    changes = {
        "new": ["chunk-1"],
        "deleted": [
            {
                "chunk_id": "old-chunk",
                "s3_key": "kb_export/aws/old-chunk.md",
                "metadata_key": "kb_export/aws/old-chunk.md.metadata.json",
            }
        ],
    }

    with pytest.raises(RuntimeError, match="Simulated deletion failure"):
        sync(s3, export_dir, manifest, changes, pending_path)

    assert len(s3.uploads) == 2

    pending = json.loads(pending_path.read_text())

    assert pending["uploads"] == []
    assert set(pending["deletes"]) == {
        "kb_export/aws/old-chunk.md",
        "kb_export/aws/old-chunk.md.metadata.json",
    }


def test_retry_processes_pending_deletions_without_reuploading(
    export_dir, manifest, pending_path
):
    class FailingDeleteS3(FakeS3):
        def delete_object(self, Bucket, Key):
            raise RuntimeError("Simulated deletion failure")

    changes = {
        "new": ["chunk-1"],
        "deleted": [
            {
                "chunk_id": "old-chunk",
                "s3_key": "kb_export/aws/old-chunk.md",
                "metadata_key": "kb_export/aws/old-chunk.md.metadata.json",
            }
        ],
    }

    with pytest.raises(RuntimeError):
        sync(FailingDeleteS3(), export_dir, manifest, changes, pending_path)

    # The next run retries the saved operations.
    retry_s3 = FakeS3()

    result = sync(
        retry_s3,
        export_dir,
        manifest,
        {},
        pending_path,
    )

    assert retry_s3.uploads == []
    assert len(retry_s3.deletions) == 2
    assert result["pending_uploads"] == []
    assert result["pending_deletes"] == []


def test_category_relocation_uploads_new_location_before_deleting_old(
    export_dir, pending_path
):
    # Create the replacement files in a different category.
    new_folder = export_dir / "kubernetes"
    new_folder.mkdir()

    (new_folder / "chunk-1.md").write_text("Updated content")
    (new_folder / "chunk-1.md.metadata.json").write_text(
        '{"metadataAttributes": {}}'
    )

    s3 = FakeS3()

    sync(
        s3,
        export_dir,
        {
            "chunk-1": {
                "s3_key": "kb_export/kubernetes/chunk-1.md"
            }
        },
        {
            "content_changed": ["chunk-1"],
            "relocated": [
                {
                    "chunk_id": "chunk-1",
                    "old_s3_key": "kb_export/aws/chunk-1.md",
                    "new_s3_key": "kb_export/kubernetes/chunk-1.md",
                }
            ],
        },
        pending_path,
    )

    assert s3.operations == [
        ("upload", "kb_export/kubernetes/chunk-1.md"),
        ("upload", "kb_export/kubernetes/chunk-1.md.metadata.json"),
        ("delete", "kb_export/aws/chunk-1.md"),
        ("delete", "kb_export/aws/chunk-1.md.metadata.json"),
    ]


def test_missing_local_export_remains_pending(
    export_dir, manifest, pending_path
):
    # Remove one expected export file before attempting upload.
    (export_dir / "aws" / "chunk-1.md").unlink()

    s3 = FakeS3()

    with pytest.raises(FileNotFoundError):
        sync(
            s3,
            export_dir,
            manifest,
            {"new": ["chunk-1"]},
            pending_path,
        )

    pending = json.loads(pending_path.read_text())

    assert "kb_export/aws/chunk-1.md" in pending["uploads"]
