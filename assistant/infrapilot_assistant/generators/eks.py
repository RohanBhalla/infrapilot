"""EKS generator (plan C10, Feature 4.3): a Kubernetes cluster with node autoscaling, as a
CloudFormation template, plus a sample app with a Horizontal Pod Autoscaler.

Two ways to scale nodes, from the `autoscaler` detail:
- karpenter (default): **EKS Auto Mode**, which is Karpenter run by AWS. Everything is in the
  template; a NodePool in `k8s/nodepool.yaml` picks the instance type and caps the total CPU at
  max_nodes instances' worth.
- cluster_autoscaler: a managed node group (1 to max_nodes) and the Cluster Autoscaler, installed
  with Helm, using an IAM role through EKS Pod Identity (no OIDC provider to manage).

Kept cheap on purpose: public subnets only (no NAT gateway, ~$32/month), a ClusterIP Service (no
load balancer, ~$16/month; reach the app with `kubectl port-forward`), and one node to start. The
Kubernetes API is only reachable from the CIDR the user passes in (`AdminCidr`).

Checkov rules skipped on purpose have the reason next to them: a KMS key for secrets and control
plane logs add cost, and a public API endpoint is how a laptop reaches the cluster without a VPN.
"""

from __future__ import annotations

import re

from ..plan import Plan, PlanFile, Source
from . import validate
from .github_actions import _scalar
from .static_site import _is_yes, _skip

TEMPLATE_PATH = "infra/eks-cluster.yaml"
NODEPOOL_PATH = "k8s/nodepool.yaml"
APP_PATH = "k8s/app.yaml"
NAMESPACE = "web"
STACK = "eks-cluster"
FALLBACK_VERSION = "1.34"  # used only when the registry has no EKS version
NAME = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,99}")
INSTANCE = re.compile(r"([a-z]+)(\d+)([a-z-]*)\.(\d*)(nano|micro|small|medium|large|xlarge|metal)")
APP_IMAGE = "public.ecr.aws/nginx/nginx-unprivileged:1.28-alpine"  # listens on 8080 as a normal user

DOCS = [
    Source(title="Create an Amazon EKS cluster", url="https://docs.aws.amazon.com/eks/latest/userguide/create-cluster.html"),
    Source(title="Grant IAM users access to Kubernetes with EKS access entries",
           url="https://docs.aws.amazon.com/eks/latest/userguide/access-entries.html"),
    Source(title="Horizontal Pod Autoscaler", url="https://kubernetes.io/docs/tasks/run-application/horizontal-pod-autoscale/"),
]
AUTO_DOCS = [
    Source(title="Automate cluster infrastructure with EKS Auto Mode",
           url="https://docs.aws.amazon.com/eks/latest/userguide/automode.html"),
    Source(title="Create an EKS Auto Mode cluster with the AWS CLI",
           url="https://docs.aws.amazon.com/eks/latest/userguide/automode-get-started-cli.html"),
    Source(title="EKS Auto Mode supported instances",
           url="https://docs.aws.amazon.com/eks/latest/userguide/automode-learn-instances.html"),
]
CA_DOCS = [
    Source(title="Cluster Autoscaler on AWS",
           url="https://github.com/kubernetes/autoscaler/blob/master/cluster-autoscaler/cloudprovider/aws/README.md"),
    Source(title="Learn how EKS Pod Identity grants pods access to AWS services",
           url="https://docs.aws.amazon.com/eks/latest/userguide/pod-identities.html"),
    Source(title="Simplify node lifecycle with managed node groups",
           url="https://docs.aws.amazon.com/eks/latest/userguide/managed-node-groups.html"),
]


def vcpus(instance_type: str) -> int | None:
    """vCPUs of common sizes (large = 2, xlarge = 4, 4xlarge = 16); None if we can't tell."""
    m = INSTANCE.fullmatch(instance_type)
    if not m:
        return None
    family, size, mult = m.group(1), m.group(5), m.group(4)
    if size == "medium":
        return 2 if family == "t" else 1
    if size == "large":
        return 2
    if size == "xlarge":
        return 4 * (int(mult) if mult else 1)
    return None


def _arm(instance_type: str) -> bool:
    m = INSTANCE.fullmatch(instance_type)
    return bool(m and "g" in m.group(3))  # m7g, c8gd, t4g: Graviton


def _managed(name: str) -> str:
    return f"!Sub arn:${{AWS::Partition}}:iam::aws:policy/{name}"


def _role(logical: str, service: str, policies: list[str], tag_session: bool = False, comment: str = "") -> list[str]:
    actions = "[sts:AssumeRole, sts:TagSession]" if tag_session else "sts:AssumeRole"
    out = ["", f"  # {comment}"] if comment else [""]
    return out + [
        f"  {logical}:",
        "    Type: AWS::IAM::Role",
        "    Properties:",
        "      AssumeRolePolicyDocument:",
        '        Version: "2012-10-17"',
        "        Statement:",
        "          - Effect: Allow",
        f"            Principal: {{Service: {service}}}",
        f"            Action: {actions}",
        "      ManagedPolicyArns:",
        *[f"        - {_managed(p)}" for p in policies],
    ]


def _network() -> list[str]:
    out = [
        "",
        "  # Public subnets only: no NAT gateway (about $32/month). Nodes get public IPs but the",
        "  # node security group (made by EKS) only accepts traffic from the cluster.",
        "  Vpc:",
        "    Type: AWS::EC2::VPC",
        "    Properties:",
        "      CidrBlock: 10.0.0.0/16",
        "      EnableDnsSupport: true",
        "      EnableDnsHostnames: true",
        "      Tags: [{Key: Name, Value: !Ref ClusterName}]",
        "  InternetGateway:",
        "    Type: AWS::EC2::InternetGateway",
        "  GatewayAttachment:",
        "    Type: AWS::EC2::VPCGatewayAttachment",
        "    Properties:",
        "      VpcId: !Ref Vpc",
        "      InternetGatewayId: !Ref InternetGateway",
        "  RouteTable:",
        "    Type: AWS::EC2::RouteTable",
        "    Properties:",
        "      VpcId: !Ref Vpc",
        "  InternetRoute:",
        "    Type: AWS::EC2::Route",
        "    DependsOn: GatewayAttachment",
        "    Properties:",
        "      RouteTableId: !Ref RouteTable",
        "      DestinationCidrBlock: 0.0.0.0/0",
        "      GatewayId: !Ref InternetGateway",
    ]
    for i in (0, 1):  # EKS needs subnets in two Availability Zones
        out += [
            f"  Subnet{i}:",
            "    Type: AWS::EC2::Subnet",
        ] + _skip(("CKV_AWS_130", "Nodes need public IPs to reach the internet without a NAT gateway.")) + [
            "    Properties:",
            "      VpcId: !Ref Vpc",
            f"      CidrBlock: 10.0.{i * 64}.0/18",
            f"      AvailabilityZone: !Select [{i}, !GetAZs \"\"]",
            "      MapPublicIpOnLaunch: true",
            "      Tags:",
            "        - Key: kubernetes.io/role/elb",
            '          Value: "1"',
            f"  Subnet{i}Routes:",
            "    Type: AWS::EC2::SubnetRouteTableAssociation",
            "    Properties:",
            f"      SubnetId: !Ref Subnet{i}",
            "      RouteTableId: !Ref RouteTable",
        ]
    return out


def _template(auto: bool, version: str, instance_type: str, max_nodes: int, name: str) -> str:
    out = [
        "# Generated by InfraPilot: an EKS cluster with node autoscaling "
        + ("(EKS Auto Mode, which runs Karpenter for you)." if auto else "(managed node group + Cluster Autoscaler)."),
        'AWSTemplateFormatVersion: "2010-09-09"',
        "Description: EKS cluster in its own VPC, " + ("EKS Auto Mode" if auto else "with Cluster Autoscaler"),
        "",
        "Parameters:",
        "  ClusterName:",
        "    Type: String",
        f"    Default: {name}",
        "    AllowedPattern: ^[A-Za-z][A-Za-z0-9-]{0,99}$",
        "  KubernetesVersion:",
        "    Type: String",
        f'    Default: "{version}"',
        "  AdminCidr:",
        "    Type: String",
        "    AllowedPattern: ^(\\d{1,3}\\.){3}\\d{1,3}/\\d{1,2}$",
        "    Description: Who can reach the Kubernetes API, e.g. your IP as 203.0.113.7/32",
    ]
    if not auto:
        out += [
            "  NodeInstanceType:",
            "    Type: String",
            f"    Default: {instance_type}",
            "  MaxNodes:",
            "    Type: Number",
            f"    Default: {max_nodes}",
            "    MinValue: 1",
            "    MaxValue: 20",
        ]
    out += ["", "Resources:"]
    out += _network()

    cluster_policies = ["AmazonEKSClusterPolicy"] + (
        ["AmazonEKSComputePolicy", "AmazonEKSBlockStoragePolicyV2", "AmazonEKSLoadBalancingPolicy",
         "AmazonEKSNetworkingPolicy"] if auto else [])
    out += _role("ClusterRole", "eks.amazonaws.com", cluster_policies, tag_session=auto,
                 comment="The role the EKS control plane uses" + (" (Auto Mode also manages nodes, storage and"
                                                                  " load balancers with it)." if auto else "."))
    node_policies = (["AmazonEKSWorkerNodeMinimalPolicy", "AmazonEC2ContainerRegistryPullOnly"] if auto else
                     ["AmazonEKSWorkerNodePolicy", "AmazonEKS_CNI_Policy", "AmazonEC2ContainerRegistryPullOnly"])
    out += _role("NodeRole", "ec2.amazonaws.com", node_policies, comment="The role every node runs with.")

    out += ["", "  Cluster:", "    Type: AWS::EKS::Cluster"]
    out += _skip(
        ("CKV_AWS_58", "Encrypting Kubernetes secrets with your own KMS key costs $1/month; EKS already "
                       "encrypts its storage."),
        ("CKV_AWS_37", "Control plane logs go to CloudWatch Logs and are billed per GB; turn on `api` and "
                       "`audit` in Logging when you need them."),
        ("CKV_AWS_39", "A public endpoint lets you use kubectl from your laptop; AdminCidr limits who can reach it."),
    )
    out += [
        "    Properties:",
        "      Name: !Ref ClusterName",
        "      Version: !Ref KubernetesVersion",
        "      RoleArn: !GetAtt ClusterRole.Arn",
        "      AccessConfig:",
        "        AuthenticationMode: API  # access entries, not the aws-auth ConfigMap",
        "        BootstrapClusterCreatorAdminPermissions: true  # whoever creates the stack is admin",
        "      ResourcesVpcConfig:",
        "        SubnetIds: [!Ref Subnet0, !Ref Subnet1]",
        "        EndpointPublicAccess: true",
        "        EndpointPrivateAccess: true",
        "        PublicAccessCidrs: [!Ref AdminCidr]",
    ]
    if auto:
        out += [
            "      BootstrapSelfManagedAddons: false  # Auto Mode runs networking, DNS and storage itself",
            "      ComputeConfig:",
            "        Enabled: true",
            "        NodeRoleArn: !GetAtt NodeRole.Arn",
            "        NodePools: [system]  # your workloads use the NodePool in k8s/nodepool.yaml",
            "      KubernetesNetworkConfig:",
            "        ElasticLoadBalancing:",
            "          Enabled: true",
            "      StorageConfig:",
            "        BlockStorage:",
            "          Enabled: true",
            "",
            "  # Auto Mode doesn't include metrics-server, and without it the Horizontal Pod Autoscaler has",
            "  # no CPU numbers. It runs on Auto Mode's system nodes.",
            "  MetricsServer:",
            "    Type: AWS::EKS::Addon",
            "    Properties:",
            "      ClusterName: !Ref Cluster",
            "      AddonName: metrics-server",
        ]
    else:
        out += [
            "",
            "  # Nodes for everything. The Cluster Autoscaler changes the count between 1 and MaxNodes;",
            "  # EKS tags the group's Auto Scaling group so the autoscaler finds it.",
            "  NodeGroup:",
            "    Type: AWS::EKS::Nodegroup",
            "    Properties:",
            "      ClusterName: !Ref Cluster",
            "      NodeRole: !GetAtt NodeRole.Arn",
            "      Subnets: [!Ref Subnet0, !Ref Subnet1]",
            f"      AmiType: {'AL2023_ARM_64_STANDARD' if _arm(instance_type) else 'AL2023_x86_64_STANDARD'}",
            "      InstanceTypes: [!Ref NodeInstanceType]",
            "      ScalingConfig:",
            "        MinSize: 1",
            "        DesiredSize: 1",
            "        MaxSize: !Ref MaxNodes",
            "      UpdateConfig:",
            "        MaxUnavailable: 1",
            "",
            "  # Lets pods get AWS credentials from their service account (used by the Cluster Autoscaler).",
            "  PodIdentityAgent:",
            "    Type: AWS::EKS::Addon",
            "    Properties:",
            "      ClusterName: !Ref Cluster",
            "      AddonName: eks-pod-identity-agent",
            "  MetricsServer:  # CPU numbers for the Horizontal Pod Autoscaler",
            "    Type: AWS::EKS::Addon",
            "    DependsOn: NodeGroup",
            "    Properties:",
            "      ClusterName: !Ref Cluster",
            "      AddonName: metrics-server",
            "",
            "  # The Cluster Autoscaler's AWS permissions: read the node groups, and change only this",
            "  # cluster's groups.",
            "  AutoscalerRole:",
            "    Type: AWS::IAM::Role",
            "    Properties:",
            "      AssumeRolePolicyDocument:",
            '        Version: "2012-10-17"',
            "        Statement:",
            "          - Effect: Allow",
            "            Principal: {Service: pods.eks.amazonaws.com}",
            "            Action: [sts:AssumeRole, sts:TagSession]",
            "      Policies:",
            "        - PolicyName: cluster-autoscaler",
            "          PolicyDocument:",
            '            Version: "2012-10-17"',
            "            Statement:",
            "              - Effect: Allow",
            "                Action:",
            "                  - autoscaling:DescribeAutoScalingGroups",
            "                  - autoscaling:DescribeAutoScalingInstances",
            "                  - autoscaling:DescribeLaunchConfigurations",
            "                  - autoscaling:DescribeScalingActivities",
            "                  - autoscaling:DescribeTags",
            "                  - ec2:DescribeImages",
            "                  - ec2:DescribeInstanceTypes",
            "                  - ec2:DescribeLaunchTemplateVersions",
            "                  - ec2:GetInstanceTypesFromInstanceRequirements",
            "                  - eks:DescribeNodegroup",
            '                Resource: "*"  # these reads have no resource to scope to',
            "              - Effect: Allow",
            "                Action:",
            "                  - autoscaling:SetDesiredCapacity",
            "                  - autoscaling:TerminateInstanceInAutoScalingGroup",
            '                Resource: "*"',
            "                Condition:",
            "                  StringEquals:",
            "                    aws:ResourceTag/eks:cluster-name: !Ref Cluster",
            "  AutoscalerIdentity:",
            "    Type: AWS::EKS::PodIdentityAssociation",
            "    DependsOn: PodIdentityAgent",
            "    Properties:",
            "      ClusterName: !Ref Cluster",
            "      Namespace: kube-system",
            "      ServiceAccount: cluster-autoscaler",
            "      RoleArn: !GetAtt AutoscalerRole.Arn",
        ]

    out += ["", "Outputs:", "  ClusterName:", "    Value: !Ref Cluster", "  ClusterEndpoint:",
            "    Value: !GetAtt Cluster.Endpoint", "  NodeRoleArn:", "    Value: !GetAtt NodeRole.Arn"]
    if not auto:
        out += ["  NodeGroupName:", "    Value: !GetAtt NodeGroup.NodegroupName"]
    return "\n".join(out) + "\n"


def _nodepool(instance_type: str, max_nodes: int) -> str:
    cpu = (vcpus(instance_type) or 2) * max_nodes
    return "\n".join([
        f"# Generated by InfraPilot: where EKS Auto Mode puts your pods. It launches {instance_type}",
        f"# nodes as pods need them and removes empty ones, up to {cpu} vCPUs in total ({max_nodes} nodes).",
        "apiVersion: karpenter.sh/v1",
        "kind: NodePool",
        "metadata:",
        "  name: default",
        "spec:",
        "  template:",
        "    spec:",
        "      nodeClassRef:",
        "        group: eks.amazonaws.com",
        "        kind: NodeClass",
        "        name: default",
        "      requirements:",
        "        - key: node.kubernetes.io/instance-type",
        "          operator: In",
        f"          values: [{_scalar(instance_type)}]",
        "        - key: karpenter.sh/capacity-type",
        "          operator: In",
        "          values: [on-demand]",
        "  limits:",
        f'    cpu: "{cpu}"',
        "  disruption:",
        "    consolidationPolicy: WhenEmptyOrUnderutilized",
        "    consolidateAfter: 1m",
    ]) + "\n"


def _app() -> str:
    skip = {
        "CKV_K8S_43": "the image is pinned by tag; pin a digest once you use your own image",
    }
    annotations = [f"    checkov.io/skip{i}: {cid}={why}" for i, (cid, why) in enumerate(skip.items(), 1)]
    return "\n".join([
        "# Generated by InfraPilot: a sample web app that scales with CPU. Replace the image with yours.",
        "apiVersion: v1",
        "kind: Namespace",
        "metadata:",
        f"  name: {NAMESPACE}",
        "---",
        "apiVersion: apps/v1",
        "kind: Deployment",
        "metadata:",
        "  name: web",
        f"  namespace: {NAMESPACE}",
        "  annotations:",
        *annotations,
        "spec:",
        "  replicas: 1",
        "  selector:",
        "    matchLabels: {app: web}",
        "  template:",
        "    metadata:",
        "      labels: {app: web}",
        "    spec:",
        "      automountServiceAccountToken: false",
        "      securityContext:",
        "        runAsNonRoot: true",
        "        runAsUser: 10001  # a high UID, not one a node user might have; the image allows any UID",
        "        runAsGroup: 10001",
        "        seccompProfile: {type: RuntimeDefault}",
        "      containers:",
        "        - name: web",
        f"          image: {APP_IMAGE}",
        "          imagePullPolicy: Always",
        "          ports:",
        "            - containerPort: 8080",
        "          resources:",
        "            requests: {cpu: 100m, memory: 64Mi}  # the autoscaler compares usage with these",
        "            limits: {cpu: 500m, memory: 128Mi}",
        "          readinessProbe:",
        "            httpGet: {path: /, port: 8080}",
        "          livenessProbe:",
        "            httpGet: {path: /, port: 8080}",
        "          securityContext:",
        "            allowPrivilegeEscalation: false",
        "            readOnlyRootFilesystem: true",
        "            capabilities: {drop: [ALL]}",
        "          volumeMounts:  # nginx writes its cache and pid file here",
        "            - {name: tmp, mountPath: /tmp}",
        "      volumes:",
        "        - {name: tmp, emptyDir: {}}",
        "---",
        "# Inside the cluster only (no load balancer, about $16/month). Try it with:",
        f"#   kubectl port-forward -n {NAMESPACE} service/web 8080:80",
        "apiVersion: v1",
        "kind: Service",
        "metadata:",
        "  name: web",
        f"  namespace: {NAMESPACE}",
        "spec:",
        "  selector: {app: web}",
        "  ports:",
        "    - {port: 80, targetPort: 8080}",
        "---",
        "# Only traffic to the app's port is let in (enforced when network policies are turned on).",
        "apiVersion: networking.k8s.io/v1",
        "kind: NetworkPolicy",
        "metadata:",
        "  name: web",
        f"  namespace: {NAMESPACE}",
        "spec:",
        "  podSelector:",
        "    matchLabels: {app: web}",
        "  policyTypes: [Ingress]",
        "  ingress:",
        "    - ports:",
        "        - {port: 8080, protocol: TCP}",
        "---",
        "# Adds pods when average CPU passes 70% of the request, up to 5.",
        "apiVersion: autoscaling/v2",
        "kind: HorizontalPodAutoscaler",
        "metadata:",
        "  name: web",
        f"  namespace: {NAMESPACE}",
        "spec:",
        "  scaleTargetRef: {apiVersion: apps/v1, kind: Deployment, name: web}",
        "  minReplicas: 1",
        "  maxReplicas: 5",
        "  metrics:",
        "    - type: Resource",
        "      resource:",
        "        name: cpu",
        "        target: {type: Utilization, averageUtilization: 70}",
    ]) + "\n"


def _version(params: dict, versions: dict, notes: list[str]) -> str:
    supported = ((versions.get("amazon-eks") or {}).get("extra") or {}).get("supported_cycles") or []
    wanted = str(params.get("k8s_version") or "").strip().removeprefix("v")
    if wanted and (not supported or wanted in supported):
        return wanted
    newest = supported[0] if supported else FALLBACK_VERSION
    if wanted:
        notes.append(f"EKS doesn't support Kubernetes {wanted} now, so I used {newest}.")
    return newest


def generate(params: dict, versions: dict | None = None) -> Plan | None:
    v = versions or {}
    if params.get("cost_ack") is not None and not _is_yes(params.get("cost_ack")):
        return None  # the user said no to an hourly bill; the dialog already stopped
    notes: list[str] = []
    auto = (params.get("autoscaler") or "karpenter") != "cluster_autoscaler"

    name = str(params.get("cluster_name") or "infrapilot-demo").strip()
    if not NAME.fullmatch(name):
        notes.append(f"`{name}` isn't a valid cluster name (letters, digits and dashes), so I used infrapilot-demo.")
        name = "infrapilot-demo"
    instance_type = str(params.get("node_instance_type") or "t3.medium").strip().lower()
    if not INSTANCE.fullmatch(instance_type) or instance_type.split(".")[1] in ("nano", "micro", "small"):
        notes.append(f"`{instance_type}` isn't an instance type a cluster can use, so I used t3.medium.")
        instance_type = "t3.medium"
    try:
        max_nodes = max(1, min(20, int(params.get("max_nodes") or 3)))
    except (TypeError, ValueError):
        max_nodes = 3
    region = str(params.get("region") or "us-east-1").strip()
    if not re.fullmatch(r"[a-z]{2}(-gov)?-[a-z]+-\d", region):
        notes.append(f"`{region}` isn't an AWS region name, so I used us-east-1.")
        region = "us-east-1"
    version = _version(params, v, notes)

    files = [PlanFile(path=TEMPLATE_PATH, content=_template(auto, version, instance_type, max_nodes, name))]
    if auto:
        files.append(PlanFile(path=NODEPOOL_PATH, content=_nodepool(instance_type, max_nodes)))
    files.append(PlanFile(path=APP_PATH, content=_app()))

    setup = [
        f"Create the stack (about 15 minutes): `aws cloudformation deploy --template-file {TEMPLATE_PATH} "
        f"--stack-name {STACK} --region {region} --capabilities CAPABILITY_IAM --parameter-overrides "
        "AdminCidr=<your IP>/32`. Find your IP with `curl -s https://checkip.amazonaws.com`.",
        f"Connect kubectl: `aws eks update-kubeconfig --region {region} --name {name}`.",
    ]
    if auto:
        setup.append(f"Add the node pool, then the app: `kubectl apply -f {NODEPOOL_PATH} -f {APP_PATH}`.")
    else:
        setup += [
            "Install the Cluster Autoscaler with Helm: `helm repo add autoscaler https://kubernetes.github.io/autoscaler "
            f"&& helm install cluster-autoscaler autoscaler/cluster-autoscaler -n kube-system --set "
            f"autoDiscovery.clusterName={name} --set awsRegion={region} --set rbac.serviceAccount.name=cluster-autoscaler`. "
            "The stack already gave that service account its AWS permissions.",
            f"Add the app: `kubectl apply -f {APP_PATH}`.",
        ]
    setup.append(f"Try it: `kubectl port-forward -n {NAMESPACE} service/web 8080:80`, then open http://localhost:8080.")
    setup.append(f"Delete everything when you're done: `aws cloudformation delete-stack --stack-name {STACK} "
                 f"--region {region}` (delete the app first with `kubectl delete -f {APP_PATH}`).")

    if auto:
        notes.append("Karpenter runs inside EKS Auto Mode, so there's nothing to install or upgrade. "
                     f"It starts {instance_type} nodes when pods don't fit and removes empty ones.")
    else:
        notes.append(f"The node group runs 1 to {max_nodes} {instance_type} nodes; the Cluster Autoscaler adds "
                     "a node when pods can't be scheduled and removes idle ones after about 10 minutes.")
    notes.append("The app scales from 1 to 5 pods on CPU (Horizontal Pod Autoscaler); more pods can then need "
                 "more nodes, which is where node autoscaling comes in.")
    notes.append("The Kubernetes API only accepts connections from `AdminCidr`. Whoever creates the stack is "
                 "the cluster admin; add teammates with EKS access entries.")

    plan = Plan(
        intent="eks_cluster", params=params, files=files,
        summary=_summary(auto, instance_type, max_nodes, version),
        setup=setup, notes=notes,
        citations=DOCS + (AUTO_DOCS if auto else CA_DOCS),
        estimated_cost_note=_cost(auto, instance_type, max_nodes),
    )
    plan.validations = validate.run(files)
    return plan


def _summary(auto: bool, instance_type: str, max_nodes: int, version: str) -> str:
    how = ("EKS Auto Mode (Karpenter run by AWS) with a NodePool (`" + NODEPOOL_PATH + "`)" if auto
           else "a managed node group and the Cluster Autoscaler")
    return (f"A CloudFormation template (`{TEMPLATE_PATH}`) for an EKS cluster on Kubernetes {version} in its own "
            f"VPC, scaling {instance_type} nodes from 1 to {max_nodes} with {how}. Plus a sample app "
            f"(`{APP_PATH}`): a Deployment, a Service and a Horizontal Pod Autoscaler.")


def _cost(auto: bool, instance_type: str, max_nodes: int) -> str:
    fee = " (plus the EKS Auto Mode fee, about 12% of the instance price)" if auto else ""
    total = ""
    if instance_type == "t3.medium":  # $0.0416/hour on demand in us-east-1
        per_hour = 0.10 + max_nodes * (0.0416 * (1.12 if auto else 1) + 0.005)
        total = f" With {max_nodes} t3.medium nodes running, about ${per_hour:.2f}/hour."
    return (f"About $0.10/hour for the cluster (~$73/month) while it exists, plus each {instance_type} node{fee} "
            f"and $0.005/hour for its public IPv4 address.{total} It starts with one node. Delete the stack "
            "after testing to stop paying.")
