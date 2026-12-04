"""EKS generator: both autoscalers produce a template cfn-lint accepts, Kubernetes manifests, and
the cheap defaults (no NAT gateway, no load balancer, API limited to AdminCidr)."""

from __future__ import annotations

import os

import pytest
import yaml

from infrapilot_assistant.dialog import _resolved
from infrapilot_assistant.generators import eks, generate
from infrapilot_assistant.intents import INTENTS
from infrapilot_assistant.sandbox import NotDeployable, prepare

from test_static_site import CfnLoader, needs_linters

VERSIONS = {"amazon-eks": {"latest": "1.37-eks-4", "extra": {"supported_cycles": ["1.37", "1.36", "1.35", "1.34"]}}}


def plan_for(**kw):
    params = _resolved(INTENTS["eks_cluster"], {"cost_ack": True, **kw}, VERSIONS)
    return generate("eks_cluster", params, VERSIONS)


def file(plan, path):
    return next(f.content for f in plan.files if f.path == path)


def template(plan):
    return yaml.load(file(plan, eks.TEMPLATE_PATH), Loader=CfnLoader)


def test_karpenter_means_eks_auto_mode_with_a_capped_node_pool():
    plan = plan_for(node_instance_type="t3.medium", max_nodes=4)
    assert [f.path for f in plan.files] == [eks.TEMPLATE_PATH, eks.NODEPOOL_PATH, eks.APP_PATH]
    cluster = template(plan)["Resources"]["Cluster"]["Properties"]
    assert cluster["ComputeConfig"]["Enabled"] is True and cluster["StorageConfig"]["BlockStorage"]["Enabled"]
    assert cluster["Version"] == {"Ref": "KubernetesVersion"} and "NodeGroup" not in template(plan)["Resources"]
    pool = yaml.safe_load(file(plan, eks.NODEPOOL_PATH))
    assert pool["spec"]["limits"]["cpu"] == "8"  # 4 nodes x 2 vCPUs
    assert pool["spec"]["template"]["spec"]["requirements"][0]["values"] == ["t3.medium"]
    assert template(plan)["Parameters"]["KubernetesVersion"]["Default"] == "1.37"
    assert "Auto Mode fee" in plan.estimated_cost_note and "$0.31/hour" in plan.estimated_cost_note  # 4 nodes


def test_cluster_autoscaler_gets_a_node_group_and_a_scoped_pod_identity_role():
    plan = plan_for(autoscaler="cluster_autoscaler", node_instance_type="m7g.large", max_nodes=5)
    t = template(plan)
    assert [f.path for f in plan.files] == [eks.TEMPLATE_PATH, eks.APP_PATH]
    ng = t["Resources"]["NodeGroup"]["Properties"]
    assert ng["AmiType"] == "AL2023_ARM_64_STANDARD" and t["Parameters"]["MaxNodes"]["Default"] == 5
    assume = t["Resources"]["AutoscalerRole"]["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]
    assert assume["Principal"] == {"Service": "pods.eks.amazonaws.com"}
    write = t["Resources"]["AutoscalerRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"][1]
    assert "autoscaling:SetDesiredCapacity" in write["Action"] and "Condition" in write  # only this cluster
    assert t["Resources"]["AutoscalerIdentity"]["Properties"]["ServiceAccount"] == "cluster-autoscaler"
    assert any("helm install cluster-autoscaler" in s for s in plan.setup)


def test_cheap_and_locked_down_by_default():
    for plan in (plan_for(), plan_for(autoscaler="cluster_autoscaler")):
        t = template(plan)
        kinds = {r["Type"] for r in t["Resources"].values()}
        assert "AWS::EC2::NatGateway" not in kinds and "AdminCidr" in t["Parameters"]
        assert "Default" not in t["Parameters"]["AdminCidr"]  # the user must say who can reach the API
        cluster = t["Resources"]["Cluster"]["Properties"]
        assert cluster["ResourcesVpcConfig"]["PublicAccessCidrs"] == [{"Ref": "AdminCidr"}]
        docs = list(yaml.safe_load_all(file(plan, eks.APP_PATH)))
        assert [d["kind"] for d in docs] == ["Namespace", "Deployment", "Service", "NetworkPolicy",
                                            "HorizontalPodAutoscaler"]
        assert docs[2]["spec"].get("type", "ClusterIP") == "ClusterIP"  # no load balancer bill


def test_bad_inputs_fall_back_with_a_note():
    plan = plan_for(cluster_name="my cluster!", node_instance_type="t3.micro", k8s_version="1.20", region="moon")
    notes = " ".join(plan.notes)
    assert "infrapilot-demo" in notes and "t3.medium" in notes and "1.37" in notes and "us-east-1" in notes
    assert template(plan)["Parameters"]["KubernetesVersion"]["Default"] == "1.37"


def test_no_plan_without_cost_consent_and_never_in_the_sandbox():
    assert generate("eks_cluster", {"cost_ack": False}, VERSIONS) is None
    with pytest.raises(NotDeployable, match="EKS"):
        prepare(plan_for(), "abc1234567", "arn:aws:iam::000000000000:policy/b")


@pytest.mark.parametrize("instance_type, n", [("t3.medium", 2), ("m7g.large", 2), ("c7i.2xlarge", 8),
                                              ("m6i.xlarge", 4), ("x", None)])
def test_vcpus(instance_type, n):
    assert eks.vcpus(instance_type) == n


@needs_linters
@pytest.mark.parametrize("autoscaler", ["karpenter", "cluster_autoscaler"])
def test_templates_pass_cfn_lint(autoscaler):
    status = {v.tool: v.status for v in plan_for(autoscaler=autoscaler).validations}
    assert status["cfn-lint"] == "pass", plan_for(autoscaler=autoscaler).validations


@pytest.mark.skipif(not os.environ.get("INFRAPILOT_VALIDATOR_URL"), reason="validator image not running")
@pytest.mark.parametrize("autoscaler", ["karpenter", "cluster_autoscaler"])
def test_every_linter_in_the_image_passes(autoscaler):
    import json
    import urllib.request

    plan = plan_for(autoscaler=autoscaler)
    req = urllib.request.Request(os.environ["INFRAPILOT_VALIDATOR_URL"],
                                 json.dumps({"files": [f.model_dump() for f in plan.files]}).encode())
    body = json.loads(urllib.request.urlopen(req, timeout=60).read())
    assert all(v["status"] == "pass" for v in body["validations"]), body


@pytest.mark.parametrize("autoscaler", ["karpenter", "cluster_autoscaler"])
def test_both_kinds_install_metrics_server_so_the_hpa_has_cpu_numbers(autoscaler):
    # Found in the EKS test window (2026-12-04): Auto Mode's HPA showed `cpu: <unknown>` without it.
    import yaml as _yaml
    from infrapilot_assistant.sandbox import _CfnLoader

    plan = eks.generate({"autoscaler": autoscaler, "node_instance_type": "t3.medium", "max_nodes": 2})
    assert any(f.path == "k8s/nodepool.yaml" for f in plan.files) == (autoscaler == "karpenter")
    template = _yaml.load(plan.files[0].content, Loader=_CfnLoader)
    addons = [r["Properties"]["AddonName"] for r in template["Resources"].values() if r["Type"] == "AWS::EKS::Addon"]
    assert "metrics-server" in addons
