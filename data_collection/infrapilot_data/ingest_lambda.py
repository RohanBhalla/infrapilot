"""Lambda entry points for source-scoped document ingestion.

The source handler intentionally processes one source per invocation.  Its local
filesystem is only a scratch area; durable raw documents and chunk manifests live
in S3 so a retry can safely resume from the last successful source state.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import boto3

from .chunk import chunk_document
from .incremental import build_chunk_manifest, compare_chunk_manifests
from .models import Chunk, utcnow
from .normalize import doc_id_for, normalize, quality_issue, strip_boilerplate
from .pipeline import P, kb_metadata, load_raw, run_fetch
from .registry import load_sources
from .text import slugify

log = logging.getLogger(__name__)
log.setLevel(logging.INFO)


def _bucket(event: dict) -> str:
    return event.get("bucket") or os.environ["INFRAPILOT_KB_S3_BUCKET"]


def _s3():
    return boto3.client("s3", region_name=os.environ.get("AWS_REGION"))


def _manifest_key(source_id: str) -> str:
    return f"manifests/sources/{source_id}.json"


def _read_json(s3, bucket: str, key: str, default):
    try:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except s3.exceptions.NoSuchKey:
        return default
    except Exception as exc:
        if getattr(exc, "response", {}).get("Error", {}).get("Code") in {"404", "NoSuchKey"}:
            return default
        raise
    return json.loads(body)


def _write_json_s3(s3, bucket: str, key: str, value) -> None:
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=json.dumps(value, indent=2, ensure_ascii=False).encode("utf-8"),
        ContentType="application/json",
    )


def _download_previous_raw(s3, bucket: str, source_id: str) -> None:
    """Restore the source snapshot into the scratch directory for run_fetch."""
    prefix = f"raw/{source_id}/"
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item["Key"]
            relative = key.removeprefix(prefix)
            if not relative or relative.endswith("/"):
                continue
            destination = P.raw / source_id / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            s3.download_file(bucket, key, str(destination))


def _sync_raw_snapshot(s3, bucket: str, source_id: str, complete: bool) -> None:
    """Upload the local snapshot and remove stale raw objects only when complete."""
    root = P.raw / source_id
    prefix = f"raw/{source_id}/"
    current_keys = set()
    for path in (root.rglob("*") if root.exists() else []):
        if path.is_file():
            key = f"{prefix}{path.relative_to(root).as_posix()}"
            current_keys.add(key)
            s3.upload_file(str(path), bucket, key)

    if not complete:
        return

    previous_keys = set()
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        previous_keys.update(item["Key"] for item in page.get("Contents", []))
    _delete_keys(s3, bucket, sorted(previous_keys - current_keys))


def _delete_keys(s3, bucket: str, keys: list[str]) -> None:
    for key in keys:
        s3.delete_object(Bucket=bucket, Key=key)


def _record_state(source_id: str, run_id: str, status: str, **fields) -> None:
    table_name = os.environ.get("INFRAPILOT_PIPELINE_STATE_TABLE")
    if not table_name:
        return
    item = {
        "run_id": run_id,
        "source_id": source_id,
        "status": status,
        "updated_at": utcnow().isoformat(),
        **fields,
    }
    boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION")).Table(
        table_name
    ).put_item(Item=item)


def _obsolete_chunk_ids(
    removed: list[str],
    previous: dict,
    current: dict,
    snapshot_doc_ids: set[str],
    complete: bool,
) -> list[str]:
    """Return the removed chunks that are safe to delete.

    - The page still produces chunks: its missing chunks were superseded, so delete them.
      This holds even for a capped source, whose fetch is never complete.
    - The page is in the snapshot but produced nothing usable (near-empty or failed to
      normalize): keep the last good chunks.
    - The page is gone: delete only when the fetch covered the whole source.
    """
    live_doc_ids = {entry["doc_id"] for entry in current.values()}
    obsolete = []
    for chunk_id in removed:
        doc_id = previous[chunk_id]["doc_id"]
        if doc_id in live_doc_ids:
            obsolete.append(chunk_id)
        elif doc_id not in snapshot_doc_ids and complete:
            obsolete.append(chunk_id)
    return obsolete


def _source_chunks(source_id: str, specs) -> tuple[list[Chunk], dict, set[str]]:
    spec = next(s for s in specs if s.id == source_id)
    raws = load_raw(source_id)
    docs = []
    processing_errors = []
    for raw in raws:
        try:
            docs.append(normalize(raw, spec))
        except Exception as exc:
            processing_errors.append(f"{raw.url}: {exc}")

    docs, boilerplate = strip_boilerplate(docs)
    kept = []
    drops = {}
    for doc in docs:
        reason = quality_issue(doc)
        if reason:
            drops[f"drop_{reason}"] = drops.get(f"drop_{reason}", 0) + 1
        else:
            kept.append(doc)

    chunks = []
    for doc in kept:
        chunks.extend(chunk_document(doc, source_name=spec.name))

    return chunks, {
        "source_id": source_id,
        "raw": len(raws),
        "docs": len(kept),
        "chunks": len(chunks),
        "processing_errors": processing_errors,
        "boilerplate_lines": boilerplate,
        **drops,
    }, {doc_id_for(source_id, raw.url) for raw in raws}


def _export_chunk(s3, bucket: str, chunk: Chunk) -> list[str]:
    category = slugify(chunk.category, 40)
    markdown_key = f"kb_export/{category}/{chunk.chunk_id}.md"
    metadata_key = f"{markdown_key}.metadata.json"
    local = P.kb_export / category
    local.mkdir(parents=True, exist_ok=True)
    markdown = local / f"{chunk.chunk_id}.md"
    metadata = local / f"{chunk.chunk_id}.md.metadata.json"
    markdown.write_text(chunk.text)
    metadata.write_text(json.dumps(kb_metadata(chunk), ensure_ascii=False))
    s3.upload_file(str(markdown), bucket, markdown_key)
    s3.upload_file(str(metadata), bucket, metadata_key)
    return [markdown_key, metadata_key]


def source_handler(event, context):
    """Fetch, clean, chunk, and publish one source."""
    source_id = str(event["source_id"])
    run_id = str(event.get("run_id") or getattr(context, "aws_request_id", "manual"))
    _record_state(source_id, run_id, "RUNNING")
    bucket = _bucket(event)
    s3 = _s3()
    specs = [s for s in load_sources() if s.id == source_id]
    if not specs:
        raise ValueError(f"Unknown source_id: {source_id}")
    if not specs[0].enabled:
        return {"source_id": source_id, "status": "skipped"}

    _download_previous_raw(s3, bucket, source_id)
    results = run_fetch(
        specs,
        max_pages=event.get("max_pages"),
        workers=1,
        use_cache=True,
    )
    fetch_result = results[source_id]
    if fetch_result.errors:
        raise RuntimeError({"source_id": source_id, "errors": fetch_result.errors[:20]})

    # Fetch errors raised above, so only skipped URLs can make the fetch partial here.
    complete = not fetch_result.skipped_urls
    _sync_raw_snapshot(s3, bucket, source_id, complete=complete)
    chunks, stats, snapshot_doc_ids = _source_chunks(source_id, specs)
    current = build_chunk_manifest(chunks)
    previous = _read_json(s3, bucket, _manifest_key(source_id), {})
    changes = compare_chunk_manifests(current, previous)

    chunks_by_id = {chunk.chunk_id: chunk for chunk in chunks}
    uploaded = []
    for chunk_id in changes["new"] + changes["content_changed"]:
        uploaded.extend(_export_chunk(s3, bucket, chunks_by_id[chunk_id]))
    for chunk_id in changes["metadata_changed"]:
        chunk = chunks_by_id[chunk_id]
        category = slugify(chunk.category, 40)
        path = P.kb_export / category / f"{chunk_id}.md.metadata.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(kb_metadata(chunk), ensure_ascii=False))
        key = f"kb_export/{category}/{chunk_id}.md.metadata.json"
        s3.upload_file(str(path), bucket, key)
        uploaded.append(key)

    deleted = []
    obsolete = _obsolete_chunk_ids(
        changes["removed"], previous, current, snapshot_doc_ids, complete
    )
    # A relocated chunk was just uploaded under its new key, so its old key is always obsolete.
    old_keys = [previous[chunk_id]["s3_key"] for chunk_id in obsolete]
    old_keys += [relocation["old_s3_key"] for relocation in changes["relocated"]]
    for old_key in old_keys:
        keys = [old_key, f"{old_key}.metadata.json"]
        _delete_keys(s3, bucket, keys)
        deleted.extend(keys)

    # Chunks kept in the bucket must stay in the manifest, or no later run could remove them.
    retained = {
        chunk_id: previous[chunk_id]
        for chunk_id in changes["removed"]
        if chunk_id not in set(obsolete)
    }

    change_counts = {
        key: len(value) if isinstance(value, list) else value
        for key, value in changes.items()
    }
    compact_stats = {
        key: value
        for key, value in stats.items()
        if key not in {"processing_errors", "boilerplate_lines"}
    }
    log.info(
        "[%s] incremental changes: %s; uploaded=%d deleted=%d retained=%d",
        source_id,
        change_counts,
        len(uploaded),
        len(deleted),
        len(retained),
    )
    result = {
        "source_id": source_id,
        "status": "succeeded",
        "stats": compact_stats,
        "changes": change_counts,
        "uploaded_count": len(uploaded),
        "deleted_count": len(deleted),
        "retained_count": len(retained),
    }
    _write_json_s3(s3, bucket, _manifest_key(source_id), {**retained, **current})
    _record_state(
        source_id,
        run_id,
        "SUCCEEDED",
        docs=stats["docs"],
        chunks=stats["chunks"],
        uploaded=len(uploaded),
        deleted=len(deleted),
    )
    return result


def finalize_handler(event, context):
    """Start Bedrock ingestion after all source Map items complete."""
    bucket = _bucket(event)
    kb_id = event.get("knowledge_base_id") or os.environ["INFRAPILOT_KB_ID"]
    data_source_id = event.get("data_source_id") or os.environ["INFRAPILOT_DATA_SOURCE_ID"]
    job = boto3.client("bedrock-agent", region_name=os.environ.get("AWS_REGION")).start_ingestion_job(
        knowledgeBaseId=kb_id,
        dataSourceId=data_source_id,
        description=f"InfraPilot source ingestion for {event.get('run_id', 'manual-run')}",
    )
    return {"bucket": bucket, "ingestion_job_id": job["ingestionJob"]["ingestionJobId"]}


def handler(event, context):
    """Dispatch source and finalizer operations for Lambda."""
    if event.get("operation") == "finalize":
        return finalize_handler(event, context)
    try:
        return source_handler(event, context)
    except Exception as exc:
        source_id = str(event.get("source_id", "unknown"))
        run_id = str(event.get("run_id") or getattr(context, "aws_request_id", "manual")) #from step fn
        _record_state(source_id, run_id, "FAILED", error=str(exc)[:1000]) #to dynamo
        raise
