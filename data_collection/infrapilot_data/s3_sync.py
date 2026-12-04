
"""Incremental S3 synchronization with persistent retry tracking."""

import json
import os
import tempfile
from pathlib import Path, PurePosixPath


def _validate_s3_key(s3_key: str) -> None:
    """Reject keys outside the Knowledge Base export prefix."""
    if not isinstance(s3_key, str) or not s3_key.startswith("kb_export/"):
        raise ValueError(f"Invalid Knowledge Base S3 key: {s3_key!r}")

    path = PurePosixPath(s3_key)

    if ".." in path.parts or "." in path.parts:
        raise ValueError(f"Unsafe S3 key: {s3_key!r}")


def _safe_local_path(export_dir: Path, s3_key: str) -> Path:
    """Resolve an S3 key to a local export file safely."""
    _validate_s3_key(s3_key)

    relative = PurePosixPath(s3_key).relative_to("kb_export")
    root = export_dir.resolve()
    path = (root / Path(*relative.parts)).resolve()

    if root not in path.parents:
        raise ValueError(f"Path escapes export directory: {s3_key!r}")

    return path


def _save_pending(path: Path, pending: dict) -> None:
    """Atomically save pending S3 operations."""
    path.parent.mkdir(parents=True, exist_ok=True)

    fd, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
    )

    try:
        with os.fdopen(fd, "w") as file:
            json.dump(pending, file, indent=2)
            file.write("\n")

        os.replace(temporary_name, path)

    except Exception:
        Path(temporary_name).unlink(missing_ok=True)
        raise


def _load_pending(path: Path) -> dict:
    """Load pending operations or return an empty queue."""
    if not path.exists():
        return {"uploads": [], "deletes": []}

    pending = json.loads(path.read_text())

    if (
        not isinstance(pending, dict)
        or not isinstance(pending.get("uploads"), list)
        or not isinstance(pending.get("deletes"), list)
    ):
        raise ValueError(f"Invalid pending S3 sync file: {path}")

    for key in pending["uploads"] + pending["deletes"]:
        _validate_s3_key(key)

    return {
        "uploads": sorted(set(pending["uploads"])),
        "deletes": sorted(set(pending["deletes"])),
    }


def enqueue_incremental_changes(
    *,
    pending_path: Path,
    manifest: dict,
    changes: dict,
) -> dict:
    """Persist incremental S3 operations without contacting AWS."""
    pending = _load_pending(pending_path)

    desired_keys = set()

    for entry in manifest.values():
        key = entry["s3_key"]
        _validate_s3_key(key)
        desired_keys.add(key)
        desired_keys.add(f"{key}.metadata.json")

    markdown_ids = set(changes.get("new", []))
    markdown_ids.update(changes.get("content_changed", []))

    metadata_ids = set(changes.get("metadata_changed", []))

    uploads = set()

    for chunk_id in markdown_ids:
        entry = manifest.get(chunk_id)
        if not entry:
            raise ValueError(f"Missing manifest entry for {chunk_id}")

        key = entry["s3_key"]
        uploads.add(key)
        uploads.add(f"{key}.metadata.json")

    for chunk_id in metadata_ids - markdown_ids:
        entry = manifest.get(chunk_id)
        if not entry:
            raise ValueError(f"Missing manifest entry for {chunk_id}")

        uploads.add(f'{entry["s3_key"]}.metadata.json')

    deletes = set()

    for item in changes.get("deleted", []):
        deletes.add(item["s3_key"])
        deletes.add(item["metadata_key"])

    for item in changes.get("relocated", []):
        old_key = item["old_s3_key"]
        _validate_s3_key(old_key)
        deletes.add(old_key)
        deletes.add(f"{old_key}.metadata.json")

    for key in deletes:
        _validate_s3_key(key)

    # Preserve unfinished work, while removing uploads for obsolete keys.
    stale_uploads = set(pending["uploads"]) - desired_keys

    pending["uploads"] = sorted(
        (set(pending["uploads"]) - stale_uploads) | uploads
    )

    pending["deletes"] = sorted(
        (
            set(pending["deletes"])
            | stale_uploads
            | deletes
        )
        - desired_keys
        - set(pending["uploads"])
    )

    _save_pending(pending_path, pending)

    return {
        "pending_uploads": len(pending["uploads"]),
        "pending_deletes": len(pending["deletes"]),
    }

def preview_pending_sync(*, pending_path: Path) -> dict:
    """Preview pending S3 operations without contacting AWS."""
    pending = _load_pending(pending_path)

    return {
        "upload_count": len(pending["uploads"]),
        "delete_count": len(pending["deletes"]),
        "uploads": pending["uploads"],
        "deletes": pending["deletes"],
        "changed": bool(pending["uploads"] or pending["deletes"]),
    }

def sync_incremental_exports(
    *,
    s3_client,
    bucket: str,
    export_dir: Path,
    manifest: dict,
    changes: dict,
    pending_path: Path,
) -> dict:
    """Synchronize changed exports and retain unfinished operations for retry.

    All uploads must succeed before any queued deletion is attempted.
    The pending queue is updated after each successful S3 operation.
    """
    pending = _load_pending(pending_path)

    uploaded = []
    deleted = []

    # Determine which S3 objects belong in the current manifest.
    desired_keys = set()

    for entry in manifest.values():
        markdown_key = entry["s3_key"]
        metadata_key = f"{markdown_key}.metadata.json"

        _validate_s3_key(markdown_key)
        _validate_s3_key(metadata_key)

        desired_keys.update((markdown_key, metadata_key))

    # Convert new and content-changed chunks into upload operations.
    markdown_ids = set(changes.get("new", []))
    markdown_ids.update(changes.get("content_changed", []))

    metadata_ids = set(changes.get("metadata_changed", []))

    new_uploads = set()

    for chunk_id in markdown_ids:
        entry = manifest.get(chunk_id)

        if not entry:
            raise ValueError(f"Missing manifest entry for chunk {chunk_id}")

        markdown_key = entry["s3_key"]
        new_uploads.add(markdown_key)
        new_uploads.add(f"{markdown_key}.metadata.json")

    for chunk_id in metadata_ids - markdown_ids:
        entry = manifest.get(chunk_id)

        if not entry:
            raise ValueError(f"Missing manifest entry for chunk {chunk_id}")

        new_uploads.add(f'{entry["s3_key"]}.metadata.json')

    # Confirmed obsolete chunks.
    new_deletes = set()

    for item in changes.get("deleted", []):
        new_deletes.add(item["s3_key"])
        new_deletes.add(item["metadata_key"])

    # Category relocation: upload the new location and remove the old one.
    for item in changes.get("relocated", []):
        old_key = item["old_s3_key"]
        new_key = item["new_s3_key"]

        _validate_s3_key(old_key)
        _validate_s3_key(new_key)

        new_deletes.add(old_key)
        new_deletes.add(f"{old_key}.metadata.json")

    for key in new_deletes:
        _validate_s3_key(key)

    # Reconcile pending operations against the latest manifest.
    # An obsolete pending upload becomes a deletion.
    stale_uploads = set(pending["uploads"]) - desired_keys

    pending["uploads"] = sorted(
        (set(pending["uploads"]) - stale_uploads) | new_uploads
    )

    pending["deletes"] = sorted(
        (set(pending["deletes"]) | stale_uploads | new_deletes)
        - desired_keys
    )

    # An upload always takes precedence over a deletion of the same key.
    pending["deletes"] = sorted(
        set(pending["deletes"]) - set(pending["uploads"])
    )

    _save_pending(pending_path, pending)

    # Upload all pending objects before attempting any deletion.
    for key in list(pending["uploads"]):
        local_path = _safe_local_path(export_dir, key)

        if not local_path.is_file():
            raise FileNotFoundError(
                f"Expected export file does not exist: {local_path}"
            )

        s3_client.upload_file(str(local_path), bucket, key)
        uploaded.append(key)

        pending["uploads"].remove(key)
        _save_pending(pending_path, pending)

    # Only after every upload succeeds do we process deletions.
    for key in list(pending["deletes"]):
        s3_client.delete_object(Bucket=bucket, Key=key)
        deleted.append(key)

        pending["deletes"].remove(key)
        _save_pending(pending_path, pending)

    return {
        "uploaded": uploaded,
        "deleted": deleted,
        "changed": bool(uploaded or deleted),
        "pending_uploads": list(pending["uploads"]),
        "pending_deletes": list(pending["deletes"]),
    }
