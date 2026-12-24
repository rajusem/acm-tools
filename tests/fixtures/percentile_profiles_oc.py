"""Fake oc for percentile-profile tests. Never talks to a real cluster."""
import copy
import json
import os
from pathlib import Path
import re
import sys

DEFAULTS = ["Max OverAll", "P99", "P95"]
MEMORY = ["Max OverAll", "P99"]


def canonical(names):
    """Resolve fixture profiles independently of the Bash implementation."""
    if names is None or names == []:
        return DEFAULTS[:]
    if not isinstance(names, list):
        raise ValueError("not a list")
    result = []
    for name in names:
        if not isinstance(name, str):
            raise ValueError("not a string")
        name = name.strip()
        if name != "Max OverAll":
            if not re.fullmatch(r"[Pp][0-9]{1,2}", name) or not 1 <= int(name[1:]) <= 99:
                raise ValueError("invalid profile")
            name = f"P{int(name[1:])}"
        if name not in result:
            result.append(name)
    return result


def rule(kind, config):
    """Build namespace, VM, workload, or pod fixtures with independent resource lists."""
    if kind == "virt":
        prefix, group_prefix, scopes, metrics, rolling = (
            "acm_rs_vm", "acm-vm-right-sizing", ("namespace", "cluster"),
            ["request", "usage", "recommendation"], "rule")
    elif kind == "namespace":
        prefix, group_prefix, scopes, metrics, rolling = (
            "acm_rs", "acm-right-sizing", ("namespace", "cluster"),
            ["request", "usage", "recommendation", "request_hard"], "rule")
    elif kind in ("workload", "pod"):
        prefix, group_prefix, scopes, metrics, rolling = (
            "acm_rs", "acm-right-sizing", (kind,),
            ["request", "limit", "usage", "recommendation"], "rules")
    else:
        raise ValueError(kind)
    groups = []
    for scope in scopes:
        groups.append({"name": f"{group_prefix}-{scope}-5m.{rolling}", "interval": "10m",
                       "rules": [{"record": f"{prefix}:{scope}:cpu_usage:5m", "expr": "unchanged_input"}]})
        records = []
        for resource in ("cpu", "memory"):
            for profile in canonical(config.get(resource + "Aggregator")):
                for metric in metrics:
                    record = f"{prefix}:{scope}:{resource}_{metric}"
                    source = f"{prefix}:{scope}:{resource}_usage:5m" if metric == "recommendation" else record + ":5m"
                    expr = f"max_over_time({source}[1d])" if profile == "Max OverAll" else f"quantile_over_time({int(profile[1:]) / 100:g}, {source}[1d])"
                    if metric == "recommendation":
                        expr += f" * ({config.get('recommendationPercentage') or 110}/100)"
                    records.append({"record": record, "expr": expr, "labels": {"profile": profile, "aggregation": "1d"}})
        suffix = "rule" if scope == "cluster" else "rules"
        groups.append({"name": f"{group_prefix}-{scope}-1d.{suffix}", "interval": "15m", "rules": records})
    return {"kind": "PrometheusRule", "metadata": {"name": f"acm-rs-{kind}-prometheus-rules"}, "spec": {"groups": groups}}


def operator_shape(config):
    """Add the null struct fields MCOA's FormatYAML write-back emits."""
    shaped = copy.deepcopy(config)
    shaped["labelFilterCriteria"] = shaped.get("labelFilterCriteria")
    criteria = shaped.get("namespaceFilterCriteria")
    if not isinstance(criteria, dict):
        criteria = {}
    criteria.setdefault("inclusionCriteria", None)
    criteria.setdefault("exclusionCriteria", None)
    shaped["namespaceFilterCriteria"] = criteria
    return shaped


def fixture_state():
    """Create separate placements for each right-sizing ConfigMap plus an unrelated cluster."""
    cms = {}
    for kind in ("namespace", "virt", "workload", "pod"):
        config = {"recommendationPercentage": 137, "cpuAggregator": DEFAULTS[:], "memoryAggregator": MEMORY[:],
                  "namespaceFilterCriteria": {"exclusionCriteria": ["openshift.*"]}, "evaluationInterval": "10m"}
        name = f"rs-{kind}-config"
        placement = {"spec": {"predicates": [{"requiredClusterSelector": {"labelSelector": {"matchLabels": {"target": kind}}}}]}}
        cms[name] = {"kind": "ConfigMap", "metadata": {"name": name, "uid": "uid-" + kind}, "data": {
            "prometheusRuleConfig": json.dumps(config), "placementConfiguration": json.dumps(placement), "unrelated": "preserve me"}}
    return {"cms": cms, "original": copy.deepcopy(cms), "history": [], "mode": "normal", "writeback": {}}


def fixture_works(state):
    """Render only the expected rule per spoke; optionally simulate stale rendering."""
    cms = state["original"] if state["mode"] == "stale_after_patch" else state["cms"]
    items = []
    for kind in ("namespace", "virt", "workload", "pod", "unrelated"):
        manifests = [] if kind == "unrelated" else [rule(kind, json.loads(cms[f"rs-{kind}-config"]["data"]["prometheusRuleConfig"]))]
        items.append({"metadata": {"name": "addon-multicluster-observability-addon-deploy-0", "namespace": kind + "-spoke"},
                      "spec": {"workload": {"manifests": manifests}}})
    if state.get("rolling_dirty"):
        for item in items:
            for manifest in item["spec"]["workload"]["manifests"]:
                for group in manifest["spec"]["groups"]:
                    if "-5m." in group["name"]:
                        group["interval"] = "99m"
    return {"items": items}


def current_context(new=None, file=0):
    """Read or set the current context as oc does: the first file of $KUBECONFIG that names one decides,
    and a change goes to the first file. The context must be in one of the files."""
    paths = (os.environ.get("KUBECONFIG") or str(Path.home() / ".kube/config")).split(os.pathsep)
    files = [Path(name) for name in paths if Path(name).is_file()]
    configs = [json.loads(name.read_text()) for name in files]
    if new is not None:
        if not any(new in config.get("contexts", []) for config in configs):
            sys.exit(f'error: no context exists with the name: "{new}"')
        files[file].write_text(json.dumps(dict(configs[file], **{"current-context": new})))
        return new
    return next((config["current-context"] for config in configs if config.get("current-context")), "")


def mock_cli():
    """Handle a synthetic oc invocation; never invoke a real cluster client."""
    path = Path(os.environ["PROFILE_TEST_STATE"])
    state = json.loads(path.read_text())
    args = [arg for arg in sys.argv[1:] if not arg.startswith(("--context=", "--request-timeout="))]
    output = args[args.index("-o") + 1] if "-o" in args else ""
    contexts = [arg.partition("=")[2] for arg in sys.argv[1:] if arg.startswith("--context=")]
    context = ([current_context()] + contexts)[-1]   # the last flag counts, as in oc
    if args[0] == "cluster-info" and context == "dead-spoke":
        sys.exit("The connection to the server fixture.invalid was refused")
    if args[0] not in ("config", "cluster-info") and context != os.environ["HUB_CONTEXT"]:
        sys.exit("Error from server (NotFound): this is not the hub")

    def save():
        """Persist the synthetic cluster so the next oc invocation sees it."""
        path.write_text(json.dumps(state))

    def emit(value):
        """Write CLI fixture output using the requested serialization."""
        print(value if isinstance(value, str) else json.dumps(value))

    def apply_writeback(name):
        """Return the operator write-back on the get after a rejected patch."""
        pending = state.get("writeback", {}).pop(name, None)
        if pending is None:
            return
        state["cms"][name]["data"]["prometheusRuleConfig"] = pending
        save()

    if args[:2] == ["config", "current-context"]:
        emit(current_context())
    elif args[:2] == ["config", "use-context"]:
        current_context(args[2])
    elif args[:1] == ["cluster-info"]:
        emit("Kubernetes control plane is running at https://fixture.invalid")
    elif args[:2] == ["get", "mch"] and state["mode"] == "mch_fails":
        sys.exit("Error from server (Forbidden): the MultiClusterHub cannot be read")
    elif args[:2] == ["get", "mch"]:
        emit("open-cluster-management" if "metadata.namespace" in output else "5.0.0")
    elif args[:2] == ["get", "mco"]:
        value = {"spec": {"capabilities": {"platform": {"analytics": {
            "namespaceRightSizingRecommendation": {"enabled": True},
            "virtualizationRightSizingRecommendation": {"enabled": True},
            "workloadRightSizingRecommendation": {"enabled": True},
            "podRightSizingRecommendation": {"enabled": True}}}}}}
        emit(value if output == "json" else "true")
    elif args[:2] == ["get", "managedcluster"]:
        kinds = ("namespace", "virt", "workload", "pod", "unrelated")
        if output == "json":
            items = [{"metadata": {"name": kind + "-spoke", "labels": {"vendor": "OpenShift", "target": kind}}}
                     for kind in kinds]
            items.append({"metadata": {"name": "noaddon-spoke", "labels": {"vendor": "OpenShift", "target": "namespace"}}})
            emit({"items": items})
        else:
            emit("namespace-spoke virt-spoke workload-spoke pod-spoke unrelated-spoke noaddon-spoke")
    elif args[:2] == ["get", "managedclusteraddon"]:
        emit({"items": [{"metadata": {"name": "multicluster-observability-addon", "namespace": kind + "-spoke"}}
                        for kind in ("namespace", "virt", "workload", "pod", "unrelated")]})
    elif args[:2] == ["get", "manifestwork"]:
        emit(fixture_works(state))
    elif args[:2] == ["get", "configmap"]:
        if len(args) < 3 or args[2].startswith("-"):
            emit({"items": list(state["cms"].values())} if output == "json" else "")
        elif args[2] not in state["cms"]:
            sys.exit(1)
        else:
            apply_writeback(args[2])
            emit(state["cms"][args[2]])
    elif args[:2] == ["patch", "configmap"]:
        cm = args[2]
        operations = json.loads(args[args.index("-p") + 1])
        if operations[0]["value"] != state["cms"][cm]["metadata"]["uid"]:
            print("UID test failed", file=sys.stderr)
            sys.exit(1)
        blob = operations[1]["value"]
        config = json.loads(blob)
        old = json.loads(state["cms"][cm]["data"]["prometheusRuleConfig"])
        rejected = False
        for field in ("cpuAggregator", "memoryAggregator"):
            try:
                canonical(config.get(field))
            except ValueError:
                rejected = True
                config[field] = old.get(field, DEFAULTS[:])
        state["history"].append({"cm": cm, "invalid": rejected})
        if state["mode"] == "context_moves":   # another terminal does this, in the user's own file
            current_context("spoke", file=-1)
        if state["mode"] == "reject_invalid_patch" and rejected:
            save()
            print("Forbidden: synthetic rejected patch", file=sys.stderr)
            sys.exit(1)
        if state["mode"] == "change_filter":
            config["namespaceFilterCriteria"] = {"exclusionCriteria": ["changed.*"]}
            blob = json.dumps(config)
        if state["mode"] == "drop_data_key":
            state["cms"][cm]["data"].pop("unrelated", None)
        if state["mode"] == "mutate_rolling":
            state["rolling_dirty"] = True
        if rejected:
            state["cms"][cm]["data"]["prometheusRuleConfig"] = blob
            state.setdefault("writeback", {})[cm] = json.dumps(operator_shape(config))
        else:
            state["cms"][cm]["data"]["prometheusRuleConfig"] = blob
        save()
    elif args[:2] == ["get", "addondeploymentconfig"]:
        emit({"spec": {"customizedVariables": []}})
    elif output == "json":
        emit({"items": []})
    else:
        emit("")


if __name__ == "__main__":
    mock_cli()
