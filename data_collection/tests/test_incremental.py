
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from infrapilot_data.models import Chunk
from infrapilot_data.incremental import (
    build_chunk_manifest,
    compare_chunk_manifests,
)
from infrapilot_data.models import NormalizedDoc, RawDoc, SourceSpec
from infrapilot_data.text import sha256, count_tokens

def make_chunk(
    chunk_id="chunk-1",
    content_hash="abc",
    title="AWS Documentation",
    fetched_at=None,
    text="Example chunk content",
):
    return Chunk(
        chunk_id=chunk_id,
        doc_id="doc-1",
        source_id="15",
        category="AWS",
        doc_type="reference",
        title=title,
        url="https://example.com/aws",
        heading_path=["Getting Started"],
        chunk_index=0,
        token_count=10,
        content_hash=content_hash,
        fetched_at=fetched_at or datetime(
            2026, 11, 16, tzinfo=timezone.utc
        ),
        text=text,
    )


def test_new_chunk_is_detected():
    current = build_chunk_manifest([make_chunk()])

    result = compare_chunk_manifests(current, {})

    assert result["new"] == ["chunk-1"]


def test_unchanged_chunk_is_detected():
    chunk = make_chunk()

    previous = build_chunk_manifest([chunk])
    current = build_chunk_manifest([chunk])

    result = compare_chunk_manifests(current, previous)

    assert result["unchanged"] == ["chunk-1"]


def test_changed_content_is_detected():
    previous = build_chunk_manifest([
        make_chunk(content_hash="abc")
    ])
    current = build_chunk_manifest([
        make_chunk(content_hash="xyz")
    ])

    result = compare_chunk_manifests(current, previous)

    assert result["content_changed"] == ["chunk-1"]


def test_metadata_only_change_is_detected():
    previous = build_chunk_manifest([
        make_chunk(title="AWS Documentation")
    ])
    current = build_chunk_manifest([
        make_chunk(title="AWS Developer Documentation")
    ])

    result = compare_chunk_manifests(current, previous)

    assert result["metadata_changed"] == ["chunk-1"]
    assert result["content_changed"] == []


def test_fetch_timestamp_does_not_trigger_change():
    previous = build_chunk_manifest([
        make_chunk(
            fetched_at=datetime(2026, 11, 15, tzinfo=timezone.utc)
        )
    ])
    current = build_chunk_manifest([
        make_chunk(
            fetched_at=datetime(2026, 11, 16, tzinfo=timezone.utc)
        )
    ])

    result = compare_chunk_manifests(current, previous)

    assert result["unchanged"] == ["chunk-1"]


def test_duplicate_chunk_ids_raise_error():
    with pytest.raises(ValueError, match="Duplicate chunk ID"):
        build_chunk_manifest([
            make_chunk(),
            make_chunk(),
        ])


def test_removed_chunk_is_detected():
    previous = build_chunk_manifest([make_chunk()])

    result = compare_chunk_manifests({}, previous)

    assert result["removed"] == ["chunk-1"]


def test_removed_chunk_file_is_preserved(tmp_path, monkeypatch):
    from infrapilot_data import pipeline

    kb_export = tmp_path / "kb_export"
    reports = tmp_path / "reports"
    chunks_dir = tmp_path / "chunks"
    normalized = tmp_path / "normalized"

    chunk_folder = kb_export / "aws"
    chunk_folder.mkdir(parents=True)

    markdown_file = chunk_folder / "chunk-1.md"
    metadata_file = chunk_folder / "chunk-1.md.metadata.json"

    markdown_file.write_text("Existing chunk content")
    metadata_file.write_text('{"metadataAttributes": {}}')

    previous = build_chunk_manifest([make_chunk()])

    reports.mkdir()
    (reports / "chunk_manifest.json").write_text(
        __import__("json").dumps(previous)
    )

    monkeypatch.setattr(
        pipeline,
        "P",
        SimpleNamespace(
            normalized=normalized,
            chunks=chunks_dir,
            kb_export=kb_export,
            reports=reports,
        ),
    )

    result = pipeline.run_process_incremental([])

    assert result["_incremental"]["removed"] == ["chunk-1"]
    assert markdown_file.exists()
    assert metadata_file.exists()

    assert markdown_file.read_text() == "Existing chunk content"


def test_unchanged_chunk_file_is_not_rewritten(tmp_path, monkeypatch):
    import os
    from types import SimpleNamespace

    from infrapilot_data import pipeline

    normalized_dir = tmp_path / "normalized"
    chunks_dir = tmp_path / "chunks"
    kb_export = tmp_path / "kb_export"
    reports = tmp_path / "reports"

    monkeypatch.setattr(
        pipeline,
        "P",
        SimpleNamespace(
            normalized=normalized_dir,
            chunks=chunks_dir,
            kb_export=kb_export,
            reports=reports,
        ),
    )

    spec = SourceSpec(
        id="15",
        category="AWS",
        name="AWS Documentation",
        url="https://example.com",
        sheet_type="documentation",
        strategy="page",
    )

    raw = RawDoc(
        source_id="15",
        url="https://example.com/aws",
        format="markdown",
        body="# AWS Documentation\n\nExample content.",
    )

    doc = NormalizedDoc(
        doc_id="doc-1",
        source_id="15",
        category="AWS",
        doc_type="reference",
        title="AWS Documentation",
        url="https://example.com/aws",
        fetched_at=datetime(2026, 11, 16, tzinfo=timezone.utc),
        content_hash=sha256("Example content."),
        token_count=count_tokens("Example content."),
        body_markdown="# AWS Documentation\n\nExample content.",
    )

    chunk = make_chunk()

    monkeypatch.setattr(pipeline, "load_raw", lambda source_id: [raw])
    monkeypatch.setattr(pipeline, "normalize", lambda raw, spec: doc)
    monkeypatch.setattr(
        pipeline, "strip_boilerplate", lambda docs: (docs, [])
    )
    monkeypatch.setattr(pipeline, "quality_issue", lambda doc: None)
    monkeypatch.setattr(
        pipeline, "dedupe", lambda candidates, order: (candidates, [])
    )
    monkeypatch.setattr(
        pipeline, "chunk_document",
        lambda doc, source_name=None: [chunk],
    )

    # First run creates the export.
    pipeline.run_process_incremental([spec])

    markdown_file = kb_export / "aws" / "chunk-1.md"
    assert markdown_file.exists()

    # Set a known timestamp so we can detect an accidental rewrite.
    old_timestamp = 1_600_000_000_000_000_000
    os.utime(markdown_file, ns=(old_timestamp, old_timestamp))

    # Second run has exactly the same chunk.
    result = pipeline.run_process_incremental([spec])

    assert result["_incremental"]["unchanged"] == ["chunk-1"]
    assert markdown_file.stat().st_mtime_ns == old_timestamp


def test_changed_chunk_updates_only_affected_files(tmp_path, monkeypatch):
    import os
    from types import SimpleNamespace

    from infrapilot_data import pipeline
    from infrapilot_data.models import NormalizedDoc, RawDoc, SourceSpec
    from infrapilot_data.text import sha256, count_tokens

    normalized_dir = tmp_path / "normalized"
    chunks_dir = tmp_path / "chunks"
    kb_export = tmp_path / "kb_export"
    reports = tmp_path / "reports"

    monkeypatch.setattr(
        pipeline,
        "P",
        SimpleNamespace(
            normalized=normalized_dir,
            chunks=chunks_dir,
            kb_export=kb_export,
            reports=reports,
        ),
    )

    spec = SourceSpec(
        id="15",
        category="AWS",
        name="AWS Documentation",
        url="https://example.com",
        sheet_type="documentation",
        strategy="page",
    )

    raw = RawDoc(
        source_id="15",
        url="https://example.com/aws",
        format="markdown",
        body="# AWS Documentation\n\nExample content.",
    )

    doc = NormalizedDoc(
        doc_id="doc-1",
        source_id="15",
        category="AWS",
        doc_type="reference",
        title="AWS Documentation",
        url="https://example.com/aws",
        fetched_at=datetime(2026, 11, 16, tzinfo=timezone.utc),
        content_hash=sha256("Example content."),
        token_count=count_tokens("Example content."),
        body_markdown="# AWS Documentation\n\nExample content.",
    )

    chunk1 = make_chunk(chunk_id="chunk-1")
    chunk2 = make_chunk(chunk_id="chunk-2")

    current_chunks = [chunk1, chunk2]

    monkeypatch.setattr(pipeline, "load_raw", lambda source_id: [raw])
    monkeypatch.setattr(pipeline, "normalize", lambda raw, spec: doc)
    monkeypatch.setattr(
        pipeline, "strip_boilerplate", lambda docs: (docs, [])
    )
    monkeypatch.setattr(pipeline, "quality_issue", lambda doc: None)
    monkeypatch.setattr(
        pipeline, "dedupe", lambda candidates, order: (candidates, [])
    )
    monkeypatch.setattr(
        pipeline,
        "chunk_document",
        lambda doc, source_name=None: current_chunks,
    )

    # First run creates both chunks.
    pipeline.run_process_incremental([spec])

    folder = kb_export / "aws"

    changed_md = folder / "chunk-1.md"
    unchanged_md = folder / "chunk-2.md"
    unchanged_metadata = folder / "chunk-2.md.metadata.json"

    assert changed_md.exists()
    assert unchanged_md.exists()

    # Assign known timestamps to detect unnecessary rewrites.
    old_timestamp = 1_600_000_000_000_000_000

    for path in (changed_md, unchanged_md, unchanged_metadata):
        os.utime(path, ns=(old_timestamp, old_timestamp))

    # Simulate a content change in only the first chunk.
    current_chunks[:] = [
        make_chunk(
            chunk_id="chunk-1",
            content_hash="xyz",
            text="Updated chunk content",
        ),
        chunk2,
    ]

    result = pipeline.run_process_incremental([spec])

    assert result["_incremental"]["content_changed"] == ["chunk-1"]
    assert result["_incremental"]["unchanged"] == ["chunk-2"]

    # Changed Markdown must be updated.
    assert changed_md.read_text() == "Updated chunk content"

    # Unchanged Markdown and metadata must not be rewritten.
    assert unchanged_md.stat().st_mtime_ns == old_timestamp
    assert unchanged_metadata.stat().st_mtime_ns == old_timestamp


def make_source_spec():
    from infrapilot_data.models import SourceSpec

    return SourceSpec(
        id="15",
        category="AWS",
        name="AWS Documentation",
        url="https://example.com",
        sheet_type="documentation",
        strategy="page",
    )


def make_raw_doc(url, body):
    from infrapilot_data.models import RawDoc

    return RawDoc(
        source_id="15",
        url=url,
        format="markdown",
        body=body,
    )


def setup_fetch_paths(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from infrapilot_data import pipeline

    raw = tmp_path / "raw"
    versions = tmp_path / "versions"
    reports = tmp_path / "reports"

    monkeypatch.setattr(
        pipeline,
        "P",
        SimpleNamespace(
            raw=raw,
            versions=versions,
            reports=reports,
        ),
    )

    return raw, versions, reports


def test_partial_fetch_preserves_old_pages(tmp_path, monkeypatch):
    from infrapilot_data import pipeline
    from infrapilot_data.models import FetchResult

    raw, _, _ = setup_fetch_paths(tmp_path, monkeypatch)

    source_dir = raw / "15"
    source_dir.mkdir(parents=True)

    old_doc = make_raw_doc(
        "https://example.com/old",
        "Old page content",
    )
    updated_doc = make_raw_doc(
        "https://example.com/updated",
        "Updated page content",
    )

    (source_dir / "old.json").write_text(old_doc.model_dump_json())
    (source_dir / "updated.json").write_text(
        make_raw_doc(
            "https://example.com/updated",
            "Previous version",
        ).model_dump_json()
    )

    result = FetchResult(
        source_id="15",
        docs=[updated_doc],
        skipped_urls=["https://example.com/unavailable"],
    )

    pipeline.save_fetch(make_source_spec(), result)

    saved_docs = {
        doc.url: doc
        for path in source_dir.glob("*.json")
        for doc in [
            __import__(
                "infrapilot_data.models",
                fromlist=["RawDoc"],
            ).RawDoc.model_validate_json(path.read_text())
        ]
    }

    assert "https://example.com/old" in saved_docs
    assert saved_docs["https://example.com/updated"].body == "Updated page content"


def test_complete_fetch_replaces_old_snapshot(tmp_path, monkeypatch):
    from infrapilot_data import pipeline
    from infrapilot_data.models import FetchResult

    raw, _, _ = setup_fetch_paths(tmp_path, monkeypatch)

    source_dir = raw / "15"
    source_dir.mkdir(parents=True)

    old_doc = make_raw_doc(
        "https://example.com/old",
        "Old page content",
    )
    (source_dir / "old.json").write_text(old_doc.model_dump_json())

    new_doc = make_raw_doc(
        "https://example.com/new",
        "New page content",
    )

    result = FetchResult(
        source_id="15",
        docs=[new_doc],
    )

    pipeline.save_fetch(make_source_spec(), result)

    saved_docs = [
        __import__(
            "infrapilot_data.models",
            fromlist=["RawDoc"],
        ).RawDoc.model_validate_json(path.read_text())
        for path in source_dir.glob("*.json")
    ]

    assert len(saved_docs) == 1
    assert saved_docs[0].url == "https://example.com/new"


def test_empty_fetch_preserves_existing_snapshot(tmp_path, monkeypatch):
    from infrapilot_data import pipeline
    from infrapilot_data.models import FetchResult

    raw, _, _ = setup_fetch_paths(tmp_path, monkeypatch)

    source_dir = raw / "15"
    source_dir.mkdir(parents=True)

    old_doc = make_raw_doc(
        "https://example.com/old",
        "Old page content",
    )
    (source_dir / "old.json").write_text(old_doc.model_dump_json())

    result = FetchResult(source_id="15", docs=[])

    pipeline.save_fetch(make_source_spec(), result)

    assert (source_dir / "old.json").exists()


def test_persist_document_hashes_replaces_old_url_set(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from infrapilot_data import pipeline

    reports = tmp_path / "reports"
    reports.mkdir()

    manifest_path = reports / "content_hashes.json"
    manifest_path.write_text(json.dumps({
        "15": {
            "https://example.com/old": "old-hash",
            "https://example.com/current": "previous-hash",
        },
        "37": {
            "https://example.com/node": "node-hash",
        },
    }))

    monkeypatch.setattr(
        pipeline,
        "P",
        SimpleNamespace(reports=reports),
    )

    pipeline.persist_document_hashes(
        "15",
        {
            "https://example.com/current": "new-hash",
            "https://example.com/new": "new-page-hash",
        },
    )

    saved = json.loads(manifest_path.read_text())

    assert saved["15"] == {
        "https://example.com/current": "new-hash",
        "https://example.com/new": "new-page-hash",
    }

    # Updating source 15 must not affect another source.
    assert saved["37"]["https://example.com/node"] == "node-hash"

def test_chunk_manifest_records_source_and_document_ids():
    chunk = make_chunk(
        chunk_id="chunk-1",
    )

    manifest = build_chunk_manifest([chunk])

    assert manifest["chunk-1"]["source_id"] == "15"
    assert manifest["chunk-1"]["doc_id"] == "doc-1"


def setup_incremental_deletion_case(
    tmp_path,
    monkeypatch,
    normalize_fails=False,
):
    import json
    from types import SimpleNamespace

    from infrapilot_data import pipeline
    from infrapilot_data.models import FetchResult

    normalized_dir = tmp_path / "normalized"
    chunks_dir = tmp_path / "chunks"
    kb_export = tmp_path / "kb_export"
    reports = tmp_path / "reports"
    reports.mkdir()

    spec = make_source_spec()

    raw = make_raw_doc(
        "https://example.com/aws",
        "# AWS Documentation\n\nExample content.",
    )

    doc = NormalizedDoc(
        doc_id="doc-1",
        source_id="15",
        category="AWS",
        doc_type="reference",
        title="AWS Documentation",
        url=raw.url,
        fetched_at=datetime(2026, 11, 16, tzinfo=timezone.utc),
        content_hash=sha256("Example content."),
        token_count=count_tokens("Example content."),
        body_markdown="# AWS Documentation\n\nExample content.",
    )

    old_chunk = make_chunk(chunk_id="chunk-1")
    current_chunk = make_chunk(
        chunk_id="chunk-2",
        content_hash="new-hash",
    )

    previous = build_chunk_manifest([old_chunk])

    (reports / "chunk_manifest.json").write_text(
        json.dumps(previous)
    )

    (reports / "fetch_log.json").write_text(
        json.dumps({
            "15": {
                "snapshot_complete": True,
                "error_count": 0,
                "skipped_count": 0,
            }
        })
    )

    old_folder = kb_export / "aws"
    old_folder.mkdir(parents=True)

    markdown_file = old_folder / "chunk-1.md"
    metadata_file = old_folder / "chunk-1.md.metadata.json"

    markdown_file.write_text("Old chunk content")
    metadata_file.write_text('{"metadataAttributes": {}}')

    monkeypatch.setattr(
        pipeline,
        "P",
        SimpleNamespace(
            normalized=normalized_dir,
            chunks=chunks_dir,
            kb_export=kb_export,
            reports=reports,
        ),
    )

    monkeypatch.setattr(
        pipeline,
        "load_raw",
        lambda source_id: [raw],
    )

    if normalize_fails:
        def failing_normalize(raw, spec):
            raise ValueError("Simulated normalization failure")

        monkeypatch.setattr(
            pipeline,
            "normalize",
            failing_normalize,
        )
    else:
        monkeypatch.setattr(
            pipeline,
            "normalize",
            lambda raw, spec: doc,
        )

    monkeypatch.setattr(
        pipeline,
        "strip_boilerplate",
        lambda docs: (docs, []),
    )

    monkeypatch.setattr(
        pipeline,
        "quality_issue",
        lambda doc: None,
    )

    monkeypatch.setattr(
        pipeline,
        "dedupe",
        lambda candidates, order: (candidates, []),
    )

    monkeypatch.setattr(
        pipeline,
        "chunk_document",
        lambda doc, source_name=None: [current_chunk],
    )

    fetch_result = FetchResult(
        source_id="15",
        docs=[raw],
    )

    return (
        pipeline,
        spec,
        fetch_result,
        markdown_file,
        metadata_file,
        reports,
    )


def test_eligible_source_deletes_removed_chunk_files(
    tmp_path,
    monkeypatch,
):
    import json

    (
        pipeline,
        spec,
        fetch_result,
        markdown_file,
        metadata_file,
        reports,
    ) = setup_incremental_deletion_case(tmp_path, monkeypatch)

    result = pipeline.run_process_incremental(
        [spec],
        fetch_results={"15": fetch_result},
        allow_deletions=True,
    )

    assert result["_incremental"]["removed"] == ["chunk-1"]

    assert not markdown_file.exists()
    assert not metadata_file.exists()

    manifest = json.loads(
        (reports / "chunk_manifest.json").read_text()
    )

    assert "chunk-1" not in manifest
    assert "chunk-2" in manifest


def test_deletion_disabled_preserves_removed_chunk_files(
    tmp_path,
    monkeypatch,
):
    (
        pipeline,
        spec,
        fetch_result,
        markdown_file,
        metadata_file,
        reports,
    ) = setup_incremental_deletion_case(tmp_path, monkeypatch)

    pipeline.run_process_incremental(
        [spec],
        fetch_results={"15": fetch_result},
        allow_deletions=False,
    )

    assert markdown_file.exists()
    assert metadata_file.exists()


def test_normalization_failure_preserves_removed_chunk_files(
    tmp_path,
    monkeypatch,
):
    (
        pipeline,
        spec,
        fetch_result,
        markdown_file,
        metadata_file,
        reports,
    ) = setup_incremental_deletion_case(
        tmp_path,
        monkeypatch,
        normalize_fails=True,
    )

    pipeline.run_process_incremental(
        [spec],
        fetch_results={"15": fetch_result},
        allow_deletions=True,
    )

    assert markdown_file.exists()
    assert metadata_file.exists()


def test_failed_file_deletion_preserves_manifest_entry(
    tmp_path,
    monkeypatch,
):
    import json
    from pathlib import Path

    (
        pipeline,
        spec,
        fetch_result,
        markdown_file,
        metadata_file,
        reports,
    ) = setup_incremental_deletion_case(tmp_path, monkeypatch)

    original_unlink = Path.unlink

    def failing_unlink(path, *args, **kwargs):
        if path == markdown_file:
            raise PermissionError("Simulated deletion failure")

        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)

    pipeline.run_process_incremental(
        [spec],
        fetch_results={"15": fetch_result},
        allow_deletions=True,
    )

    assert markdown_file.exists()
    assert metadata_file.exists()

    manifest = json.loads(
        (reports / "chunk_manifest.json").read_text()
    )

    assert "chunk-1" in manifest


def test_two_run_incremental_deletion_workflow(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from infrapilot_data import pipeline
    from infrapilot_data.models import FetchResult

    normalized = tmp_path / "normalized"
    chunks_dir = tmp_path / "chunks"
    kb_export = tmp_path / "kb_export"
    reports = tmp_path / "reports"
    reports.mkdir()

    monkeypatch.setattr(
        pipeline,
        "P",
        SimpleNamespace(
            normalized=normalized,
            chunks=chunks_dir,
            kb_export=kb_export,
            reports=reports,
        ),
    )

    spec = make_source_spec()
    raw = make_raw_doc(
        "https://example.com/aws",
        "# AWS Documentation\n\nExample content.",
    )

    doc = NormalizedDoc(
        doc_id="doc-1",
        source_id="15",
        category="AWS",
        doc_type="reference",
        title="AWS Documentation",
        url=raw.url,
        fetched_at=datetime(2026, 11, 16, tzinfo=timezone.utc),
        content_hash=sha256("Example content."),
        token_count=count_tokens("Example content."),
        body_markdown="# AWS Documentation\n\nExample content.",
    )

    chunk1 = make_chunk(chunk_id="chunk-1")
    chunk2 = make_chunk(
        chunk_id="chunk-2",
        content_hash="second-hash",
        text="Second chunk content",
    )

    current_chunks = [chunk1, chunk2]

    monkeypatch.setattr(
        pipeline, "load_raw", lambda source_id: [raw]
    )
    monkeypatch.setattr(
        pipeline, "normalize", lambda raw, spec: doc
    )
    monkeypatch.setattr(
        pipeline, "strip_boilerplate", lambda docs: (docs, [])
    )
    monkeypatch.setattr(
        pipeline, "quality_issue", lambda doc: None
    )
    monkeypatch.setattr(
        pipeline, "dedupe", lambda candidates, order: (candidates, [])
    )
    monkeypatch.setattr(
        pipeline,
        "chunk_document",
        lambda doc, source_name=None: current_chunks,
    )

    # Record a complete fetch for source 15.
    (reports / "fetch_log.json").write_text(
        '{"15": {"snapshot_complete": true, '
        '"error_count": 0, "skipped_count": 0}}'
    )

    # First run: create two chunks.
    pipeline.run_process_incremental([spec])

    folder = kb_export / "aws"

    chunk1_md = folder / "chunk-1.md"
    chunk1_metadata = folder / "chunk-1.md.metadata.json"
    chunk2_md = folder / "chunk-2.md"
    chunk2_metadata = folder / "chunk-2.md.metadata.json"

    assert chunk1_md.exists()
    assert chunk1_metadata.exists()
    assert chunk2_md.exists()
    assert chunk2_metadata.exists()

    # Second run: chunk 1 is no longer returned by the processor.
    current_chunks[:] = [chunk2]

    fetch_result = FetchResult(
        source_id="15",
        docs=[raw],
    )

    result = pipeline.run_process_incremental(
        [spec],
        fetch_results={"15": fetch_result},
        allow_deletions=True,
    )

    assert result["_incremental"]["removed"] == ["chunk-1"]

    # Obsolete chunk files should be deleted.
    assert not chunk1_md.exists()
    assert not chunk1_metadata.exists()

    # Current chunk files should remain.
    assert chunk2_md.exists()
    assert chunk2_metadata.exists()

    # Manifest should contain only the current chunk.
    manifest = __import__("json").loads(
        (reports / "chunk_manifest.json").read_text()
    )

    assert set(manifest) == {"chunk-2"}

def test_category_change_detects_s3_relocation():
    old_chunk = make_chunk()
    new_chunk = make_chunk()

    new_chunk.category = "Kubernetes"

    previous = build_chunk_manifest([old_chunk])
    current = build_chunk_manifest([new_chunk])

    result = compare_chunk_manifests(current, previous)

    assert result["content_changed"] == ["chunk-1"]

    assert result["relocated"] == [
        {
            "chunk_id": "chunk-1",
            "old_s3_key": "kb_export/aws/chunk-1.md",
            "new_s3_key": "kb_export/kubernetes/chunk-1.md",
        }
    ]