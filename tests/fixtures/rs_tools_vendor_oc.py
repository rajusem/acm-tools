"""A synthetic oc for the vendor-aware status tools (rs-status, rs-mode-switch,
cluster-diagnose, rs-collect-must-gather). Never contacts a cluster.

State lives in the JSON file named by RS_TOOLS_TEST_STATE:
  mch_version   the MultiClusterHub status.currentVersion
  mco           the MultiClusterObservability object, or null when there is none
  mcs           the ManagedCluster items
  mws           {namespace: [ManifestWork, ...]}
  fail          call names that fail: "mc_json" (the ManagedCluster list as
                JSON; names still list), "mc_list" (every ManagedCluster list)
                and "mw_list:<namespace>"
  raw           answers for other calls, looked up first: {prefix: answer}. The
                prefix is a call without its --context and --request-timeout
                flags, or "<context>: <call>" (the last --context flag, as in oc,
                else the current context); the answer is the text to print, or
                {"error": text} to fail with. A list holds the answers of the
                first calls; the calls after them get the normal answer
Every call is appended to state["calls"] as typed.
"""
import json
import os
from pathlib import Path
import re
import sys

RS_RULES = ("acm-rs-namespace-prometheus-rules", "acm-rs-virt-prometheus-rules",
            "acm-rs-workload-prometheus-rules", "acm-rs-pod-prometheus-rules")
MW_NAME = "addon-multicluster-observability-addon-deploy-0"


def cluster(name, labels=None, annotations=None, claims=None, deleting=False):
    """A ManagedCluster; the spec carries a client config the bundle must drop."""
    return {"apiVersion": "cluster.open-cluster-management.io/v1", "kind": "ManagedCluster",
            "metadata": {"name": name, "labels": labels or {}, "annotations": annotations or {},
                         **({"deletionTimestamp": "2026-12-24T00:00:00Z"} if deleting else {}),
                         "managedFields": [{"manager": "fixture"}]},
            "spec": {"hubAcceptsClient": True,
                     "managedClusterClientConfigs": [{"url": "https://api.fixture.invalid:6443",
                                                      "caBundle": "FIXTURE-CA-BUNDLE"}]},
            "status": {"clusterClaims": claims or []}}


def manifestwork(namespace, rules, name=MW_NAME):
    """An MCOA addon ManifestWork that renders the given RS rules.

    spec.manifestConfigs names every RS rule of the release whatever is rendered, as MCOA
    does, so a check that greps the whole object for "acm-rs" always matches. k8s-rules
    stands for the PrometheusRules MCOA ships to non-OpenShift clusters with metrics on.
    """
    manifests = [{"apiVersion": "apps/v1", "kind": "Deployment",
                  "metadata": {"name": "endpoint-monitoring-operator"}},
                 {"apiVersion": "monitoring.rhobs/v1", "kind": "PrometheusRule",
                  "metadata": {"name": "k8s-rules", "namespace": "open-cluster-management-agent-addon"}}]
    manifests += [{"apiVersion": "monitoring.coreos.com/v1", "kind": "PrometheusRule",
                   "metadata": {"name": rule, "namespace": "openshift-monitoring"}} for rule in rules]
    configs = [{"resourceIdentifier": {"group": "monitoring.coreos.com", "resource": "prometheusrules",
                                       "name": rule, "namespace": "openshift-monitoring"},
                "feedbackRules": [{"type": "JSONPaths", "jsonPaths": [{"name": "ruleName",
                                                                       "path": ".metadata.name"}]}]}
               for rule in RS_RULES]
    return {"apiVersion": "work.open-cluster-management.io/v1", "kind": "ManifestWork",
            "metadata": {"name": name, "namespace": namespace, "generation": 1},
            "spec": {"workload": {"manifests": manifests}, "manifestConfigs": configs},
            "status": {"conditions": [{"type": "Applied", "status": "True", "observedGeneration": 1}]}}


def mco(annotation="", enabled=True):
    """The MCO CR with both RS features on or off."""
    annotations = {"observability.open-cluster-management.io/right-sizing-capable": annotation} if annotation else {}
    analytics = {"namespaceRightSizingRecommendation": {"enabled": enabled},
                 "virtualizationRightSizingRecommendation": {"enabled": enabled}}
    return {"apiVersion": "observability.open-cluster-management.io/v1beta2",
            "kind": "MultiClusterObservability",
            "metadata": {"name": "observability", "annotations": annotations},
            "spec": {"capabilities": {"platform": {"analytics": analytics}}}}


def jsonpath(obj, expr):
    """The few jsonpath shapes the tools use on the MCO CR and the MCH."""
    if "annotations" in expr:
        return obj.get("metadata", {}).get("annotations", {}).get(
            "observability.open-cluster-management.io/right-sizing-capable", "")
    if "namespaceRightSizingRecommendation" in expr or "virtualizationRightSizingRecommendation" in expr:
        key = "namespace" if "namespaceRightSizing" in expr else "virtualization"
        value = obj["spec"]["capabilities"]["platform"]["analytics"][key + "RightSizingRecommendation"]["enabled"]
        return "true" if value else "false"
    return ""


def cell(obj, expr):
    """One cell of -o custom-columns: a plain path or the status of a condition."""
    condition = re.fullmatch(r'\.status\.conditions\[\?\(@\.type=="(\w+)"\)\]\.status', expr)
    if condition:
        value = next((c["status"] for c in obj["status"].get("conditions", []) if c["type"] == condition[1]), None)
    else:
        value = obj
        for key in expr.strip(".").split("."):
            value = value.get(key, {})
    return "<none>" if value in (None, {}) else str(value).lower() if isinstance(value, bool) else value


def main():
    path = Path(os.environ["RS_TOOLS_TEST_STATE"])
    state = json.loads(path.read_text())
    args = [a for a in sys.argv[1:] if not a.startswith(("--context=", "--request-timeout="))]
    state.setdefault("calls", []).append(" ".join(sys.argv[1:]))
    if args[:2] == ["config", "use-context"]:
        state["context"] = args[2]
    call = " ".join(args)
    flags = [a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--context=")]
    context = flags[-1] if flags else state.get("context")
    raw = state.get("raw", {})
    prefix = next((p for p in raw if (call.startswith(p) or f"{context}: {call}".startswith(p)) and raw[p] != []), None)
    answer = raw.get(prefix)
    if isinstance(answer, list):
        answer = answer.pop(0)
    path.write_text(json.dumps(state))
    output = args[args.index("-o") + 1] if "-o" in args else ""
    namespace = args[args.index("-n") + 1] if "-n" in args else ""
    fail = set(state.get("fail", []))
    name = args[2] if len(args) > 2 and not args[2].startswith("-") else ""

    def emit(value):
        print(value if isinstance(value, str) else json.dumps(value))

    def failed_read(error="Error from server: synthetic failure"):
        if args[0] == "get" and output == "json" and not name and "/" not in args[1]:
            emit({"apiVersion": "v1", "items": [], "kind": "List"})   # the real oc prints this, too
        print(error, file=sys.stderr)
        return 1

    if prefix is not None:
        if isinstance(answer, dict):
            return failed_read(answer["error"])
        print(answer)
        return 0

    if args[:2] == ["config", "current-context"]:
        emit("original-context")
    elif args[:2] == ["config", "use-context"]:
        return 0
    elif args[:1] == ["cluster-info"]:
        emit("Kubernetes control plane is running at https://fixture.invalid")
    elif args[:2] == ["get", "mch"]:
        emit("open-cluster-management" if "metadata.namespace" in output else state["mch_version"])
    elif args[:2] == ["get", "mco"]:
        if state["mco"] is None:
            if "--ignore-not-found" in args:
                return 0
            print('Error from server (NotFound): multiclusterobservabilities "observability" not found', file=sys.stderr)
            return 1
        emit(state["mco"] if output == "json" else "multiclusterobservability/observability" if output == "name"
             else jsonpath(state["mco"], output))
    elif args[:2] == ["get", "managedcluster"]:
        hub = {c["metadata"]["name"]: c["metadata"]["labels"].get("local-cluster") for c in state["mcs"]}
        names = list(hub)
        if "local-cluster!=true" in args:
            names = [n for n in names if hub[n] != "true"]
        elif "local-cluster!=" in output:   # the real jsonpath filter drops an item without the label, too
            names = [n for n in names if hub[n] not in (None, "true")]
        if "mc_list" in fail and not name:
            return failed_read()
        if name:
            match = [c for c in state["mcs"] if c["metadata"]["name"] == name]
            if not match:
                return 1
            emit(match[0])
        elif output == "json":
            if "mc_json" in fail:
                return failed_read()
            emit({"apiVersion": "v1", "kind": "List", "items": state["mcs"]})
        elif output == "name":
            emit("\n".join("managedcluster.cluster.open-cluster-management.io/" + n for n in names))
        elif output.startswith("custom-columns="):
            columns = [column.split(":", 1)[1] for column in output.split("=", 1)[1].split(",")]
            emit("\n".join("   ".join(cell(c, expr) for expr in columns)
                           for c in state["mcs"] if c["metadata"]["name"] in names))
        elif ".metadata.deletionTimestamp" in output:   # "<name> <time>" per line, no time when it is not being deleted
            emit("\n".join(c["metadata"]["name"] + " " + c["metadata"].get("deletionTimestamp", "")
                           for c in state["mcs"] if c["metadata"]["name"] in names))
        else:
            emit(" ".join(names))
    elif args[:2] == ["get", "manifestwork"] or args[1].startswith("manifestwork"):
        if "mw_list:" + namespace in fail:
            return failed_read()
        items = state["mws"].get(namespace, [])
        single = args[1].split("/", 1)[1] if "/" in args[1] else name
        if single:
            match = [w for w in items if w["metadata"]["name"] == single]
            if not match:
                return 1
            emit(match[0])
        elif output == "json":
            emit({"apiVersion": "v1", "kind": "List", "items": items})
        elif output == "name":
            emit("\n".join("manifestwork.work.open-cluster-management.io/" + w["metadata"]["name"] for w in items))
        else:
            emit("")
    elif output == "json":
        emit({"items": []} if not name else {})
    else:
        emit("")
    return 0


if __name__ == "__main__":
    sys.exit(main())
