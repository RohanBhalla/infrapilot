"""The ingestion workflow must finish its refresh when individual sources fail."""

import json

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from infrapilot_infra.knowledge_stack import KnowledgeStack


@pytest.fixture(scope="module")
def states():
    stack = KnowledgeStack(cdk.App(), "WorkflowTest",
                           env=cdk.Environment(account="123456789012", region="us-east-1"))
    machines = Template.from_stack(stack).find_resources("AWS::StepFunctions::StateMachine")
    definition = next(iter(machines.values()))["Properties"]["DefinitionString"]
    parts = definition["Fn::Join"][1]
    return json.loads("".join(p if isinstance(p, str) else "ref" for p in parts))["States"]


def test_failed_source_is_caught_inside_the_map(states):
    inner = states["ProcessSources"]["ItemProcessor"]["States"]
    assert inner["ProcessSource"]["Catch"] == [{
        "ErrorEquals": ["States.ALL"], "ResultPath": "$.error", "Next": "RecordSourceFailure"}]
    assert inner["ProcessSource"]["ResultSelector"] == {"status": "SUCCEEDED"}
    failure = inner["RecordSourceFailure"]
    assert failure["End"] is True
    assert failure["Parameters"] == {
        "status": "FAILED", "source_id.$": "$.source_id", "error.$": "$.error.Error"}


def test_refresh_starts_before_failures_are_reported(states):
    assert states["LoadConfiguredSources"]["Next"] == "ProcessSources"
    assert states["ProcessSources"]["ResultPath"] == "$.results"
    assert states["ProcessSources"]["Next"] == "StartKnowledgeBaseIngestion"
    finalize = states["StartKnowledgeBaseIngestion"]
    assert finalize["ResultPath"] is None  # keeps $.results for the next state
    assert finalize["Next"] == "CollectSourceResults"


def test_execution_fails_when_any_source_failed(states):
    collect = states["CollectSourceResults"]
    assert collect["Parameters"] == {
        "any_failed.$": "States.ArrayContains($.results[*].status, 'FAILED')",
        "results.$": "$.results"}
    choice = states[collect["Next"]]
    assert choice["Choices"] == [
        {"Variable": "$.any_failed", "BooleanEquals": True, "Next": "SourcesFailed"}]
    assert states["SourcesFailed"]["Type"] == "Fail"
    assert states[choice["Default"]]["Type"] == "Succeed"
