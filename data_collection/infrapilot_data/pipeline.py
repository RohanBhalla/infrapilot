"""Pipeline stages: fetch -> process (normalize, filter, dedupe, chunk) -> export -> report.

Each stage reads the previous stage's files under data/, so stages can be re-run
independently and every output can be traced back to its raw source.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .chunk import chunk_document
from .config import SETTINGS
from .dedup import dedupe
from .fetchers import STRATEGIES, FetchContext
from .http import PoliteClient
from .models import Chunk, FetchResult, NormalizedDoc, RawDoc, SourceSpec, VersionFact, utcnow
from .normalize import normalize, quality_issue, strip_boilerplate
from .text import slugify
from .storage import AwsPageCache
from .incremental import build_chunk_manifest, compare_chunk_manifests
from .s3_sync import enqueue_incremental_changes
from uuid import uuid4

log = logging.getLogger(__name__)
P = SETTINGS.paths


def _read_json(path: Path, default):
    return json.loads(path.read_text()) if path.exists() else default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, default=str, ensure_ascii=False))


def document_content_hash(doc: RawDoc) -> str:
    """Calculate a stable hash of a document's content."""
    return hashlib.sha256(doc.body.encode("utf-8")).hexdigest()


def compare_document_hashes(
    source_id: str,
    docs: list[RawDoc],
) -> dict:
    """Compare fetched document hashes with the previous manifest."""

    manifest_path = P.reports / "content_hashes.json"
    manifest = _read_json(manifest_path, {})

    previous = manifest.get(source_id, {})
    current = {}

    unchanged = []
    changed = []
    new = []

    for doc in docs:
        doc_hash = document_content_hash(doc)
        current[doc.url] = doc_hash

        if doc.url not in previous:
            new.append(doc.url)
        elif previous[doc.url] == doc_hash:
            unchanged.append(doc.url)
        else:
            changed.append(doc.url)

    removed = [
        url for url in previous
        if url not in current
    ]

    return {
        "new": new,
        "changed": changed,
        "unchanged": unchanged,
        "removed": removed,
        "current_hashes": current,
    }

def persist_document_hashes(
    source_id: str,
    current_hashes: dict[str, str],
) -> None:
    """Persist the complete set of observed URLs for a successfully fetched source."""

    manifest_path = P.reports / "content_hashes.json"
    manifest = _read_json(manifest_path, {})

    # This replaces the previous URL set.
    # Only call this after a complete, successful fetch.
    manifest[source_id] = dict(sorted(current_hashes.items()))

    _write_json(manifest_path, manifest)
# ---- fetch ---------------------------------------------------------------------

def fetch_source(spec: SourceSpec, ctx: FetchContext) -> FetchResult:
    fn = STRATEGIES[spec.strategy]
    try:
        return fn(spec, ctx)
    except Exception as exc:
        log.exception("[%s] fetch failed", spec.id)
        return FetchResult(source_id=spec.id, errors=[f"fatal: {exc}"])

def save_fetch(spec: SourceSpec, result: FetchResult) -> None:
    src_dir = P.raw / spec.id

    # Load the previous snapshot so incomplete fetches cannot lose pages.
    existing_docs = {}

    if src_dir.exists():
        for path in src_dir.glob("*.json"):
            try:
                doc = RawDoc.model_validate_json(path.read_text())
                existing_docs[doc.url] = doc
            except Exception as exc:
                log.warning(
                    "[%s] Could not read previous raw document %s: %s",
                    spec.id, path, exc
                )

    incoming_docs = {doc.url: doc for doc in result.docs}

    complete = not result.errors and not result.skipped_urls

    if complete and incoming_docs:
        # A complete fetch can replace the previous snapshot.
        docs_to_write = incoming_docs
        replace_snapshot = True

    elif complete and not incoming_docs and not existing_docs:
        # No previous snapshot exists and this fetch returned no documents.
        docs_to_write = {}
        replace_snapshot = True

    elif complete and not incoming_docs and existing_docs:
        # Conservative protection against accidental empty crawls.
        docs_to_write = {}
        replace_snapshot = False
        log.warning(
            "[%s] Empty successful fetch; preserving previous raw snapshot",
            spec.id,
        )

    else:
        # Partial or failed fetch: retain old pages and update successful ones.
        docs_to_write = incoming_docs
        replace_snapshot = False

        merged_count = len(set(existing_docs) | set(incoming_docs))

        log.warning(
            "[%s] Incomplete fetch (errors=%d, skipped=%d); "
            "preserving previous pages. Expected merged document count: %d",
            spec.id,
            len(result.errors),
            len(result.skipped_urls),
            merged_count,
        )

    if replace_snapshot:
        # Stage the replacement before touching the previous snapshot.
        P.raw.mkdir(parents=True, exist_ok=True)

        staging_dir = P.raw / f".{spec.id}.staging-{uuid4().hex}"
        backup_dir = P.raw / f".{spec.id}.backup-{uuid4().hex}"

        staging_dir.mkdir(parents=True)

        try:
            for doc in docs_to_write.values():
                name = hashlib.sha1(doc.url.encode()).hexdigest()[:16]
                (staging_dir / f"{name}.json").write_text(
                    doc.model_dump_json()
                )

            if src_dir.exists():
                src_dir.rename(backup_dir)

            try:
                staging_dir.rename(src_dir)
            except Exception:
                if backup_dir.exists():
                    backup_dir.rename(src_dir)
                raise

            if backup_dir.exists():
                shutil.rmtree(backup_dir)

        finally:
            if staging_dir.exists():
                shutil.rmtree(staging_dir)

    elif docs_to_write:
        # Update only successfully fetched pages; leave other old pages intact.
        src_dir.mkdir(parents=True, exist_ok=True)

        for doc in docs_to_write.values():
            name = hashlib.sha1(doc.url.encode()).hexdigest()[:16]
            (src_dir / f"{name}.json").write_text(
                doc.model_dump_json()
            )

    if result.versions:
        version_registry = _read_json(P.versions / "versions.json", {})

        for fact in result.versions:
            version_registry[fact.tool] = fact.model_dump(mode="json")

        _write_json(
            P.versions / "versions.json",
            dict(sorted(version_registry.items())),
        )

    log_path = P.reports / "fetch_log.json"
    fetch_log = _read_json(log_path, {})

    fetch_log[spec.id] = {
        "name": spec.name,
        "strategy": spec.strategy,
        "fetched_at": utcnow().isoformat(),
        "snapshot_complete": replace_snapshot and bool(incoming_docs),
        "docs": len(result.docs),
        "cache_hits": sum(
            1 for doc in result.docs if doc.extra.get("cache_hit")
        ),
        "versions": [fact.tool for fact in result.versions],
        "errors": result.errors[:50],
        "error_count": len(result.errors),
        "skipped_count": len(result.skipped_urls),
        "skipped_sample": result.skipped_urls[:20],
    }

    _write_json(
        log_path,
        dict(sorted(fetch_log.items(), key=lambda kv: int(kv[0]))),
    )

def run_fetch(
    specs: list[SourceSpec],
    max_pages: int | None = None,
    workers: int = 6,
    use_cache: bool = True,
) -> dict[str, FetchResult]:

    # AWS caching is opt-in. Local caching remains the default.
    aws_cache = None

    aws_cache_enabled = (
        os.environ.get("INFRAPILOT_AWS_CACHE", "false").lower() == "true"
    )

    if aws_cache_enabled:
        table_name = os.environ.get("INFRAPILOT_DDB_TABLE")
        bucket_name = os.environ.get("INFRAPILOT_S3_BUCKET")
        region = os.environ.get("AWS_REGION", SETTINGS.embedding.region)

        if not table_name or not bucket_name:
            raise ValueError(
                "AWS caching requires INFRAPILOT_DDB_TABLE "
                "and INFRAPILOT_S3_BUCKET"
            )

        aws_cache = AwsPageCache(
            table_name=table_name,
            bucket_name=bucket_name,
            region=region,
        )

        log.info("Using AWS-backed HTTP cache")

    else:
        log.info("Using local HTTP cache")

    client = PoliteClient(
        use_cache=use_cache,
        aws_cache=aws_cache,
    )

    ctx = FetchContext(
        client=client,
        max_pages_override=max_pages,
    )

    results: dict[str, FetchResult] = {}

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(fetch_source, s, ctx): s
                for s in specs
            }

            
            for fut in as_completed(futures):
                spec = futures[fut]
                result = fut.result()

                comparison = compare_document_hashes(
                    spec.id,
                    result.docs,
                )

                save_fetch(spec, result)

                if result.docs and not result.errors and not result.skipped_urls:
                        persist_document_hashes(
                            spec.id,
                            comparison["current_hashes"],
                        )

                results[spec.id] = result

                log.info(
                    "[%s] content changes: new=%d changed=%d unchanged=%d removed=%d",
                    spec.id,
                    len(comparison["new"]),
                    len(comparison["changed"]),
                    len(comparison["unchanged"]),
                    len(comparison["removed"]),
                )

                log.info(
                    "[%s] %-45s docs=%-4d versions=%-2d errors=%d skipped=%d",
                    spec.id,
                    spec.name[:45],
                    len(result.docs),
                    len(result.versions),
                    len(result.errors),
                    len(result.skipped_urls),
                )


    finally:
        client.close()

    return results



# ---- process -------------------------------------------------------------------

def load_raw(source_id: str) -> list[RawDoc]:
    src_dir = P.raw / source_id
    if not src_dir.exists():
        return []
    return [RawDoc.model_validate_json(p.read_text()) for p in sorted(src_dir.glob("*.json"))]


def run_process(specs: list[SourceSpec]) -> dict:
    # Dedup priority: explicitly listed pages beat crawls (they carry a specific doc_type,
    # e.g. troubleshooting), then sheet order.
    explicit = {"page", "versions", "upload"}
    order = {s.id: (0 if s.strategy in explicit or s.params.get("pages") else 1) * 10_000 + i
             for i, s in enumerate(specs)}
    stats: dict[str, Counter] = defaultdict(Counter)
    boilerplate: dict[str, list[str]] = {}
    candidates: list[NormalizedDoc] = []

    for spec in specs:
        if not spec.enabled:
            continue
        raws = load_raw(spec.id)
        stats[spec.id]["raw"] = len(raws)
        docs = []
        for raw in raws:
            try:
                docs.append(normalize(raw, spec))
            except Exception as exc:
                log.warning("[%s] normalize failed for %s: %s", spec.id, raw.url, exc)
                stats[spec.id]["drop_normalize_error"] += 1
        docs, removed = strip_boilerplate(docs)
        if removed:
            boilerplate[spec.id] = removed
        for d in docs:
            reason = quality_issue(d)
            if reason:
                stats[spec.id][f"drop_{reason}"] += 1
            else:
                candidates.append(d)

    kept, dropped = dedupe(candidates, order)
    by_id = {d.doc_id: d for d in candidates}
    for doc_id, _, reason in dropped:
        stats[by_id[doc_id].source_id][f"drop_dup_{reason}"] += 1

    for path in (P.normalized, P.chunks, P.kb_export):
        if path.exists():
            shutil.rmtree(path)
        path.mkdir(parents=True)

    names = {s.id: s.name for s in specs}
    all_chunks: list[Chunk] = []
    for doc in kept:
        stats[doc.source_id]["docs"] += 1
        stats[doc.source_id]["doc_tokens"] += doc.token_count
        out = P.normalized / doc.source_id
        out.mkdir(exist_ok=True)
        (out / f"{doc.doc_id}.md").write_text(doc.body_markdown)
        _write_json(out / f"{doc.doc_id}.json", doc.model_dump(mode="json", exclude={"body_markdown"}))
        chunks = chunk_document(doc, source_name=names.get(doc.source_id))
        stats[doc.source_id]["chunks"] += len(chunks)
        stats[doc.source_id]["chunk_tokens"] += sum(c.token_count for c in chunks)
        all_chunks.extend(chunks)

    with (P.chunks / "chunks.jsonl").open("w") as f:
        for c in all_chunks:
            f.write(c.model_dump_json() + "\n")
    export_kb(all_chunks)
    _write_json(P.reports / "dedup.json", [
        {"dropped": a, "kept": b, "reason": r} for a, b, r in dropped
    ])
    _write_json(P.reports / "boilerplate.json", boilerplate)
    return {sid: dict(c) for sid, c in stats.items()}


# ---- export --------------------------------------------------------------------

def run_process_incremental(specs: list[SourceSpec], fetch_results: dict[str, FetchResult] | None = None,allow_deletions: bool = False,record_s3_sync: bool = False,) -> dict:
    """Process the corpus and export only new or changed KB chunks.

    Removed chunks are deleted only when their source passes fetch and processing safety checks.
    """
    fetch_results = fetch_results or {}
    fetch_log = _read_json(P.reports / "fetch_log.json", {})
    eligible_sources = set()

    if allow_deletions:
        for source_id, result in fetch_results.items():
            log_entry = fetch_log.get(source_id, {})

            if (
                log_entry.get("snapshot_complete") is True
                and not result.errors
                and not result.skipped_urls
                and result.docs
            ):
                eligible_sources.add(source_id)

    log.info(
        "Sources eligible for deletion reconciliation: %s",
        sorted(eligible_sources),
    )
    explicit = {"page", "versions", "upload"}
    order = {
        s.id: (0 if s.strategy in explicit or s.params.get("pages") else 1)
        * 10_000 + i
        for i, s in enumerate(specs)
    }

    stats: dict[str, Counter] = defaultdict(Counter)
    boilerplate: dict[str, list[str]] = {}
    candidates: list[NormalizedDoc] = []
    processing_unsafe_sources: set[str] = set()
    # Preserve the existing normalization, filtering, and deduplication logic.
    for spec in specs:
        if not spec.enabled:
            continue

        raws = load_raw(spec.id)
        stats[spec.id]["raw"] = len(raws)
        docs = []

        for raw in raws:
            try:
                docs.append(normalize(raw, spec))
            except Exception as exc:
                processing_unsafe_sources.add(spec.id)
                log.warning(
                    "[%s] normalize failed for %s: %s",
                    spec.id, raw.url, exc
                )
                stats[spec.id]["drop_normalize_error"] += 1

        docs, removed = strip_boilerplate(docs)
        if removed:
            boilerplate[spec.id] = removed

        for doc in docs:
            reason = quality_issue(doc)
            if reason:
                stats[spec.id][f"drop_{reason}"] += 1
                processing_unsafe_sources.add(spec.id)
            else:
                candidates.append(doc)

    kept, dropped = dedupe(candidates, order)
    by_id = {doc.doc_id: doc for doc in candidates}

    for doc_id, _, reason in dropped:
        stats[by_id[doc_id].source_id][f"drop_dup_{reason}"] += 1

    names = {s.id: s.name for s in specs}
    all_chunks: list[Chunk] = []

    # Generate the current corpus of chunks.
    for doc in kept:
        stats[doc.source_id]["docs"] += 1
        stats[doc.source_id]["doc_tokens"] += doc.token_count

        out = P.normalized / doc.source_id
        out.mkdir(parents=True, exist_ok=True)

        (out / f"{doc.doc_id}.md").write_text(doc.body_markdown)
        _write_json(
            out / f"{doc.doc_id}.json",
            doc.model_dump(mode="json", exclude={"body_markdown"}),
        )

        chunks = chunk_document(doc, source_name=names.get(doc.source_id))
        stats[doc.source_id]["chunks"] += len(chunks)
        stats[doc.source_id]["chunk_tokens"] += sum(
            chunk.token_count for chunk in chunks
        )
        all_chunks.extend(chunks)

    # Load the previous chunk manifest and compare it with the current corpus.
    manifest_path = P.reports / "chunk_manifest.json"
    previous = _read_json(manifest_path, {})
    current = build_chunk_manifest(all_chunks)
    changes = compare_chunk_manifests(current, previous)

    chunks_by_id = {chunk.chunk_id: chunk for chunk in all_chunks}

    # Write Markdown and metadata for new or content-changed chunks.
    markdown_updates = changes["new"] + changes["content_changed"]

    for chunk_id in markdown_updates:
        chunk = chunks_by_id[chunk_id]
        folder = P.kb_export / slugify(chunk.category, 40)
        folder.mkdir(parents=True, exist_ok=True)

        (folder / f"{chunk_id}.md").write_text(chunk.text)

        metadata = json.dumps(kb_metadata(chunk), ensure_ascii=False)
        if len(metadata.encode()) > 2000:
            log.warning(
                "metadata for %s is %d bytes",
                chunk_id, len(metadata.encode())
            )

        (folder / f"{chunk_id}.md.metadata.json").write_text(metadata)

    # Metadata-only changes do not require rewriting the Markdown document.
    for chunk_id in changes["metadata_changed"]:
        chunk = chunks_by_id[chunk_id]
        folder = P.kb_export / slugify(chunk.category, 40)
        folder.mkdir(parents=True, exist_ok=True)

        metadata = json.dumps(kb_metadata(chunk), ensure_ascii=False)
        (folder / f"{chunk_id}.md.metadata.json").write_text(metadata)

    # Keep a complete local chunk listing for inspection.
    P.chunks.mkdir(parents=True, exist_ok=True)
    with (P.chunks / "chunks.jsonl").open("w") as f:
        for chunk in all_chunks:
            f.write(chunk.model_dump_json() + "\n")

    #add it here

    # Only reconcile deletions for sources that passed fetch and
    # processing safety checks.
    safe_eligible_sources = (
        eligible_sources - processing_unsafe_sources
    )

    # Also preserve old chunks if an eligible source produced no
    # current chunks. This is a conservative safeguard.
    current_chunk_sources = {
        chunk.source_id for chunk in all_chunks
    }

    safe_eligible_sources -= {
        source_id
        for source_id in safe_eligible_sources
        if source_id not in current_chunk_sources
    }

    deleted_chunk_ids = set()
    deleted_s3_objects = []

    for chunk_id in changes["removed"]:
        old_entry = previous.get(chunk_id, {})
        source_id = old_entry.get("source_id")

        # Never delete chunks belonging to an unsafe or unfetched source.
        if source_id not in safe_eligible_sources:
            continue

        s3_key = old_entry.get("s3_key", "")

        # Only allow deletion under the expected export prefix.
        if not isinstance(s3_key, str) or not s3_key.startswith("kb_export/"):
            log.warning(
                "Skipping deletion of %s: invalid S3 key %r",
                chunk_id,
                s3_key,
            )
            continue

        try:
            relative_path = Path(s3_key).relative_to("kb_export")

            export_root = P.kb_export.resolve()
            markdown_path = (P.kb_export / relative_path).resolve()

            # Prevent paths from escaping the KB export directory.
            if export_root not in markdown_path.parents:
                raise ValueError("Path escapes KB export directory")

            metadata_path = Path(
                str(markdown_path) + ".metadata.json"
            )

            # missing_ok makes a partially completed deletion retryable.
            markdown_path.unlink(missing_ok=True)
            metadata_path.unlink(missing_ok=True)

            deleted_chunk_ids.add(chunk_id)
            deleted_s3_objects.append({
                "chunk_id": chunk_id,
                "s3_key": s3_key,
                "metadata_key": f"{s3_key}.metadata.json",
            })
            log.info(
                "Deleted obsolete chunk %s from source %s",
                chunk_id,
                source_id,
            )

        except (OSError, ValueError) as exc:
            log.warning(
                "Could not delete obsolete chunk %s: %s",
                chunk_id,
                exc,
            )

    # Retain pending removals that could not safely be deleted.
    
    manifest_to_save = dict(previous)
    manifest_to_save.update(current)

    for chunk_id in deleted_chunk_ids:
        manifest_to_save.pop(chunk_id, None)

    # Record cloud operations before updating the local manifest.
    changes["deleted"] = deleted_s3_objects

    if record_s3_sync:
        enqueue_result = enqueue_incremental_changes(
            pending_path=P.reports / "pending_s3_sync.json",
            manifest=manifest_to_save,
            changes=changes,
        )
        log.info("Pending S3 operations: %s", enqueue_result)

    # Save the local manifest only after the queue is safely persisted.
    _write_json(manifest_path, manifest_to_save)


    _write_json(
        P.reports / "dedup.json",
        [
            {"dropped": a, "kept": b, "reason": reason}
            for a, b, reason in dropped
        ],
    )
    _write_json(P.reports / "boilerplate.json", boilerplate)

    log.info(
        "Incremental export: new=%d content_changed=%d "
        "metadata_changed=%d unchanged=%d removed=%d",
        len(changes["new"]),
        len(changes["content_changed"]),
        len(changes["metadata_changed"]),
        len(changes["unchanged"]),
        len(changes["removed"]),
    )
    result = {sid: dict(counter) for sid, counter in stats.items()}
    result["_incremental"] = changes
    
    return result

def kb_metadata(c: Chunk) -> dict:
    """Bedrock KB sidecar. Kept small: S3 Vectors caps filterable metadata at ~2 KB per vector."""
    return {"metadataAttributes": {
        "source_id": c.source_id,
        "category": c.category,
        "doc_type": c.doc_type,
        "doc_id": c.doc_id,
        "title": c.title[:150],
        "url": c.url[:400],
        "fetched_at": c.fetched_at.isoformat(),
    }}


def export_kb(chunks: list[Chunk]) -> None:
    """One file per chunk + .metadata.json, for a Bedrock KB data source with chunking NONE."""
    for c in chunks:
        folder = P.kb_export / slugify(c.category, 40)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{c.chunk_id}.md").write_text(c.text)
        meta = json.dumps(kb_metadata(c), ensure_ascii=False)
        if len(meta.encode()) > 2000:
            log.warning("metadata for %s is %d bytes", c.chunk_id, len(meta.encode()))
        (folder / f"{c.chunk_id}.md.metadata.json").write_text(meta)


# ---- report --------------------------------------------------------------------

def build_report(specs: list[SourceSpec], process_stats: dict | None = None) -> dict:
    fetch_log = _read_json(P.reports / "fetch_log.json", {})
    process_stats = process_stats or _read_json(P.reports / "process_stats.json", {})
    versions = _read_json(P.versions / "versions.json", {})
    emb = SETTINGS.embedding

    rows, totals = [], Counter()
    for s in specs:
        f, p = fetch_log.get(s.id, {}), process_stats.get(s.id, {})
        drops = {k: v for k, v in p.items() if k.startswith("drop_")}
        row = {
            "id": s.id, "name": s.name, "category": s.category,
            "strategy": s.strategy, "skip_reason": s.skip_reason,
            "fetched": f.get("docs", 0), "fetch_errors": f.get("error_count", 0),
            "capped": f.get("skipped_count", 0), "kept_docs": p.get("docs", 0),
            "chunks": p.get("chunks", 0), "tokens": p.get("chunk_tokens", 0), "drops": drops,
            "status": ("skipped" if not s.enabled else "not_fetched" if not f
                       else "ok" if p.get("docs") or f.get("versions")
                       else "covered_by_other" if drops and all(k.startswith("drop_dup") for k in drops)
                       else "empty"),
        }
        rows.append(row)
        for k in ("fetched", "kept_docs", "chunks", "tokens", "fetch_errors"):
            totals[k] += row[k]

    by_category = Counter()
    for r in rows:
        by_category[r["category"]] += r["tokens"]
    report = {
        "generated_at": utcnow().isoformat(),
        "totals": dict(totals),
        "embedding_estimate": {
            "model": emb.model_id,
            "dimensions": emb.dimensions,
            "tokens": totals["tokens"],
            "usd_full_embed": round(totals["tokens"] / 1e6 * emb.price_per_million_tokens, 4),
            "vector_storage_gb": round(totals["chunks"] * emb.dimensions * 4 / 1e9, 4),
        },
        "tokens_by_category": dict(by_category.most_common()),
        "versions": versions,
        "sources": rows,
    }
    _write_json(P.reports / "report.json", report)
    (P.reports / "report.md").write_text(render_report_md(report))
    return report


def render_report_md(r: dict) -> str:
    t, e = r["totals"], r["embedding_estimate"]
    lines = [
        "# InfraPilot corpus report", "", f"Generated {r['generated_at']}", "",
        f"- Docs kept: **{t.get('kept_docs', 0)}** of {t.get('fetched', 0)} fetched",
        f"- Chunks: **{t.get('chunks', 0)}**, tokens: **{t.get('tokens', 0):,}**",
        f"- Full embed with `{e['model']}`: **${e['usd_full_embed']}** "
        f"(vectors ≈ {e['vector_storage_gb']} GB at {e['dimensions']} dims)",
        f"- Fetch errors: {t.get('fetch_errors', 0)}", "",
        "## Tokens by category", "", "| Category | Tokens |", "|---|---:|",
        *[f"| {c} | {n:,} |" for c, n in r["tokens_by_category"].items()], "",
        "## Sources", "",
        "| # | Source | Strategy | Status | Fetched | Kept | Chunks | Tokens | Errors | Capped |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for s in r["sources"]:
        lines.append(f"| {s['id']} | {s['name']} | {s['strategy']} | {s['status']} | {s['fetched']} | "
                     f"{s['kept_docs']} | {s['chunks']} | {s['tokens']:,} | {s['fetch_errors']} | {s['capped']} |")
    lines += ["", "## Version registry", "", "| Tool | Latest | LTS | EOL |", "|---|---|---|---|"]
    for tool, v in r["versions"].items():
        lines.append(f"| {tool} | {v.get('latest') or ''} | {v.get('lts') or ''} | {v.get('eol') or ''} |")
    return "\n".join(lines) + "\n"


def save_process_stats(stats: dict) -> None:
    _write_json(P.reports / "process_stats.json", stats)


def load_versions() -> dict[str, VersionFact]:
    return {k: VersionFact.model_validate(v) for k, v in _read_json(P.versions / "versions.json", {}).items()}
