
"""Chunk-level change detection for incremental RAG processing."""

from __future__ import annotations

import json

from .models import Chunk
from .text import sha256, slugify


def chunk_s3_key(chunk: Chunk) -> str:
    """Return the relative S3 export key for a chunk."""
    category = slugify(chunk.category, 40)
    return f"kb_export/{category}/{chunk.chunk_id}.md"


def metadata_hash(chunk: Chunk) -> str:
    """Hash retrieval metadata, excluding volatile fetched_at."""

    metadata = {
        "source_id": chunk.source_id,
        "category": chunk.category,
        "doc_type": chunk.doc_type,
        "doc_id": chunk.doc_id,
        "title": chunk.title[:150],
        "url": chunk.url[:400],
    }

    serialized = json.dumps(
        metadata,
        sort_keys=True,
        ensure_ascii=False,
    )

    return sha256(serialized)


def build_chunk_manifest(chunks: list[Chunk]) -> dict:
    """Build a manifest containing the current chunk state."""

    manifest = {}

    for chunk in chunks:
        if chunk.chunk_id in manifest:
            raise ValueError(f"Duplicate chunk ID: {chunk.chunk_id}")

        manifest[chunk.chunk_id] = {
            "source_id": chunk.source_id, # to preserve existing hashes
            "doc_id": chunk.doc_id,
            "content_hash": chunk.content_hash,
            "metadata_hash": metadata_hash(chunk),
            "s3_key": chunk_s3_key(chunk),
            #"fetched_at": chunk.fetched_at.isoformat(),-> removed this because it will keep changing even if source docs are the same
        }

    return manifest


def compare_chunk_manifests(
    current: dict,
    previous: dict,
) -> dict:
    """Classify chunks by comparing current and previous manifests."""

    new = []
    content_changed = []
    metadata_changed = []
    unchanged = []
    removed = []
    relocated = []

    for chunk_id, entry in current.items():
        old = previous.get(chunk_id)

        if old is None:
            new.append(chunk_id)

        elif old["s3_key"] != entry["s3_key"]:
            content_changed.append(chunk_id)

            relocated.append({
                "chunk_id": chunk_id,
                "old_s3_key": old["s3_key"],
                "new_s3_key": entry["s3_key"],
            })

        elif old["content_hash"] != entry["content_hash"]:
            content_changed.append(chunk_id)

        elif old["metadata_hash"] != entry["metadata_hash"]:
            metadata_changed.append(chunk_id)

        else:
            unchanged.append(chunk_id)

    removed = sorted(set(previous) - set(current))

    return {
        "new": sorted(new),
        "content_changed": sorted(content_changed),
        "metadata_changed": sorted(metadata_changed),
        "unchanged": sorted(unchanged),
        "removed": removed,
        "relocated": relocated,

    }
