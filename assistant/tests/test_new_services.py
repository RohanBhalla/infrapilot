"""S3 bucket, SQS queue and OpenSearch generators (TA feedback step 5): every option passes cfn-lint, the
templates have the security settings they promise, the chat asks consent before OpenSearch, and
`prepare` deploys them where it can."""

from __future__ import annotations

import itertools

import pytest
import yaml

from infrapilot_assistant import sandbox
from infrapilot_assistant.classifier import Classification
from infrapilot_assistant.dialog import _resolved, step
from infrapilot_assistant.generators import generate
from infrapilot_assistant.intents import INTENTS
from infrapilot_assistant.state import DialogState

from test_static_site import CfnLoader, needs_linters

BOUNDARY = "arn:aws:iam::088850687383:policy/InfraPilotBoundary"


def plan(intent, **kw):
    return generate(intent, _resolved(INTENTS[intent], kw, {}), {})


def resources(p):
    return yaml.load(p.files[0].content, Loader=CfnLoader)["Resources"]


def C(intent, params=None):
    return Classification(intent=intent, confidence=0.95, standalone_question="q", params=params or {})


@needs_linters
@pytest.mark.parametrize("intent,params", [
    *[("create_s3_bucket", {"versioning": v, "expire_days": d}) for v, d in itertools.product((True, False), (0, 30))],
    *[("create_sqs_queue", {"fifo": f, "dead_letter_queue": d}) for f, d in itertools.product((True, False), repeat=2)],
    ("create_opensearch", {"cost_ack": True}),
    ("create_opensearch", {"cost_ack": True, "instance_type": "t3.medium", "volume_gb": 20}),
])
def test_every_option_passes_cfn_lint(intent, params):
    p = plan(intent, **params)
    status = {v.tool: v.status for v in p.validations}
    assert status["cfn-lint"] == "pass" and "fail" not in status.values(), [v.findings for v in p.validations]
    assert len(p.files) == 1 and p.estimated_cost_note and p.citations


def test_the_bucket_is_private_encrypted_and_https_only():
    r = resources(plan("create_s3_bucket"))
    props = r["Bucket"]["Properties"]
    assert all(props["PublicAccessBlockConfiguration"].values())
    assert props["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]["ServerSideEncryptionByDefault"] == \
        {"SSEAlgorithm": "AES256"}
    assert props["VersioningConfiguration"] == {"Status": "Enabled"}
    deny = r["BucketPolicy"]["Properties"]["PolicyDocument"]["Statement"][0]
    assert deny["Effect"] == "Deny" and deny["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}

    props = resources(plan("create_s3_bucket", versioning=False, expire_days=7))["Bucket"]["Properties"]
    assert "VersioningConfiguration" not in props and props["LifecycleConfiguration"]["Rules"][0]["ExpirationInDays"] == 7


def test_the_queue_has_a_dead_letter_queue_and_an_alarm():
    r = resources(plan("create_sqs_queue"))
    q = r["Queue"]["Properties"]
    assert q["SqsManagedSseEnabled"] is True and q["MessageRetentionPeriod"] == 4 * 86400
    assert q["RedrivePolicy"] == {"deadLetterTargetArn": {"Fn::GetAtt": ["DeadLetterQueue", "Arn"]}, "maxReceiveCount": 3}
    assert r["FailedMessagesAlarm"]["Properties"]["MetricName"] == "ApproximateNumberOfMessagesVisible"
    # SQS refuses a policy statement that names more than one resource (found deploying it, 2026-12-08).
    for queue in ("Queue", "DeadLetterQueue"):
        policy = r[f"{queue}Policy"]["Properties"]
        assert policy["Queues"] == [{"Ref": queue}]
        assert [st["Resource"] for st in policy["PolicyDocument"]["Statement"]] == [{"Fn::GetAtt": [queue, "Arn"]}]

    r = resources(plan("create_sqs_queue", fifo=True, dead_letter_queue=False))
    assert r["Queue"]["Properties"]["FifoQueue"] is True and "DeadLetterQueue" not in r
    assert r["BacklogAlarm"]["Properties"]["MetricName"] == "ApproximateAgeOfOldestMessage"


def test_opensearch_is_small_encrypted_and_iam_only():
    p = plan("create_opensearch", cost_ack=True)
    d = resources(p)["Domain"]["Properties"]
    assert d["ClusterConfig"]["InstanceType"] == "t3.small.search" and d["ClusterConfig"]["InstanceCount"] == 1
    assert d["EBSOptions"]["VolumeSize"] == 10
    assert d["EncryptionAtRestOptions"] == {"Enabled": True} and d["NodeToNodeEncryptionOptions"] == {"Enabled": True}
    assert d["DomainEndpointOptions"]["EnforceHTTPS"] is True
    principal = d["AccessPolicies"]["Statement"][0]["Principal"]["AWS"]
    assert principal == {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:root"}  # not "*"
    assert "$0.036/hour" in p.estimated_cost_note


def test_bad_values_fall_back_with_a_note():
    p = plan("create_opensearch", cost_ack=True, instance_type="huge", domain_name="My Domain!")
    d = resources(p)["Domain"]["Properties"]
    assert d["ClusterConfig"]["InstanceType"] == "t3.small.search"
    assert len([n for n in p.notes if "so I used" in n]) == 2


def test_opensearch_asks_for_consent_and_can_be_declined():
    st = DialogState()
    t = step("create an opensearch cluster", st, C("create_opensearch"))
    assert t.type == "clarification" and t.questions[0].slot == "cost_ack" and "$0.04/hour" in t.questions[0].question
    t = step("no, too expensive", st, C("create_opensearch", {"cost_ack": "false"}))
    assert t.type == "out_of_scope" and "won't create an OpenSearch domain" in t.message

    # The model can't consent for the user: only an answer to our question, or the user's own words about cost.
    t = step("set up opensearch", DialogState(), C("create_opensearch", {"cost_ack": "true"}))
    assert t.type == "clarification"


def test_buckets_and_queues_need_no_details():
    for intent in ("create_s3_bucket", "create_sqs_queue"):
        t = step("make one", DialogState(), C(intent))
        assert t.type == "ready", t.message


def test_listing_resources_is_its_own_turn():
    st = DialogState(intent="deploy_lambda", params={"trigger": "schedule"}, status="collecting")
    t = step("what's in my aws account?", st, C("list_resources"))
    assert t.type == "resources" and st.intent == "deploy_lambda"  # the unfinished task stays


def test_where_each_one_can_be_deployed():
    bucket = sandbox.prepare(plan("create_s3_bucket"), "abcdefghij", BOUNDARY)  # the sandbox can make buckets
    assert bucket.stack_name == "ip-sbx-abcdefghij" and bucket.upload_to is None
    with pytest.raises(sandbox.NotDeployable, match="SQS"):
        sandbox.prepare(plan("create_sqs_queue"), "abcdefghij", BOUNDARY)
    assert sandbox.prepare(plan("create_sqs_queue"), "abcdefghij", BOUNDARY, target="account").stack_name \
        == "infrapilot-abcdefghij"

    search = sandbox.prepare(plan("create_opensearch", cost_ack=True), "abcdefghij", BOUNDARY, target="account")
    # The deploy role only manages infrapilot-* domains, so the domain is named after the stack.
    assert search.parameters == {"DomainName": "infrapilot-abcdefghij"}
