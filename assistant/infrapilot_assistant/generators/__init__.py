"""File generators (plan C10): one per task intent, each returning a `Plan`."""

from __future__ import annotations

from typing import Callable

from ..plan import Plan
from . import container, eks, github_actions, lambda_function, opensearch, s3_bucket, sqs_queue, static_site

GENERATORS: dict[str, Callable[[dict, dict | None], Plan | None]] = {
    "cicd_github_actions": github_actions.generate,
    "containerize": container.generate,
    "deploy_lambda": lambda_function.generate,
    "deploy_static_site": static_site.generate,
    "eks_cluster": eks.generate,
    "create_s3_bucket": s3_bucket.generate,
    "create_sqs_queue": sqs_queue.generate,
    "create_opensearch": opensearch.generate,
}


def generate(intent: str, params: dict, versions: dict | None = None) -> Plan | None:
    """The plan for a ready task, or None when that task has no generator yet."""
    gen = GENERATORS.get(intent)
    return gen(params, versions) if gen else None
