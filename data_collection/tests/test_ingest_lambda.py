"""Source Lambda handler tests against an in-memory S3 (no AWS, no network)."""

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from infrapilot_data import ingest_lambda, pipeline
from infrapilot_data.config import Paths
from infrapilot_data.models import FetchResult, RawDoc, SourceSpec

SOURCE = "15"
BUCKET = "test-bucket"
MANIFEST = f"manifests/sources/{SOURCE}.json"
PAGE_A, PAGE_B = "https://example.com/alpha", "https://example.com/beta"


class FakeS3:
    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self):
        self.objects = {}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise self.exceptions.NoSuchKey(Key)
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body, **_):
        self.objects[Key] = Body

    def upload_file(self, filename, bucket, key):
        self.objects[key] = Path(filename).read_bytes()

    def download_file(self, bucket, key, filename):
        Path(filename).write_bytes(self.objects[key])

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)

    def get_paginator(self, _):
        return SimpleNamespace(paginate=lambda Bucket, Prefix: [
            {"Contents": [{"Key": k} for k in sorted(self.objects) if k.startswith(Prefix)]}])


def body(topic: str, sections: int) -> str:
    return f"# {topic}\n\n" + "\n\n".join(
        f"## {topic} section {i}\n\n" + " ".join(
            f"{topic} item {i}-{n} explains one configuration setting in detail." for n in range(30))
        for i in range(sections))


class Env:
    def __init__(self, tmp_path, monkeypatch):
        self.s3 = FakeS3()
        self.monkeypatch, self.tmp_path, self.runs = monkeypatch, tmp_path, 0
        self.states = []
        self.category = "AWS"
        monkeypatch.setattr(ingest_lambda, "_s3", lambda: self.s3)
        monkeypatch.setattr(ingest_lambda, "load_sources", lambda: [SourceSpec(
            id=SOURCE, category=self.category, name="Docs", url="https://example.com",
            sheet_type="Fetch", strategy="page")])
        monkeypatch.setattr(ingest_lambda, "_record_state",
                            lambda sid, run, status, **_: self.states.append(status))

    def run(self, pages: dict, skipped=(), errors=()):
        self.runs += 1
        paths = Paths(data=self.tmp_path / str(self.runs))  # cold container: empty /tmp
        self.monkeypatch.setattr(ingest_lambda, "P", paths)
        self.monkeypatch.setattr(pipeline, "P", paths)

        def run_fetch(specs, **_):
            result = FetchResult(
                source_id=SOURCE, skipped_urls=list(skipped), errors=list(errors),
                docs=[RawDoc(source_id=SOURCE, url=u, format="markdown", body=b)
                      for u, b in pages.items()])
            pipeline.save_fetch(specs[0], result)
            return {SOURCE: result}

        self.monkeypatch.setattr(ingest_lambda, "run_fetch", run_fetch)
        return ingest_lambda.handler(
            {"source_id": SOURCE, "bucket": BUCKET, "run_id": "run"}, None)

    def manifest(self):
        return json.loads(self.s3.objects[MANIFEST])

    def exported(self):
        return {k for k in self.s3.objects if k.startswith("kb_export/") and k.endswith(".md")}

    def page_chunks(self, name):
        return {k for k in self.exported() if f"s{SOURCE}-{name}-" in k}

    def assert_consistent(self):
        """Every published chunk is tracked, and every tracked chunk is published."""
        assert {e["s3_key"] for e in self.manifest().values()} == self.exported()
        assert all(f"{k}.metadata.json" in self.s3.objects for k in self.exported())


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def test_unchanged_rerun_uploads_and_deletes_nothing(env):
    pages = {PAGE_A: body("alpha", 4), PAGE_B: body("beta", 4)}
    assert env.run(pages)["uploaded_count"] > 0
    before = env.exported()
    result = env.run(pages)
    assert (result["uploaded_count"], result["deleted_count"]) == (0, 0)
    assert env.exported() == before
    env.assert_consistent()


def test_capped_source_still_removes_superseded_chunks(env):
    env.run({PAGE_A: body("alpha", 6)}, skipped=["over max_pages"])
    before = env.page_chunks("alpha")
    env.run({PAGE_A: body("alpha", 2)}, skipped=["over max_pages"])
    assert env.page_chunks("alpha") < before
    env.assert_consistent()


def test_page_missing_from_partial_fetch_is_kept_then_removed_by_complete_fetch(env):
    env.run({PAGE_A: body("alpha", 4), PAGE_B: body("beta", 4)})
    beta = env.page_chunks("beta")
    env.run({PAGE_A: body("alpha", 4)}, skipped=["over max_pages"])
    assert env.page_chunks("beta") == beta
    env.assert_consistent()
    env.run({PAGE_A: body("alpha", 4)})
    assert not env.page_chunks("beta")
    env.assert_consistent()


def test_chunks_absent_from_partial_snapshot_stay_tracked(env):
    env.run({PAGE_A: body("alpha", 4), PAGE_B: body("beta", 4)})
    beta = env.page_chunks("beta")
    for key in [k for k in env.s3.objects if k.startswith("raw/")]:
        del env.s3.objects[key]  # previous raw snapshot lost
    result = env.run({PAGE_A: body("alpha", 4)}, skipped=["over max_pages"])
    assert result["retained_count"] == len(beta) > 0
    assert env.page_chunks("beta") == beta
    env.assert_consistent()


def test_near_empty_page_keeps_last_good_chunks_and_recovers(env):
    good = {PAGE_A: body("alpha", 4), PAGE_B: body("beta", 4)}
    env.run(good)
    before = env.exported()
    result = env.run({**good, PAGE_B: "oops"})
    assert result["deleted_count"] == 0 and result["retained_count"] > 0
    assert env.exported() == before
    env.assert_consistent()
    assert env.run(good)["uploaded_count"] == 0
    env.run({PAGE_A: good[PAGE_A], PAGE_B: "oops"})
    env.run({PAGE_A: good[PAGE_A]})  # page really removed: retained chunks go too
    assert not env.page_chunks("beta")
    env.assert_consistent()


def test_normalize_failure_keeps_only_that_pages_chunks(env, monkeypatch):
    env.run({PAGE_A: body("alpha", 6), PAGE_B: body("beta", 4)})
    alpha, beta = env.page_chunks("alpha"), env.page_chunks("beta")
    real = ingest_lambda.normalize

    def flaky(raw, spec):
        if raw.url == PAGE_B:
            raise ValueError("bad page")
        return real(raw, spec)

    monkeypatch.setattr(ingest_lambda, "normalize", flaky)
    env.run({PAGE_A: body("alpha", 2), PAGE_B: body("beta", 4)})
    assert env.page_chunks("beta") == beta
    assert env.page_chunks("alpha") < alpha
    env.assert_consistent()


def test_category_change_on_capped_source_leaves_no_old_copies(env):
    pages = {PAGE_A: body("alpha", 4)}
    env.run(pages, skipped=["over max_pages"])
    env.category = "Containers"
    env.run(pages, skipped=["over max_pages"])
    assert all(k.startswith("kb_export/containers/") for k in env.exported())
    env.assert_consistent()


def test_fetch_error_raises_and_leaves_published_state_alone(env):
    env.run({PAGE_A: body("alpha", 4)})
    before = dict(env.s3.objects)
    with pytest.raises(RuntimeError):
        env.run({}, errors=["HTTP 503"])
    assert env.s3.objects == before
    assert env.states[-1] == "FAILED"


def test_finalizer_starts_one_job_with_a_valid_description(monkeypatch):
    calls = []
    client = SimpleNamespace(start_ingestion_job=lambda **kw: (
        calls.append(kw), {"ingestionJob": {"ingestionJobId": "job-1"}})[1])
    monkeypatch.setattr(ingest_lambda.boto3, "client", lambda *a, **k: client)
    result = ingest_lambda.handler({
        "operation": "finalize", "bucket": BUCKET, "knowledge_base_id": "kb",
        "data_source_id": "ds", "run_id": "run"}, None)
    assert result["ingestion_job_id"] == "job-1"
    assert len(calls) == 1 and len(calls[0]["description"]) <= 200
