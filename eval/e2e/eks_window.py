"""EKS test window (plan step 7.5): deploy InfraPilot's EKS plan for real, check it, then delete it.

EKS is paid while it exists (about $0.20/hour with two t3.medium nodes), so it's only tried in a short,
scheduled window, by the team, with the team's AWS profile. Everything is deleted by WINDOW_MIN
minutes after the start, even when a check fails. A run takes about 25 minutes and costs about $0.10.

    cd data_collection && .venv/bin/python ../eval/e2e/eks_window.py

It checks, in order: the stack is created, kubectl connects, the node pool and sample app start, the app
answers over a port-forward, the Horizontal Pod Autoscaler reads CPU, and load makes it add pods. Then
it deletes the app, the node pool and the stack, and checks that no instance is left. Results go to
eks-window-<date>.json next to this file. Needs kubectl and the AWS CLI.

First run (2026-12-04, Auto Mode): stack in 12 minutes, app answered, the HPA had no CPU numbers
(Auto Mode has no metrics-server; the generator now adds it), scaled to 2 pods once it was added,
everything deleted in 25 minutes.
"""
import argparse, json, os, subprocess, sys, tempfile, time, urllib.request
from datetime import date
from pathlib import Path

from infrapilot_assistant.dialog import _resolved
from infrapilot_assistant.generators import generate
from infrapilot_assistant.intents import INTENTS
from infrapilot_rag.versions import VersionRegistry

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("--profile", default="infrapilot")
args = ap.parse_args()

WINDOW_MIN, STACK, REGION = 90, "infrapilot-eks-window", "us-east-1"
D = tempfile.mkdtemp(prefix="eks-window-")
ENV = {**os.environ, "AWS_PROFILE": args.profile, "AWS_REGION": REGION, "KUBECONFIG": os.path.join(D, "kubeconfig")}
T0 = time.time()
results = {}

def log(*a):
    print(time.strftime("%H:%M:%S"), f"[{(time.time()-T0)/60:4.1f}m]", *a, flush=True)

def sh(cmd, check=True, timeout=600):
    r = subprocess.run(cmd, shell=True, env=ENV, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{cmd}\n{r.stdout}\n{r.stderr}")
    return r.stdout.strip()

def left():
    return WINDOW_MIN * 60 - (time.time() - T0)

def wait(desc, fn, every=20, limit=1800):
    end = time.time() + min(limit, left() - 1200)  # keep 20 minutes for the teardown
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(every)
    raise TimeoutError(desc)

# 1. The plan (the same generator the chat uses) -----------------------------------
facts = VersionRegistry().facts
# EKS Auto Mode (Karpenter run by AWS). The Cluster Autoscaler plan also needs its Helm install step,
# which this script doesn't run yet.
params = _resolved(INTENTS["eks_cluster"], {"cost_ack": True, "autoscaler": "karpenter",
                                            "node_instance_type": "t3.medium", "max_nodes": 2}, facts)
plan = generate("eks_cluster", params, facts)
assert plan and plan.valid, plan and plan.validations
for f in plan.files:
    p = os.path.join(D, f.path); os.makedirs(os.path.dirname(p), exist_ok=True); open(p, "w").write(f.content)
log("files:", [f.path for f in plan.files])
cluster = None
ip = urllib.request.urlopen("https://checkip.amazonaws.com", timeout=10).read().decode().strip()

try:
    # 2. The cluster ---------------------------------------------------------------------------
    log("creating stack (about 15 minutes)")
    sh(f"aws cloudformation create-stack --stack-name {STACK} --template-body file://{D}/infra/eks-cluster.yaml "
       f"--capabilities CAPABILITY_IAM --parameters ParameterKey=AdminCidr,ParameterValue={ip}/32 "
       f"--tags Key=project,Value=infrapilot Key=lifecycle,Value=ephemeral")
    def created():
        s = sh(f"aws cloudformation describe-stacks --stack-name {STACK} --query 'Stacks[0].StackStatus' --output text")
        if s.endswith("FAILED") or "ROLLBACK" in s:
            raise RuntimeError("stack " + s + ": " + sh(f"aws cloudformation describe-stack-events --stack-name {STACK} --query \"StackEvents[?contains(ResourceStatus,'FAILED')].[LogicalResourceId,ResourceStatusReason]\" --output text"))
        return s == "CREATE_COMPLETE"
    wait("stack", created, 30, 2400)
    out = json.loads(sh(f"aws cloudformation describe-stacks --stack-name {STACK} --query 'Stacks[0].Outputs'"))
    cluster = {o["OutputKey"]: o["OutputValue"] for o in out}["ClusterName"]
    results["stack"] = f"CREATE_COMPLETE in {(time.time()-T0)/60:.0f} min"
    log("stack ready, cluster", cluster)
    sh(f"aws eks update-kubeconfig --name {cluster} --kubeconfig {ENV['KUBECONFIG']}")
    results["kubectl"] = sh("kubectl version -o json | python3 -c \"import json,sys;print(json.load(sys.stdin)['serverVersion']['gitVersion'])\"")
    log("connected, server", results["kubectl"])

    # 3. The node pool and the app -------------------------------------------------------------
    log(sh(f"kubectl apply -f {D}/k8s/nodepool.yaml -f {D}/k8s/app.yaml"))
    wait("deployment", lambda: sh("kubectl -n web rollout status deploy/web --timeout=10s", check=False).find("successfully") >= 0, 20, 900)
    results["nodes"] = sh("kubectl get nodes -o wide --no-headers | awk '{print $1, $2, $5}'")
    results["pods"] = sh("kubectl -n web get pods -o wide --no-headers | awk '{print $1, $2, $3, $7}'")
    log("app running\n", results["nodes"], "\n", results["pods"])

    pf = subprocess.Popen("kubectl -n web port-forward service/web 18080:80", shell=True, env=ENV,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(5)
    try:
        body = urllib.request.urlopen("http://127.0.0.1:18080", timeout=10).read().decode()
        results["http"] = "200: " + body[body.find("<title>"):body.find("</title>")+8]
    except Exception as e:
        results["http"] = f"failed: {e}"
    finally:
        pf.terminate()
    log("http:", results["http"])

    def hpa():
        o = sh("kubectl -n web get hpa web --no-headers", check=False)
        return o if o and "<unknown>" not in o else None
    try:
        results["hpa"] = wait("hpa metrics", hpa, 20, 240)
    except TimeoutError:
        results["hpa"] = "NO METRICS: " + sh("kubectl -n web get hpa web --no-headers", check=False)
        log(results["hpa"], "-> adding the metrics-server add-on to test the fix")
        sh(f"aws eks create-addon --cluster-name {cluster} --addon-name metrics-server")
        try:
            results["hpa_after_fix"] = wait("hpa metrics after add-on", hpa, 20, 600)
        except TimeoutError:
            results["hpa_after_fix"] = "still none: " + sh("kubectl -n web get hpa web --no-headers", check=False)
    log("hpa:", results.get("hpa"), results.get("hpa_after_fix", ""))

    # 4. Scale-out: load the app so the HPA adds pods and Karpenter (Auto Mode) adds a node -----
    if "NO METRICS" not in results["hpa"] or "still none" not in results.get("hpa_after_fix", "still none"):
        sh("kubectl -n web run load --image=public.ecr.aws/docker/library/busybox:1.37 --restart=Never "
           "--overrides='{\"spec\":{\"securityContext\":{\"runAsNonRoot\":true,\"runAsUser\":10001}}}' "
           "-- sh -c 'while true; do wget -q -O- http://web >/dev/null; done'", check=False)
        def scaled():
            n = sh("kubectl -n web get deploy web -o jsonpath='{.status.replicas}'", check=False)
            return n if n and int(n) > 1 else None
        try:
            results["scale_out"] = "replicas " + wait("scale out", scaled, 20, 420)
        except TimeoutError:
            results["scale_out"] = "no scale-out in 7 min: " + sh("kubectl -n web get hpa web --no-headers", check=False)
        results["nodes_after_load"] = sh("kubectl get nodes --no-headers | awk '{print $1, $2}'")
        log("scale:", results["scale_out"], "\n", results["nodes_after_load"])
except Exception as e:
    results["error"] = str(e)[:2000]
    log("ERROR", e)
finally:
    # 5. Teardown: the app first (Auto Mode then removes its nodes), then the stack -------------
    log("teardown")
    if cluster:
        sh(f"kubectl delete -f {D}/k8s/app.yaml --ignore-not-found --wait=true --timeout=300s", check=False)
        sh("kubectl -n web delete pod load --ignore-not-found", check=False)
        sh(f"kubectl delete -f {D}/k8s/nodepool.yaml --ignore-not-found --wait=true --timeout=300s", check=False)
        sh(f"aws eks delete-addon --cluster-name {cluster} --addon-name metrics-server", check=False)
    sh(f"aws cloudformation delete-stack --stack-name {STACK}", check=False)
    r = subprocess.run(f"aws cloudformation wait stack-delete-complete --stack-name {STACK}", shell=True, env=ENV,
                       capture_output=True, text=True, timeout=2400)
    results["teardown"] = "deleted" if r.returncode == 0 else "NOT DELETED: " + r.stderr[-500:]
    left_over = sh("aws ec2 describe-instances --filters Name=tag:eks:eks-cluster-name,Values=infrapilot-demo "
                   "Name=instance-state-name,Values=pending,running,stopping,stopped --query 'Reservations[].Instances[].InstanceId' --output text", check=False)
    results["leftover_instances"] = left_over or "none"
    results["minutes"] = round((time.time() - T0) / 60)
    log("RESULTS", json.dumps(results, indent=1))
    out = Path(__file__).with_name(f"eks-window-{date.today()}.json")
    out.write_text(json.dumps(results, indent=1))
