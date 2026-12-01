"""Package the source-ingestion Lambda for Python 3.12 ARM64."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

import jsii
from aws_cdk import AssetHashType, BundlingOptions, DockerImage, ILocalBundling
from aws_cdk import aws_lambda as lambda_

REPO = Path(__file__).resolve().parents[2]
REQUIREMENTS = REPO / "data_collection" / "requirements-lambda.txt"


def _sources() -> list[Path]:
    return [
        # Include the bundler itself so changes to what gets copied force a new
        # Lambda asset, even when the application source has not changed.
        Path(__file__),
        REQUIREMENTS,
        *sorted((REPO / "data_collection" / "infrapilot_data").rglob("*.py")),
        REPO / "data_collection" / "sources" / "sources.csv",
        REPO / "data_collection" / "sources" / "source_config.yaml",
        *sorted(
            path
            for path in (REPO / "data_collection" / "uploads").rglob("*")
            if path.is_file()
        ),
    ]


def source_hash() -> str:
    digest = hashlib.sha256()
    for path in _sources():
        digest.update(str(path.relative_to(REPO)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


@jsii.implements(ILocalBundling)
class _PipBundle:
    def try_bundle(self, output_dir: str, *, image=None, **_) -> bool:
        pip = [
            sys.executable, "-m", "pip", "install", "--quiet",
            "--disable-pip-version-check", "--target", output_dir,
        ]
        subprocess.run(
            pip + [
                "--platform", "manylinux2014_aarch64", "--implementation", "cp",
                "--python-version", "3.12", "--only-binary=:all:",
                "-r", str(REQUIREMENTS),
            ],
            check=True,
        )
        shutil.rmtree(Path(output_dir) / "bin", ignore_errors=True)

        package = Path(output_dir) / "infrapilot_data"
        # Copy the complete package tree, including subpackages such as
        # infrapilot_data.fetchers. Copying only top-level .py files causes
        # Lambda import failures when pipeline.py imports STRATEGIES.
        shutil.copytree(
            REPO / "data_collection" / "infrapilot_data",
            package,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
        )

        sources = Path(output_dir) / "sources"
        sources.mkdir(parents=True, exist_ok=True)
        for name in ("sources.csv", "source_config.yaml"):
            shutil.copy(REPO / "data_collection" / "sources" / name, sources / name)

        uploads = Path(output_dir) / "uploads"
        shutil.copytree(
            REPO / "data_collection" / "uploads",
            uploads,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
        )
        for name in ("golden_templates", "guardrails"):
            if not (uploads / name).is_dir():
                raise RuntimeError(f"Lambda bundle is missing uploads/{name}")
        return True


def ingest_code() -> lambda_.Code:
    return lambda_.Code.from_asset(
        str(REPO / "data_collection"),
        asset_hash_type=AssetHashType.CUSTOM,
        asset_hash=source_hash(),
        bundling=BundlingOptions(
            image=DockerImage.from_registry("unused"),
            local=_PipBundle(),
        ),
    )
