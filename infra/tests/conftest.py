"""Shared setup for the CDK tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from infrapilot_infra import chat_bundle

# A small file in the shape the data pipeline writes (see rag/infrapilot_rag/versions.py).
STAND_IN = Path(__file__).parent / "fixtures" / "versions.json"


@pytest.fixture(autouse=True, scope="session")
def versions_file():
    """The chat Lambda bundle needs data_collection/data/versions/versions.json, which the data
    pipeline writes and git ignores, so it's missing on a fresh clone. The tests switch bundling
    off and only hash the file, so the stand-in is enough, and the tests run anywhere."""
    patch = pytest.MonkeyPatch()
    patch.setattr(chat_bundle, "VERSIONS", STAND_IN)
    yield STAND_IN
    patch.undo()
