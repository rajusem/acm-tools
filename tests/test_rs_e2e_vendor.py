"""Offline regression coverage for the rs-e2e phase 9f helpers and the UIPlugin ACM check.

The helpers run as real Bash, extracted from bin/rs-e2e, against a fake
$KUBE_CLI shell function that serves JSON fixtures and records every call.
PhaseTests also run the whole of phase_9f against a simulated MCOA that
re-renders the ManifestWork when the ManagedCluster labels change, as the
ACM 5.0 MCOA does.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "bin/rs-e2e").read_text()

# Helpers under test, in dependency order.
FUNCTIONS = [
    "expand_phase_ranges", "apply_release_phase_defaults", "wait_until",
    "get_current_mode", "ensure_mode",
    "mc_openshift_names", "mc_is_openshift", "mcoa_mw_json", "mcoa_mw_vendor_summary",
    "mcoa_mw_rule_count", "mcoa_mw_rule_count_is", "mcoa_mw_nonocp_rendered", "mcoa_mw_rules_settled",
    "mcoa_mw_applied_current", "mcoa_mw_feedback_names", "mcoa_mw_feedback_line",
    "mcoa_mw_feedback_has", "mcoa_mw_feedback_lacks",
    "mcoa_mca_available", "mcoa_mca_is_available", "mcoa_mca_stably_available", "mcoa_mca_message",
    "mcoa_adc_flag", "summary_count", "assert_count_dropped", "assert_summary_dropped",
    "count_mw_prometheusrules", "mw_prometheusrules_settled",
    "verify_all_rs_resources_exist", "verify_all_rs_resources_deleted",
    "vendor_override_leftover", "vendor_override_patch", "set_vendor_override",
    "lift_vendor_override", "lift_leftover_vendor_overrides", "restore_vendor_override",
    "uiplugin_crd_read", "uiplugin_read", "uiplugin_acm_settled",
    "uiplugin_acm_fail", "verify_uiplugin_acm_config", "verify_perses_dashboards",
    "assert_bind_unproxied", "pick_vendor_spoke", "phase_9f",
    "vendor_not_covered", "lift_vendor_override_or_stop",
    "format_duration", "record_result", "phase_selected", "run_phase",
]

# A fake kubectl. Fixtures live in $FAKE:
#   mc.json      one ManagedCluster, served for every managedcluster read, or
#   mcs.json     a ManagedCluster list, served by name, by -l label and whole;
#   mw.json      the ManifestWork list (mw_<namespace>.json wins when present);
#   mca_<ns>.json, adc.json, crd, uiplugin.json (uiplugin.<n>.json for the
#                n-th read, uiplugin.<n>.fail to fail it).
# A file named fail_<verb>_<kind> makes that call fail; fail_mc_list_json fails
# only the whole-list JSON read of ManagedClusters (names still list).
# In namespace <ns>: fail_mw_list_<ns> fails the ManifestWork list,
# fail_mw_get_<ns> fails the read of one ManifestWork, bad_mw_<ns> serves it as
# invalid JSON, and gone_mw_<ns> makes it NotFound (empty output and success
# under --ignore-not-found, as kubectl does).
# sticky_patch makes every ManagedCluster patch a silent no-op (the API accepts
# it, nothing changes); sticky_lift does that only to patches that remove the
# override annotation, and sticky_lift_once only to the first such patch.
FAKE_KUBE = r'''
MERGE_JQ='
def mp($p):
    if ($p | type) == "object" then
        reduce ($p | keys_unsorted[]) as $k ((if type == "object" then . else {} end);
            if $p[$k] == null then del(.[$k]) else .[$k] = (.[$k] | mp($p[$k])) end)
    else $p end;'
fake_kube() {
    local verb="$1" kind="$2"
    shift 2
    echo "$verb $kind $*" >> "$FAKE/calls"
    [[ -e "$FAKE/fail_${verb}_${kind%%.*}" ]] && return 1
    local name="" ns="" patch="" label="" names=false prev="" a
    if [[ $# -gt 0 && "$1" != -* ]]; then name="$1"; fi
    for a in "$@"; do
        case "$prev" in -n) ns="$a" ;; -p) patch="$a" ;; -l) label="$a" ;; esac
        if [[ "$a" == *'jsonpath={.items[*].metadata.name}'* ]]; then names=true; fi
        prev="$a"
    done
    local mw="$FAKE/mw.json"
    if [[ -n "$ns" && -e "$FAKE/mw_$ns.json" ]]; then mw="$FAKE/mw_$ns.json"; fi
    case "$verb $kind" in
        "get manifestwork.work.open-cluster-management.io/"*)
            [[ -e "$FAKE/fail_mw_get_$ns" ]] && return 1
            if [[ -e "$FAKE/bad_mw_$ns" ]]; then echo '{not json'; return 0; fi
            if [[ ! -e "$FAKE/gone_mw_$ns" ]] &&
                    jq -e --arg n "${kind#*/}" '.items[] | select(.metadata.name == $n)' "$mw"; then
                return 0
            fi
            [[ " $* " == *" --ignore-not-found "* ]] ;;
        "get manifestwork")
            [[ -e "$FAKE/fail_mw_list_$ns" ]] && return 1
            if [[ " $* " == *" -o name "* ]]; then
                jq -r '.items[] | "manifestwork.work.open-cluster-management.io/" + .metadata.name' "$mw"
            else
                cat "$mw"
            fi ;;
        "get managedcluster")
            if [[ -z "$name" && "$names" != true && -e "$FAKE/fail_mc_list_json" ]]; then return 1; fi
            if [[ ! -e "$FAKE/mcs.json" ]]; then cat "$FAKE/mc.json"; return 0; fi
            if [[ -n "$name" ]]; then
                jq -e --arg n "$name" '.items[] | select(.metadata.name == $n)' "$FAKE/mcs.json" || return 1
            elif [[ "$names" == true ]]; then
                jq -r --arg l "$label" '[.items[] | select($l == "" or ((.metadata.labels // {}) | has($l))) |
                    .metadata.name] | join(" ")' "$FAKE/mcs.json"
            else
                jq --arg l "$label" '{items: [.items[] |
                    select($l == "" or ((.metadata.labels // {}) | has($l)))]}' "$FAKE/mcs.json"
            fi ;;
        "patch managedcluster")
            [[ -e "$FAKE/sticky_patch" ]] && return 0
            if [[ -e "$FAKE/sticky_lift" || -e "$FAKE/sticky_lift_once" ]] &&
                    jq -e '.metadata.annotations | has("mcoa-override-vendor") and
                    .["mcoa-override-vendor"] == null' <<< "$patch" >/dev/null; then
                rm -f "$FAKE/sticky_lift_once"
                return 0
            fi
            if [[ -e "$FAKE/mcs.json" ]]; then
                jq --arg n "$name" --argjson p "$patch" "$MERGE_JQ"'
                    .items |= map(if .metadata.name == $n then mp($p) else . end)' \
                    "$FAKE/mcs.json" > "$FAKE/mc.tmp"
                mv "$FAKE/mc.tmp" "$FAKE/mcs.json"
            else
                jq --argjson p "$patch" "$MERGE_JQ"'mp($p)' "$FAKE/mc.json" > "$FAKE/mc.tmp"
                mv "$FAKE/mc.tmp" "$FAKE/mc.json"
            fi ;;
        "get managedclusteraddon")
            if [[ -e "$FAKE/mca_$ns.json" ]]; then cat "$FAKE/mca_$ns.json"
            elif [[ " $* " != *" --ignore-not-found "* ]]; then return 1
            fi ;;
        "get addondeploymentconfig") [[ -e "$FAKE/adc.json" ]] || return 1; cat "$FAKE/adc.json" ;;
        "get crd") [[ -e "$FAKE/crd" ]] && echo "customresourcedefinition/$name"; return 0 ;;
        "get uiplugin")
            local n=1
            if [[ -e "$FAKE/uip_n" ]]; then n=$(( $(cat "$FAKE/uip_n") + 1 )); fi
            echo "$n" > "$FAKE/uip_n"
            [[ -e "$FAKE/uiplugin.$n.fail" ]] && return 1
            if [[ -e "$FAKE/uiplugin.$n.json" ]]; then cat "$FAKE/uiplugin.$n.json"
            elif [[ -e "$FAKE/uiplugin.json" ]]; then cat "$FAKE/uiplugin.json"
            fi
            return 0 ;;
        *) return 1 ;;
    esac
}
KUBE_CLI=fake_kube
'''

# A simulated ACM 5.0 MCOA for phase_9f: a ManagedCluster patch that changes
# any label re-renders the ManifestWork of "spoke" from mw_ocp.json or
# mw_nonocp.json, by the override annotation, and bumps its generation. The
# addon condition follows from mca_<mode>.json when that file exists. With a
# file recover_after holding N, an OpenShift re-render instead drops the addon
# to Unknown/NoProbeResult for N simulated seconds, as the work agent does
# while it recreates the OpenShift-only resources.
SIM = r'''
render_now() {
    local mode=ocp gen
    if jq -e '.items[] | select(.metadata.name == "spoke") |
              ((.metadata.annotations // {})["mcoa-override-vendor"] // "") |
              . != "" and . != "OpenShift"' "$FAKE/mcs.json" >/dev/null; then
        mode=nonocp
    fi
    gen=$(( $(cat "$FAKE/gen") + 1 ))
    echo "$gen" > "$FAKE/gen"
    jq --argjson g "$gen" '.items[0].metadata.generation = $g |
        .items[0].status.conditions[0].observedGeneration = $g' "$FAKE/mw_$mode.json" > "$FAKE/mw.json"
    if [[ "$mode" == ocp && -e "$FAKE/recover_after" ]]; then
        echo '{"status":{"conditions":[{"type":"Available","status":"Unknown","reason":"NoProbeResult"}]}}' \
            > "$FAKE/mca_spoke.json"
        echo $(( SECONDS + $(cat "$FAKE/recover_after") )) > "$FAKE/recover_at"
    elif [[ -e "$FAKE/mca_$mode.json" ]]; then
        cp "$FAKE/mca_$mode.json" "$FAKE/mca_spoke.json"
    fi
    echo "render $mode" >> "$FAKE/calls"
}
sim_kube() {
    if [[ "$1 $2" != "patch managedcluster" ]]; then
        fake_kube "$@"
        return
    fi
    local before after
    before=$(jq -c '[.items[].metadata.labels]' "$FAKE/mcs.json")
    fake_kube "$@" || return
    after=$(jq -c '[.items[].metadata.labels]' "$FAKE/mcs.json")
    if [[ "$before" != "$after" ]]; then render_now; fi
}
KUBE_CLI=sim_kube
sleep() {
    SECONDS=$((SECONDS + ${1%.*}))
    if [[ -e "$FAKE/recover_at" ]] && (( SECONDS >= $(cat "$FAKE/recover_at") )); then
        cp "$FAKE/mca_ocp.json" "$FAKE/mca_spoke.json"
        rm -f "$FAKE/recover_at"
    fi
}
ensure_mco_installed() { return 0; }
capture_rs_feature_state() { return 0; }
patch_rs_features() { echo "patch_rs_features $*" >> "$FAKE/calls"; return 0; }
'''


def extract(name):
    """Return one top-level shell definition from bin/rs-e2e: a function or a variable."""
    one_line = re.search(r"^" + name + r"\(\) \{.*\}$", SOURCE, re.M)
    if one_line:
        return one_line.group()
    block = re.search(r"^" + name + r"\(\) \{\n.*?^\}", SOURCE, re.M | re.S)
    if block:
        return block.group()
    raise AssertionError("function not found in bin/rs-e2e: " + name)


def constants():
    """The top-level assignments the helpers read."""
    out = [re.search(r"^MCOA_VENDOR_JQ='.*?^'\n", SOURCE, re.M | re.S).group()]
    for name in ("MCOA_VENDOR_OVERRIDE_ANNOTATION", "VENDOR_TRIGGER_LABEL", "MCOA_RULES_LAST",
                 "MCOA_RULES_SINCE", "VENDOR_LIFTED", "MCA_AVAILABLE_SINCE", "UIPLUGIN_CRD_NAME", "UIPLUGIN_JSON", "E2E_VENDOR_OVERRIDE_CLUSTER",
                 "VENDOR_PICK_NAME", "VENDOR_PICK_IS_HUB", "VENDOR_PICK_REASON",
                 "E2E_STOP_REASON", "VENDOR_NOT_COVERED", "SELECTED_PHASES", "PHASE_FAIL_REASON",
                 "PHASE_SKIP_REASON", "PHASE_PASS_NOTE", "MW_PR_COUNT", "MW_PR_ERRORS", "MW_PR_MISSING",
                 "RESULT_IDS", "RESULT_NAMES", "RESULT_STATUSES", "RESULT_NOTES", "RESULT_DURATIONS",
                 "TOTAL_PASS", "TOTAL_FAIL", "TOTAL_SKIP"):
        out.append(re.search(r"^" + name + r"=.*$", SOURCE, re.M).group())
    return "\n".join(out) + "\n"


def deployment(name, containers, volumes=()):
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name},
            "spec": {"template": {"spec": {"containers": containers,
                                           "volumes": [{"name": v} for v in volumes]}}}}


def service(name, secret=None):
    """A Service; with secret, the service-CA annotation that mints it."""
    annotations = {"service.beta.openshift.io/serving-cert-secret-name": secret} if secret else {}
    return {"apiVersion": "v1", "kind": "Service", "metadata": {"name": name, "annotations": annotations}}


def emo(proxied):
    """The endpoint-monitoring-operator Deployment, behind kube-rbac-proxy or not."""
    bind = "127.0.0.1:8080" if proxied else "0.0.0.0:8080"
    containers = [{"name": "endpoint-monitoring-operator", "args": ["--metrics-bind-address=" + bind]}]
    if proxied:
        containers.append({"name": "kube-rbac-proxy", "args": ["--secure-listen-address=0.0.0.0:8443"]})
    return deployment("endpoint-monitoring-operator", containers, ["kube-rbac-proxy-tls"] if proxied else ())


def other_workloads():
    """MCOA workloads outside endpoint-monitoring-operator that keep a proxy and
    a service-CA annotation on every vendor; none of them may be counted."""
    return [deployment("prometheus-operator", [{"name": "prometheus-operator"}, {"name": "kube-rbac-proxy"}],
                       ["kube-rbac-proxy-tls"]),
            service("prometheus-operator", "prometheus-operator-tls"),
            service("platform-metrics-collector", "platform-metrics-collector-tls")]


# The OpenShift-only endpoint-monitoring-operator metrics pieces, named as the
# MCOA release-5.0 chart renders them.
EMO_METRICS = [
    service("endpoint-monitoring-operator-metrics", "endpoint-monitoring-operator-tls"),
    {"apiVersion": "monitoring.coreos.com/v1", "kind": "ServiceMonitor",
     "metadata": {"name": "endpoint-monitoring-operator-metrics"}},
    {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole",
     "metadata": {"name": "acm-endpoint-monitoring-operator-metrics"}},
    {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRoleBinding",
     "metadata": {"name": "acm-endpoint-monitoring-operator-metrics"}},
]

RS_RULES = [{"apiVersion": "monitoring.coreos.com/v1", "kind": "PrometheusRule", "metadata": {"name": n}}
            for n in ("acm-rs-namespace-prometheus-rules", "acm-rs-virt-prometheus-rules")]

# What MCOA ships to an OpenShift spoke with incident detection on: the
# UIPlugin always, the COO Subscription only when no COO was installed outside
# MCOA.
UIPLUGIN = {"apiVersion": "observability.openshift.io/v1alpha1", "kind": "UIPlugin",
            "metadata": {"name": "monitoring"}}
COO_SUBSCRIPTION = {"apiVersion": "operators.coreos.com/v1alpha1", "kind": "Subscription",
                    "metadata": {"name": "cluster-observability-operator"}}


def render(openshift, unfixed=False, rhobs=False, coo=False, uiplugin=False):
    """MCOA addon manifests for one vendor.

    unfixed: a non-OpenShift render from a build without fa068b19 (metrics
      collection off), which keeps every OpenShift-only EMO piece.
    rhobs: the ACM 5.1 non-OpenShift render with metrics collection on, which
      adds a monitoring.rhobs ServiceMonitor and an unannotated metrics Service.
    coo: incident detection with the COO install MCOA makes (Subscription and
      UIPlugin); uiplugin: incident detection with an external COO (UIPlugin
      only). Both are rendered for OpenShift only.
    """
    manifests = [emo(openshift or unfixed)] + other_workloads()
    if openshift:
        manifests += RS_RULES
    if openshift or unfixed:
        manifests += EMO_METRICS
    if rhobs and not openshift:
        manifests += [service("endpoint-monitoring-operator-metrics"),
                      {"apiVersion": "monitoring.rhobs/v1", "kind": "ServiceMonitor",
                       "metadata": {"name": "endpoint-monitoring-operator-metrics"}}]
    if openshift and coo:
        manifests += [COO_SUBSCRIPTION]
    if openshift and (coo or uiplugin):
        manifests += [UIPLUGIN]
    return manifests


def manifestworks(manifests, feedback=("availableReplicas",), generation=2, observed=2, deleting=False):
    applied = {"type": "Applied", "status": "True"}
    if observed is not None:
        applied["observedGeneration"] = observed
    values = [{"name": n, "fieldValue": {"type": "Integer", "integer": 1}} for n in feedback]
    metadata = {"name": "addon-multicluster-observability-addon-deploy-0", "generation": generation}
    if deleting:
        metadata["deletionTimestamp"] = "2026-12-21T00:00:00Z"
    return {"items": [
        {"metadata": metadata,
         "spec": {"workload": {"manifests": manifests}},
         "status": {"conditions": [applied],
                    "resourceStatus": {"manifests": [{"statusFeedback": {"values": values}}]}}},
        {"metadata": {"name": "some-other-work", "generation": 1},
         "spec": {"workload": {"manifests": [service("endpoint-monitoring-operator-metrics",
                                                     "endpoint-monitoring-operator-tls")]}}},
    ]}


def managedcluster(labels=None, annotations=None, claims=(), name="spoke", joined=True):
    return {"metadata": {"name": name, "labels": labels or {}, "annotations": annotations or {}},
            "status": {"clusterClaims": [{"name": c, "value": "x"} for c in claims],
                       "conditions": [{"type": "ManagedClusterConditionAvailable",
                                       "status": "True" if joined else "Unknown"}]}}


def addon(status="True", reason="ProbeAvailable", message="Probe addon available with healthy status"):
    return {"status": {"conditions": [{"type": "Available", "status": status, "reason": reason,
                                       "message": message}]}}


def adc(**flags):
    return {"spec": {"customizedVariables": [{"name": k, "value": v} for k, v in flags.items()]}}


OCP = {"vendor": "OpenShift", "openshiftVersion": "4.20.0"}
HUB = dict(OCP, **{"local-cluster": "true"})
OVERRIDE = "mcoa-override-vendor"
TRIGGER = "rs-e2e-vendor-trigger"
ACM_BLOCK = {"enabled": True,
             "alertmanager": {"url": "https://alertmanager.open-cluster-management-observability.svc:9095"},
             "thanosQuerier": {"url": "https://rbac-query-proxy.open-cluster-management-observability.svc:8443"}}


class Harness(unittest.TestCase):
    """A fixture directory, the extracted helpers and a Bash runner."""

    extra = ""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="acm-vendor-test-")
        self.addCleanup(self.temp.cleanup)
        self.fake = Path(self.temp.name)
        # Knobs exported in the developer's shell must not change the results.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("RS_", "TIMEOUT_"))}
        self.env.update(FAKE=str(self.fake), KUBECONFIG=os.devnull, RS_RELEASE="5.0",
                        HUB_CONTEXT="hub", CONTAINER_ENGINE="true", TIMEOUT_UIPLUGIN_ACM="0")
        self.prelude = constants() + "\n".join(extract(f) for f in FUNCTIONS) + "\n" + FAKE_KUBE + self.extra

    def put(self, name, data):
        (self.fake / name).write_text(json.dumps(data) if not isinstance(data, str) else data)

    def get(self, name):
        return json.loads((self.fake / name).read_text())

    def flag(self, name):
        (self.fake / name).write_text("")

    def calls(self):
        path = self.fake / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def writes(self):
        """Every call that changes a ManagedCluster."""
        return [c for c in self.calls() if c.split()[0] in ("patch", "annotate", "label")]

    def cluster(self, name):
        return next(i for i in self.get("mcs.json")["items"] if i["metadata"]["name"] == name)

    def bash(self, script, **env):
        """Run a script after the extracted helpers, under the repo's strict mode."""
        return subprocess.run(
            ["/bin/bash", "-c", 'set -euo pipefail\nsource "$1/lib/common.sh"\n' + self.prelude + script,
             "vendor-test", str(ROOT)],
            env=dict(self.env, **env), text=True, capture_output=True, timeout=300)

    def out(self, script, **env):
        result = self.bash(script, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()


class VendorTests(Harness):
    """Exercise the phase 9f helpers and the UIPlugin ACM check offline."""

    def test_failed_manifestwork_read_is_not_an_empty_render(self):
        """A failed read must never look like "everything is gone"."""
        self.flag("fail_get_manifestwork")
        script = '''
            rc=0; out=$(mcoa_mw_json spoke) || rc=$?; echo "json rc=$rc out=[$out]"
            echo "summary $(mcoa_mw_vendor_summary spoke)"
            echo "rules $(mcoa_mw_rule_count spoke)"
            rc=0; mcoa_mw_feedback_names spoke >/dev/null || rc=$?; echo "feedback rc=$rc"
            for p in mcoa_mw_nonocp_rendered mcoa_mw_applied_current; do
                rc=0; $p spoke || rc=$?; echo "$p rc=$rc"
            done
            rc=0; mcoa_mw_feedback_lacks spoke ruleName || rc=$?; echo "lacks rc=$rc"
            rc=0; assert_summary_dropped "$(echo '{"rules":["a"]}')" "$(mcoa_mw_vendor_summary spoke)" rules R \
                2>/dev/null || rc=$?; echo "assert rc=$rc"
        '''
        self.assertEqual(self.out(script).splitlines(), [
            "json rc=1 out=[]", "summary {}", "rules -1", "feedback rc=1",
            "mcoa_mw_nonocp_rendered rc=1", "mcoa_mw_applied_current rc=1", "lacks rc=1", "assert rc=1"])

    def test_summary_counts_only_endpoint_monitoring_operator(self):
        """Other MCOA workloads keep their proxy and service-CA annotation; they must not count."""
        self.put("mw.json", manifestworks(render(openshift=False)))
        summary = json.loads(self.out("mcoa_mw_vendor_summary spoke"))
        self.assertEqual(summary, {
            "rules": [], "proxy_containers": 0, "proxy_volumes": 0, "serving_cert_services": [],
            "metrics_servicemonitors": [], "metrics_rbac": [], "coo_subscriptions": 0, "uiplugins": 0,
            "emo_deployments": 1,
            "bind_addrs": ["--metrics-bind-address=0.0.0.0:8080"]})

        self.put("mw.json", manifestworks(render(openshift=True)))
        summary = json.loads(self.out("mcoa_mw_vendor_summary spoke"))
        self.assertEqual(len(summary["rules"]), 2)
        self.assertEqual((summary["proxy_containers"], summary["proxy_volumes"]), (1, 1))
        self.assertEqual(summary["serving_cert_services"], ["endpoint-monitoring-operator-metrics"])
        self.assertEqual(summary["metrics_servicemonitors"], ["endpoint-monitoring-operator-metrics"])
        self.assertEqual(summary["metrics_rbac"], ["acm-endpoint-monitoring-operator-metrics"] * 2)
        self.assertEqual(summary["bind_addrs"], ["--metrics-bind-address=127.0.0.1:8080"])

    def test_summary_ignores_the_51_rhobs_servicemonitor(self):
        """ACM 5.1 with collection on renders a monitoring.rhobs ServiceMonitor and an
        unannotated metrics Service for non-OpenShift clusters; neither is a regression."""
        self.put("mw.json", manifestworks(render(openshift=False, rhobs=True)))
        summary = json.loads(self.out("mcoa_mw_vendor_summary spoke"))
        self.assertEqual(summary["metrics_servicemonitors"], [])
        self.assertEqual(summary["serving_cert_services"], [])
        # The OpenShift monitoring stack's ServiceMonitor is still caught.
        self.put("mw.json", manifestworks(render(openshift=False, unfixed=True)))
        summary = json.loads(self.out("mcoa_mw_vendor_summary spoke"))
        self.assertEqual(summary["metrics_servicemonitors"], ["endpoint-monitoring-operator-metrics"])

    def test_summary_counts_the_coo_resources_apart(self):
        """The COO Subscription only when MCOA installed COO; the UIPlugin also with an external COO."""
        script = 's=$(mcoa_mw_vendor_summary spoke); ' \
                 'echo "$(summary_count "$s" coo_subscriptions) $(summary_count "$s" uiplugins)"'
        for kwargs, expected in (({"coo": True}, "1 1"), ({"uiplugin": True}, "0 1"), ({}, "0 0")):
            with self.subTest(**kwargs):
                self.put("mw.json", manifestworks(render(openshift=True, **kwargs)))
                self.assertEqual(self.out(script), expected)

    def test_nonocp_rendered_needs_the_positive_control(self):
        self.put("mw.json", manifestworks(render(openshift=False)))
        self.assertEqual(self.bash("mcoa_mw_nonocp_rendered spoke").returncode, 0)
        self.put("mw.json", {"items": []})
        self.assertEqual(self.bash("mcoa_mw_nonocp_rendered spoke").returncode, 1)
        self.put("mw.json", manifestworks(render(openshift=True)))
        self.assertEqual(self.bash("mcoa_mw_nonocp_rendered spoke").returncode, 1)

    def test_rules_settled_needs_the_count_to_hold_for_the_window(self):
        """A partial count (one feature's rules) that grows restarts the window.
        Clock steps keep a 10 s margin either side of the 30 s window."""
        one_rule = [m for m in render(openshift=True)
                    if m["metadata"]["name"] != "acm-rs-virt-prometheus-rules"]
        self.put("mw.json", manifestworks(one_rule))
        self.put("mw_two.json", manifestworks(render(openshift=True)))
        script = '''
            MCOA_RULES_LAST=""; MCOA_RULES_SINCE=""
            check() { rc=0; mcoa_mw_rules_settled spoke 30 || rc=$?; echo "$1 rc=$rc last=[$MCOA_RULES_LAST]"; }
            check first
            SECONDS=$((MCOA_RULES_SINCE + 40)); check held1
            cp "$FAKE/mw_two.json" "$FAKE/mw.json"
            check grew
            SECONDS=$((MCOA_RULES_SINCE + 20)); check 20s
            SECONDS=$((MCOA_RULES_SINCE + 40)); check held2
        '''
        self.assertEqual(self.out(script).splitlines(), [
            "first rc=1 last=[1]", "held1 rc=0 last=[1]", "grew rc=1 last=[2]",
            "20s rc=1 last=[2]", "held2 rc=0 last=[2]"])
        self.put("mw.json", manifestworks(render(openshift=False)))
        script = 'MCOA_RULES_LAST=2; MCOA_RULES_SINCE=0; rc=0; mcoa_mw_rules_settled spoke 0 || rc=$?; ' \
                 'echo "rc=$rc last=[$MCOA_RULES_LAST]"'
        self.assertEqual(self.out(script), "rc=1 last=[]")

    def test_applied_current_tracks_generation(self):
        cases = [(2, 2, 0), (3, 2, 1), (2, None, 0)]
        for generation, observed, rc in cases:
            with self.subTest(generation=generation, observed=observed):
                self.put("mw.json", manifestworks(render(True), generation=generation, observed=observed))
                self.assertEqual(self.bash("mcoa_mw_applied_current spoke").returncode, rc)
        self.put("mw.json", {"items": []})
        self.assertEqual(self.bash("mcoa_mw_applied_current spoke").returncode, 1)

    def test_feedback_predicates(self):
        self.put("mw.json", manifestworks(render(True), feedback=("availableReplicas", "ruleName")))
        self.assertEqual(self.out("mcoa_mw_feedback_line spoke"), "availableReplicas ruleName")
        for script, rc in (('mcoa_mw_feedback_has spoke " availableReplicas ruleName "', 0),
                           ("mcoa_mw_feedback_has spoke ruleNameX", 1),
                           ('mcoa_mw_feedback_has spoke ""', 0),
                           ("mcoa_mw_feedback_lacks spoke ruleName", 1),
                           ("mcoa_mw_feedback_lacks spoke rule", 0)):
            with self.subTest(script=script):
                self.assertEqual(self.bash(script).returncode, rc)

    def test_addon_condition_helpers(self):
        self.put("mca_spoke.json", addon())
        self.assertEqual(self.out("mcoa_mca_available spoke"), "True/ProbeAvailable")
        self.assertEqual(self.out("mcoa_mca_message spoke"), "Probe addon available with healthy status")
        # The streak must outlast the window, and any miss restarts it.
        # Clock steps keep a 10 s margin either side of the 30 s window, so a
        # second boundary crossed mid-script cannot flip a result.
        script = '''
            MCA_AVAILABLE_SINCE=""
            rc=0; mcoa_mca_stably_available spoke 30 || rc=$?; echo "start rc=$rc"
            SECONDS=$((MCA_AVAILABLE_SINCE + 20)); rc=0; mcoa_mca_stably_available spoke 30 || rc=$?; echo "20s rc=$rc"
            SECONDS=$((MCA_AVAILABLE_SINCE + 40)); rc=0; mcoa_mca_stably_available spoke 30 || rc=$?; echo "40s rc=$rc"
            echo '{"status":{"conditions":[{"type":"Available","status":"Unknown","reason":"NoProbeResult"}]}}' \
                > "$FAKE/mca_spoke.json"
            rc=0; mcoa_mca_stably_available spoke 30 || rc=$?; echo "lost rc=$rc since=[$MCA_AVAILABLE_SINCE]"
        '''
        self.assertEqual(self.out(script).splitlines(),
                         ["start rc=1", "20s rc=1", "40s rc=0", "lost rc=1 since=[]"])
        # No addon, no condition yet, and a failed read are three different answers.
        status = 'rc=0; out=$(mcoa_mca_available "$C") || rc=$?; echo "$out rc=$rc"'
        self.assertEqual(self.out(status, C="nowhere"), "absent/NotFound rc=0")
        self.put("mca_new.json", {"status": {}})
        self.assertEqual(self.out(status, C="new"), "unknown/unknown rc=0")
        self.assertEqual(self.out('echo "[$(mcoa_mca_message nowhere)]"'), "[]")
        self.flag("fail_get_managedclusteraddon")
        self.assertEqual(self.out(status, C="spoke"), "error/ReadFailed rc=2")
        self.assertEqual(self.bash("mcoa_mca_is_available spoke").returncode, 1)

    def test_adc_flag(self):
        # MCO writes the versioned CRD FQDN of the kind (renderer_mcoa.go).
        cases = [("prometheusagents.v1alpha1.monitoring.rhobs", "on"),
                 ("uiplugins.v1alpha1.observability.openshift.io", "on"),
                 ("true", "on"), (" Enabled ", "on"), ("false", "off"), ("Disabled", "off"), ("", "off")]
        for value, expected in cases:
            with self.subTest(value=value):
                self.put("adc.json", adc(platformMetricsCollection=value))
                self.assertEqual(self.out("mcoa_adc_flag platformMetricsCollection"), expected)
        self.put("adc.json", adc())
        self.assertEqual(self.out("mcoa_adc_flag platformMetricsCollection"), "off")
        for broken in ("", "{not json"):
            with self.subTest(adc=broken):
                self.put("adc.json", broken)
                self.assertEqual(self.bash("mcoa_adc_flag platformMetricsCollection").returncode, 1)
        (self.fake / "adc.json").unlink()
        self.assertEqual(self.bash("mcoa_adc_flag platformMetricsCollection").returncode, 1)

    def test_assert_count_dropped_is_differential(self):
        for baseline, actual, rc, text in (("2", "0", 0, "OpenShift baseline 2"),
                                           ("0", "0", 0, "not covered"),
                                           ("2", "1", 1, "expected 0"),
                                           ("2", "-1", 1, "could not be read")):
            with self.subTest(baseline=baseline, actual=actual):
                result = self.bash('assert_count_dropped "$B" "$A" thing', B=baseline, A=actual)
                self.assertEqual(result.returncode, rc, result.stderr)
                self.assertIn(text, result.stdout + result.stderr)

    def test_bind_check_is_differential(self):
        proxied = '{"bind_addrs":["--metrics-bind-address=127.0.0.1:8080"]}'
        direct = '{"bind_addrs":["--metrics-bind-address=0.0.0.0:8080"]}'
        none = '{"bind_addrs":[]}'
        for baseline, now, rc, text in ((proxied, direct, 0, "not proxied"),
                                        (proxied, proxied, 1, "still bound"),
                                        (proxied, none, 1, "the OpenShift baseline had"),
                                        (proxied, "{}", 1, "could not be read"),
                                        (none, none, 0, "in either render"),
                                        (direct, direct, 0, "not covered")):
            with self.subTest(baseline=baseline, now=now):
                result = self.bash('assert_bind_unproxied "$B" "$N"', B=baseline, N=now)
                self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
                self.assertIn(text, result.stdout + result.stderr)

    def test_mc_is_openshift_keeps_read_failures_apart(self):
        cases = [(managedcluster(OCP), 0),
                 (managedcluster(OCP, {OVERRIDE: "AKS"}), 1),
                 (managedcluster({"vendor": "AKS"}, {OVERRIDE: "OpenShift"}), 0),
                 (managedcluster({}, {}, ["id.openshift.io"]), 0),
                 (managedcluster({"vendor": "EKS"}), 1),
                 ("{not json", 2)]
        for mc, rc in cases:
            with self.subTest(mc=mc):
                self.put("mc.json", mc)
                self.assertEqual(self.bash("mc_is_openshift spoke").returncode, rc)
        self.flag("fail_get_managedcluster")
        self.assertEqual(self.bash("mc_is_openshift spoke").returncode, 2)

    def test_override_is_set_and_lifted_in_one_patch_each(self):
        """One write each way, so the 5.0 label event never sees a half-set override."""
        self.put("mc.json", managedcluster(OCP))
        self.out("set_vendor_override spoke AKS")
        mc = self.get("mc.json")["metadata"]
        self.assertEqual(mc["annotations"][OVERRIDE], "AKS")
        self.assertRegex(mc["labels"][TRIGGER], r"^\d+$")
        self.assertEqual([c.split()[:2] for c in self.writes()], [["patch", "managedcluster"]])

        script = 'E2E_VENDOR_OVERRIDE_CLUSTER=spoke; rc=0; restore_vendor_override || rc=$?; ' \
                 'echo "rc=$rc sentinel=[$E2E_VENDOR_OVERRIDE_CLUSTER]"'
        self.assertEqual(self.out(script).splitlines()[-1], "rc=0 sentinel=[]")
        mc = self.get("mc.json")["metadata"]
        self.assertNotIn(OVERRIDE, mc["annotations"])
        self.assertEqual(mc["labels"], OCP)
        self.assertEqual(len(self.writes()), 2)
        self.assertEqual(self.writes()[-1].split()[:3], ["patch", "managedcluster", "spoke"])

    def test_restore_keeps_the_sentinel_until_the_cluster_reads_clean(self):
        held = managedcluster(dict(OCP, **{TRIGGER: "1"}), {OVERRIDE: "AKS"})
        script = 'E2E_VENDOR_OVERRIDE_CLUSTER=spoke; rc=0; restore_vendor_override || rc=$?; ' \
                 'echo "rc=$rc sentinel=[$E2E_VENDOR_OVERRIDE_CLUSTER]"'
        # The API accepts the patch but nothing changes: still set, retried on exit.
        self.put("mc.json", held)
        self.flag("sticky_patch")
        result = self.bash(script)
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=1 sentinel=[spoke]")
        self.assertIn("annotation label", result.stdout + result.stderr)

        self.flag("fail_get_managedcluster")
        self.assertEqual(self.out(script).splitlines()[-1], "rc=1 sentinel=[spoke]")

        self.assertEqual(self.out('rc=0; restore_vendor_override || rc=$?; echo "rc=$rc"'), "rc=0")

    def test_leftover_overrides_are_lifted_fleet_wide(self):
        """A killed run's override is found by the trigger label on any cluster;
        an annotation without that label is someone else's and stays."""
        self.put("mcs.json", {"items": [
            managedcluster(dict(OCP, **{TRIGGER: "1"}), {OVERRIDE: "AKS"}, name="a"),
            managedcluster(dict(OCP, **{TRIGGER: "2"}), name="b"),
            managedcluster(OCP, {OVERRIDE: "EKS"}, name="c"),
            managedcluster(OCP, name="d"),
        ]})
        self.assertEqual(self.bash("lift_leftover_vendor_overrides").returncode, 0)
        self.assertEqual(self.cluster("a")["metadata"]["annotations"], {})
        self.assertNotIn(TRIGGER, self.cluster("a")["metadata"]["labels"])
        self.assertNotIn(TRIGGER, self.cluster("b")["metadata"]["labels"])
        self.assertEqual(self.cluster("c")["metadata"]["annotations"], {OVERRIDE: "EKS"})
        self.assertEqual(sorted(w.split()[2] for w in self.writes()), ["a", "b"])
        # Nothing left: no writes at all.
        (self.fake / "calls").unlink()
        self.assertEqual(self.bash("lift_leftover_vendor_overrides").returncode, 0)
        self.assertEqual(self.writes(), [])
        self.flag("fail_get_managedcluster")
        self.assertEqual(self.bash("lift_leftover_vendor_overrides").returncode, 1)

    def pick(self, **env):
        script = 'rc=0; pick_vendor_spoke || rc=$?; ' \
                 'echo "rc=$rc|$VENDOR_PICK_NAME|$VENDOR_PICK_IS_HUB|$VENDOR_PICK_REASON"'
        return self.out(script, **env).splitlines()[-1].split("|")

    def test_picker(self):
        self.put("mcs.json", {"items": [
            managedcluster(HUB, name="aaa-hub"),                          # the hub, renamed, sorts first
            managedcluster({"vendor": "AKS"}, name="b-aks"),              # not OpenShift
            managedcluster(OCP, {OVERRIDE: "EKS"}, name="c-foreign"),     # someone else's override
            managedcluster(OCP, name="d-unjoined", joined=False),         # cluster not available
            managedcluster(OCP, name="e-addon-down"),                     # MCOA addon not available
            managedcluster(OCP, name="local-cluster"),                    # only the name says hub
            managedcluster(OCP, name="z-spoke"),
        ]})
        for name in ("aaa-hub", "b-aks", "c-foreign", "d-unjoined", "local-cluster", "z-spoke"):
            self.put("mca_%s.json" % name, addon())
        self.put("mca_e-addon-down.json", addon("Unknown", "NoProbeResult"))
        self.assertEqual(self.pick()[:3], ["rc=0", "local-cluster", "false"])

        (self.fake / "mca_local-cluster.json").unlink()
        self.assertEqual(self.pick()[:3], ["rc=0", "z-spoke", "false"])

        (self.fake / "mca_z-spoke.json").unlink()
        rc, name, _, reason = self.pick()
        self.assertEqual((rc, name), ("rc=2", ""))
        self.assertIn("e-addon-down Unknown/NoProbeResult, local-cluster absent/NotFound, "
                      "z-spoke absent/NotFound", reason)
        self.assertIn("RS_VENDOR_SPOKE", reason)
        self.assertEqual(self.pick(RS_VENDOR_ALLOW_LOCAL_CLUSTER="true")[:3], ["rc=0", "aaa-hub", "true"])

        # Named explicitly: used as given, except for the hub without the opt-in.
        self.assertEqual(self.pick(RS_VENDOR_SPOKE="e-addon-down")[:3], ["rc=0", "e-addon-down", "false"])
        rc, _, _, reason = self.pick(RS_VENDOR_SPOKE="aaa-hub")
        self.assertEqual(rc, "rc=1")
        self.assertIn("RS_VENDOR_ALLOW_LOCAL_CLUSTER", reason)
        self.assertEqual(self.pick(RS_VENDOR_SPOKE="aaa-hub", RS_VENDOR_ALLOW_LOCAL_CLUSTER="true")[:3],
                         ["rc=0", "aaa-hub", "true"])
        rc, _, _, reason = self.pick(RS_VENDOR_SPOKE="nope")
        self.assertEqual(rc, "rc=1")
        self.assertIn("not a ManagedCluster", reason)

        self.flag("fail_get_managedcluster")
        self.assertEqual(self.pick()[0], "rc=1")
        self.assertEqual(self.writes(), [])

    def test_picker_fails_when_an_addon_cannot_be_read(self):
        """An API or RBAC error is not an unhealthy addon: the phase fails instead of skipping."""
        self.put("mcs.json", {"items": [managedcluster(HUB, name="hub"), managedcluster(OCP, name="spoke")]})
        self.put("mca_spoke.json", addon())
        self.flag("fail_get_managedclusteraddon")
        rc, name, _, reason = self.pick(RS_VENDOR_ALLOW_LOCAL_CLUSTER="true")
        self.assertEqual((rc, name), ("rc=1", ""))
        self.assertIn("Could not read the MCOA ManagedClusterAddOn on: spoke", reason)

    def test_count_mw_prometheusrules_is_vendor_aware(self):
        """Rules on a non-OpenShift cluster are an error; an unreadable vendor falls
        back to OpenShift; an unreadable cluster list is an error, not an empty fleet."""
        self.put("mcs.json", {"items": [managedcluster({"vendor": "AKS"}, name="aks"),
                                        managedcluster(OCP, name="ocp")]})
        self.put("mw_aks.json", manifestworks(render(openshift=True)))
        self.put("mw_ocp.json", manifestworks(render(openshift=True)))
        script = 'rc=0; count_mw_prometheusrules "$E" || rc=$?; ' \
                 'echo "rc=$rc errors=$MW_PR_ERRORS count=$MW_PR_COUNT"'
        for expect_zero in ("false", "true"):
            with self.subTest(expect_zero=expect_zero):
                result = self.bash(script, E=expect_zero)
                self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=1 errors=1 count=4")
                self.assertIn("aks: 2 RS PrometheusRule(s) on a non-OpenShift cluster", result.stdout + result.stderr)

        self.put("mw_aks.json", manifestworks(render(openshift=False)))
        result = self.bash(script, E="false")
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=0 errors=0 count=2")
        self.assertIn("non-OpenShift vendor", result.stdout + result.stderr)

        self.flag("fail_mc_list_json")
        result = self.bash(script, E="false")
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=1 errors=1 count=2")
        self.assertIn("assuming every cluster is OpenShift", result.stdout + result.stderr)

        self.flag("fail_get_managedcluster")
        for expect_zero in ("false", "true"):
            with self.subTest(list_fails=expect_zero):
                result = self.bash(script, E=expect_zero)
                self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=1 errors=1 count=0")
                self.assertIn("Could not list ManagedClusters", result.stdout + result.stderr)

    def test_terminating_manifestwork_counts_against_every_cluster(self):
        """A stuck terminating ManifestWork is an error on a non-OpenShift cluster
        too, unless the caller expects no rules anywhere."""
        self.put("mcs.json", {"items": [managedcluster({"vendor": "AKS"}, name="aks")]})
        self.put("mw_aks.json", manifestworks(render(openshift=False), deleting=True))
        script = 'rc=0; count_mw_prometheusrules "$E" || rc=$?; echo "rc=$rc errors=$MW_PR_ERRORS"'
        result = self.bash(script, E="false")
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=1 errors=1")
        self.assertIn("stuck terminating", result.stdout + result.stderr)
        result = self.bash(script, E="true")
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=0 errors=0")

    def test_an_unreadable_manifestwork_is_an_error_not_zero_rules(self):
        """A ManifestWork list or read that fails, or JSON that does not parse,
        fails its cluster whatever the caller expects. It used to count as 0
        rules, which a caller expecting none passed as "clean"."""
        self.put("mcs.json", {"items": [managedcluster(OCP, name="ocp"),
                                        managedcluster({"vendor": "AKS"}, name="aks")]})
        self.put("mw_ocp.json", manifestworks(render(openshift=True)))
        self.put("mw_aks.json", manifestworks(render(openshift=False)))
        script = 'rc=0; count_mw_prometheusrules "$E" || rc=$?; ' \
                 'echo "rc=$rc errors=$MW_PR_ERRORS missing=$MW_PR_MISSING count=$MW_PR_COUNT"'
        cases = (("fail_mw_list_ocp", "ocp: could not list ManifestWorks"),
                 ("fail_mw_get_ocp", "ocp: could not read manifestwork"),
                 ("bad_mw_ocp", "ocp: could not parse manifestwork"))
        for flag, message in cases:
            for expect_zero in ("false", "true"):
                with self.subTest(flag=flag, expect_zero=expect_zero):
                    self.flag(flag)
                    result = self.bash(script, E=expect_zero)
                    (self.fake / flag).unlink()
                    log = result.stdout + result.stderr
                    self.assertEqual(result.stdout.strip().splitlines()[-1],
                                     "rc=1 errors=1 missing=0 count=0", log)
                    self.assertIn(message, log)
                    self.assertNotIn("ocp: 0 RS PrometheusRules", log)
                    self.assertIn("aks: 0 RS PrometheusRules (non-OpenShift vendor)", log)

    def test_a_manifestwork_deleted_mid_count_is_gone_not_unreadable(self):
        """NotFound between the list and the read is an absent ManifestWork."""
        self.put("mcs.json", {"items": [managedcluster(OCP, name="ocp")]})
        self.put("mw_ocp.json", manifestworks(render(openshift=True)))
        self.flag("gone_mw_ocp")
        script = 'rc=0; count_mw_prometheusrules "$E" || rc=$?; ' \
                 'echo "rc=$rc errors=$MW_PR_ERRORS missing=$MW_PR_MISSING count=$MW_PR_COUNT"'
        result = self.bash(script, E="true")
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=0 errors=0 missing=0 count=0")
        self.assertIn("ocp: 0 RS PrometheusRules (clean)", result.stdout + result.stderr)
        result = self.bash(script, E="false")
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=1 errors=1 missing=1 count=0")
        self.assertNotIn("could not read", result.stdout + result.stderr)

    def test_rules_settled_is_quiet_and_honours_expect_zero(self):
        """The wait_until check logs nothing, and rules left over are unsettled
        only when none are expected."""
        self.put("mcs.json", {"items": [managedcluster(OCP, name="ocp")]})
        self.put("mw_ocp.json", manifestworks(render(openshift=True)))
        script = 'rc=0; mw_prometheusrules_settled $E || rc=$?; echo "rc=$rc"'
        for expect_zero, rc in (("", "rc=0"), ("false", "rc=0"), ("true", "rc=1")):
            with self.subTest(expect_zero=expect_zero):
                result = self.bash(script, E=expect_zero)
                self.assertEqual((result.stdout.strip(), result.stderr), (rc, ""))

    def test_a_rule_check_waits_out_a_manifestwork_being_replaced(self):
        """Live on f062b15, phase 9d read the hub's addon ManifestWork during the
        13 s MCOA took to replace it, and failed it as stuck terminating. The
        check now waits for the count to settle; only a ManifestWork that stays
        terminating is stuck, and it is reported once."""
        self.put("mcs.json", {"items": [managedcluster(OCP, name="ocp")]})
        self.put("mw_ocp.json", manifestworks(render(openshift=True), deleting=True))
        self.put("mw_new.json", manifestworks(render(openshift=True)))
        script = '''
            assert_exists() { :; }
            n=0
            sleep() {
                n=$((n + 1))
                if [[ -n "${SWAP_AFTER:-}" ]] && (( n >= SWAP_AFTER )); then
                    cp "$FAKE/mw_new.json" "$FAKE/mw_ocp.json"
                fi
            }
            rc=0; verify_all_rs_resources_exist mcoa || rc=$?
            echo "rc=$rc sleeps=$n"
        '''
        result = self.bash(script, SWAP_AFTER="2")
        log = result.stdout + result.stderr
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=0 sleeps=2", log)
        self.assertIn("ocp: 2 RS PrometheusRule(s)", log)
        self.assertNotIn("terminating", log)

        self.put("mw_ocp.json", manifestworks(render(openshift=True), deleting=True))
        result = self.bash(script)
        log = result.stdout + result.stderr
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=2 sleeps=9", log)
        self.assertEqual(log.count("stuck terminating"), 1, log)

    def test_a_removal_check_waits_for_the_rules_to_go(self):
        """After a disable or an uninstall, rules MCOA has not removed yet are
        waited for; only rules that stay are reported as remaining."""
        self.put("mcs.json", {"items": [managedcluster(OCP, name="ocp")]})
        no_rules = [m for m in render(openshift=True) if m["kind"] != "PrometheusRule"]
        self.put("mw_new.json", manifestworks(no_rules))
        script = '''
            assert_not_exists() { :; }
            n=0
            sleep() {
                n=$((n + 1))
                if [[ -n "${SWAP_AFTER:-}" ]] && (( n >= SWAP_AFTER )); then
                    cp "$FAKE/mw_new.json" "$FAKE/mw_ocp.json"
                fi
            }
            rc=0; verify_all_rs_resources_deleted "$MODE" || rc=$?
            echo "rc=$rc sleeps=$n"
        '''
        for mode in ("mcoa", "uninstall"):
            with self.subTest(mode=mode):
                self.put("mw_ocp.json", manifestworks(render(openshift=True)))
                result = self.bash(script, MODE=mode, SWAP_AFTER="1")
                log = result.stdout + result.stderr
                self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=0 sleeps=1", log)
                self.assertIn("ocp: 0 RS PrometheusRules (clean)", log)

                self.put("mw_ocp.json", manifestworks(render(openshift=True)))
                result = self.bash(script, MODE=mode)
                log = result.stdout + result.stderr
                self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=1 sleeps=9", log)
                self.assertIn("ManifestWorks: 2 RS PrometheusRule(s) remain", log)

    def test_every_rule_count_caller_acts_on_its_errors(self):
        """No caller of count_mw_prometheusrules may drop MW_PR_ERRORS: one that
        expects rules adds them to its errors (phase 9e less the clusters it only
        warns about), one that expects none fails on them, and the quiet settle
        check returns 1 on them."""
        lines = SOURCE.splitlines()
        calls = [(i, line.strip()) for i, line in enumerate(lines)
                 if re.match(r"\s+count_mw_prometheusrules\b", line)]
        self.assertGreaterEqual(len(calls), 9)
        for i, line in calls:
            with self.subTest(line=i + 1):
                if line.startswith('count_mw_prometheusrules "true"'):
                    self.assertIn("elif [[ $MW_PR_ERRORS -gt 0 ]]", "\n".join(lines[i:i + 6]))
                else:
                    self.assertRegex(
                        line, r"\|\| (\(\(errors \+= MW_PR_ERRORS( - MW_PR_MISSING)?\)\) \|\| true|return 1)$")

    def test_mode_helpers_never_switch_on_5x(self):
        script = 'echo "$(get_current_mode)"; ensure_mode mcoa; ensure_mode mco; echo "mode=$CURRENT_MODE"'
        for release in ("5.0", "5.1"):
            with self.subTest(release=release):
                lines = self.out(script, RS_RELEASE=release).splitlines()
                self.assertEqual((lines[0], lines[-1]), ("mcoa", "mode=mcoa"))
        self.assertEqual(self.calls(), [])

    def test_phase_9f_gates_before_touching_the_cluster(self):
        script = 'rc=0; phase_9f || rc=$?; echo "rc=$rc|${PHASE_SKIP_REASON:-}|${PHASE_FAIL_REASON:-}"'
        for release in ("2.16", "2.17"):
            with self.subTest(release=release):
                rc, skip, _ = self.out(script, RS_RELEASE=release).split("|")
                self.assertEqual(rc, "rc=2")
                self.assertIn("5.0+", skip)
        # Set after config.sh is sourced: its ${VAR:-AKS} default would turn an
        # empty environment value back into AKS.
        for value in ("", "OpenShift"):
            with self.subTest(value=value):
                rc, _, fail = self.out('RS_VENDOR_OVERRIDE_VALUE="$V"; ' + script, V=value).split("|")
                self.assertEqual(rc, "rc=1")
                self.assertIn("RS_VENDOR_OVERRIDE_VALUE", fail)
        self.assertEqual(self.calls(), [])

    def test_9f_is_only_in_the_50_default_phase_list(self):
        """Any auto-detected 5.x hub is 5.0; an explicit --release 5.1 runs 10b-10d only."""
        script = '''
            SELECTED_PHASES=""; PERCENTILE_PROFILES=false; DATA_PLANE=false
            SKIP_UNINSTALL=true; MODE_SWITCH=true; RS_MCH_VERSION=""
            apply_release_phase_defaults; echo "$SELECTED_PHASES"
        '''
        self.assertIn("9f", self.out(script, RS_RELEASE="5.0").split(","))
        self.assertEqual(self.out(script, RS_RELEASE="5.1"), "10b,10c,10d")
        phases_217 = self.out(script, RS_RELEASE="2.17").split(",")
        self.assertIn("9e", phases_217)
        self.assertNotIn("9f", phases_217)

    def test_mco_only_phases_skip_on_any_5x(self):
        """MCOA is the only mode from 5.0 on, so the MCO-mode and mode-switch
        phases skip on 5.1 too, before they read or change anything."""
        phases = ("phase_2a", "phase_2b", "phase_2c", "phase_2d", "phase_2e", "phase_3", "phase_4",
                  "phase_4a", "phase_5", "phase_11", "phase_12", "phase_13", "phase_14", "phase_15",
                  "phase_16")
        defs = "\n".join(extract(name) for name in phases) + "\n"
        for name in phases:
            for release in ("5.0", "5.1"):
                with self.subTest(phase=name, release=release):
                    result = self.bash(defs + 'rc=0; %s || rc=$?; echo "rc=$rc|${PHASE_SKIP_REASON:-}"' % name,
                                       RS_RELEASE=release)
                    rc, skip = result.stdout.strip().splitlines()[-1].split("|")
                    self.assertEqual(rc, "rc=2", result.stdout + result.stderr)
                    self.assertIn("ACM " + release + " (", skip)
        self.assertEqual(self.calls(), [])

    def test_uiplugin_check_is_strict_only_on_5x(self):
        """ACM-48605 is fixed in 5.0: older hubs only warn. A failed read is counted, not skipped."""
        self.flag("crd")
        self.put("uiplugin.json", {"spec": {"monitoring": {"perses": {"enabled": True}}}})
        script = 'rc=0; verify_uiplugin_acm_config true true || rc=$?; echo "rc=$rc"'
        for release, expected in (("5.0", "rc=3"), ("5.1", "rc=3"), ("2.17", "rc=0")):
            with self.subTest(release=release):
                result = self.bash(script, RS_RELEASE=release)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip().splitlines()[-1], expected)
        self.assertIn("warning only", self.bash(script, RS_RELEASE="2.17").stdout)

        self.put("uiplugin.json", {"spec": {"monitoring": {"perses": {"enabled": True}, "acm": ACM_BLOCK}}})
        self.assertEqual(self.out(script).splitlines()[-1], "rc=0")

        self.flag("fail_get_uiplugin")
        self.assertEqual(self.out(script).splitlines()[-1], "rc=1")

        (self.fake / "crd").unlink()
        (self.fake / "fail_get_uiplugin").unlink()
        self.assertEqual(self.out(script).splitlines()[-1], "rc=0")

    def test_uiplugin_check_judges_the_latest_read(self):
        """The verdict comes from the read after the wait, never from an earlier copy."""
        self.flag("crd")
        good = {"spec": {"monitoring": {"perses": {"enabled": True}, "acm": ACM_BLOCK}}}
        stale = {"spec": {"monitoring": {"perses": {"enabled": True}}}}
        perses_off = {"spec": {"monitoring": {"perses": {"enabled": False}}}}
        script = 'sleep() { :; }; rc=0; verify_uiplugin_acm_config "$W" false || rc=$?; echo "rc=$rc"'

        def reset(**reads):
            for f in self.fake.glob("uip*"):
                f.unlink()
            for name, data in reads.items():
                if data is None:
                    self.flag(name.replace("_", ".") + ".fail")
                else:
                    self.put(name.replace("_", ".") + ".json", data)

        # Mid-reconcile first read, converged by the next one.
        reset(uiplugin_1=stale, uiplugin=good)
        result = self.bash(script, W="true")
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=0", result.stdout)
        self.assertNotIn("ACM block missing", result.stdout + result.stderr)

        # Feature just turned on: absent, then Perses off, then converged.
        reset(uiplugin_2=perses_off, uiplugin_3=good)
        self.assertEqual(self.out(script, W="true", TIMEOUT_UIPLUGIN_ACM="10").splitlines()[-1], "rc=0")

        # Never converges: Perses stays off. A warning, not a failure.
        reset(uiplugin=perses_off)
        result = self.bash(script, W="true", TIMEOUT_UIPLUGIN_ACM="10")
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=0")
        self.assertIn("Perses still disabled", result.stdout + result.stderr)

        # Nothing was turned on and the plugin is gone: not applicable.
        reset()
        result = self.bash(script, W="false")
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=0")
        self.assertIn("not applicable", result.stdout + result.stderr)

        # A feature was just turned on and the plugin never appears: a warning.
        reset()
        result = self.bash(script, W="true", TIMEOUT_UIPLUGIN_ACM="10")
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=0")
        self.assertIn("still absent", result.stdout + result.stderr)
        self.assertNotIn("not applicable", result.stdout + result.stderr)

        # The wait times out on a stale plugin and every read after it fails:
        # one "could not read" failure, not a verdict on the stale copy.
        reset(uiplugin_1=stale, uiplugin=good,
              **{"uiplugin_%d" % n: None for n in range(2, 9)})
        result = self.bash(script, W="true", TIMEOUT_UIPLUGIN_ACM="10")
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=1", result.stdout)
        self.assertIn("Could not read", result.stdout + result.stderr)
        self.assertNotIn("ACM block missing", result.stdout + result.stderr)


    def uiplugin_reads(self):
        path = self.fake / "uip_n"
        return int(path.read_text()) if path.exists() else 0

    def test_uiplugin_wait_is_capped_where_it_only_warns(self):
        """Before 5.0 a missing block only warns, so it is not waited for the full budget."""
        self.flag("crd")
        self.put("uiplugin.json", {"spec": {"monitoring": {"perses": {"enabled": True}}}})
        script = 'sleep() { :; }; rc=0; verify_uiplugin_acm_config true false || rc=$?; echo "rc=$rc"'
        for release, rc, reads in (("2.17", "rc=0", 4), ("5.0", "rc=3", 14)):
            with self.subTest(release=release):
                (self.fake / "uip_n").unlink(missing_ok=True)
                result = self.bash(script, RS_RELEASE=release, TIMEOUT_UIPLUGIN_ACM="60")
                self.assertEqual(result.stdout.strip().splitlines()[-1], rc)
                self.assertEqual(self.uiplugin_reads(), reads)

    def test_skip_perses_check_still_checks_the_uiplugin(self):
        """--skip-perses-check skips COO and the dashboards, never ACM-48605."""
        self.flag("crd")
        self.put("uiplugin.json", {"spec": {"monitoring": {"perses": {"enabled": True}}}})
        script = '''
            check_coo_installed() { echo "COO CHECKED"; return 0; }
            CURRENT_MODE=mcoa; SKIP_PERSES_CHECK=true
            rc=0; verify_perses_dashboards true false || rc=$?; echo "rc=$rc"
        '''
        result = self.bash(script)
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=3", result.stdout + result.stderr)
        self.assertIn("ACM block missing", result.stdout + result.stderr)
        self.assertIn("Perses dashboard check skipped", result.stdout + result.stderr)
        self.assertNotIn("COO CHECKED", result.stdout)


class RunPhaseTests(Harness):
    """run_phase after phase 9f has stopped the run."""

    def test_a_stop_reason_skips_every_later_phase(self):
        script = (
            'ran() { echo "ran $1" >> "$FAKE/calls"; }\n'
            'phase_a() { ran a; }\n'
            'phase_b() { ran b; E2E_STOP_REASON="phase 9f could not lift the vendor override from spoke"; '
            'return 1; }\n'
            'phase_c() { ran c; }\n'
            'SELECTED_PHASES="9,10a"\n'
            'run_phase "9e" "A" phase_a; run_phase "9f" "B" phase_b\n'
            'run_phase "10a" "C" phase_c; run_phase "10b" "D" phase_c\n'
            'for i in "${!RESULT_IDS[@]}"; do '
            'echo "${RESULT_IDS[$i]}|${RESULT_STATUSES[$i]}|${RESULT_NOTES[$i]}"; done\n'
            'echo "pass=$TOTAL_PASS fail=$TOTAL_FAIL skip=$TOTAL_SKIP"\n')
        lines = self.out(script).splitlines()
        self.assertEqual(lines[-5:], [
            "9e|PASS|",
            "9f|FAIL|unknown",
            "10a|SKIP|not run: phase 9f could not lift the vendor override from spoke",
            "10b|SKIP|not selected",
            "pass=1 fail=1 skip=2",
        ])
        self.assertEqual(self.calls(), ["ran a", "ran b"])


class PhaseTests(Harness):
    """phase_9f end to end, against a simulated ACM 5.0 MCOA."""

    extra = SIM
    script = 'rc=0; phase_9f || rc=$?; ' \
             'echo "RC=$rc|${PHASE_SKIP_REASON:-}|${PHASE_FAIL_REASON:-}|$E2E_VENDOR_OVERRIDE_CLUSTER' \
             '|${PHASE_PASS_NOTE:-}|${E2E_STOP_REASON:-}"'

    def setUp(self):
        super().setUp()
        self.env["TIMEOUT_E2E_RECONCILE"] = "90"
        self.cluster_list = [managedcluster(HUB, name="local-cluster"), managedcluster(OCP, name="spoke")]
        self.ocp = render(openshift=True)
        self.ocp_feedback = ("availableReplicas", "ruleName")
        self.nonocp = render(openshift=False)
        self.adc = adc()
        self.mca_ocp = addon()
        self.mca_nonocp = addon()

    def run_phase(self, **env):
        self.put("mcs.json", {"items": self.cluster_list})
        self.put("mw_ocp.json", manifestworks(self.ocp, feedback=self.ocp_feedback))
        self.put("mw_nonocp.json", manifestworks(self.nonocp, feedback=("availableReplicas",)))
        if not (self.fake / "mw.json").exists():
            self.put("mw.json", self.get("mw_ocp.json"))
        self.put("gen", "2")
        self.put("adc.json", self.adc)
        self.put("mca_ocp.json", self.mca_ocp)
        self.put("mca_nonocp.json", self.mca_nonocp)
        self.put("mca_local-cluster.json", addon())
        if not (self.fake / "mca_spoke.json").exists():
            self.put("mca_spoke.json", self.mca_ocp)
        result = self.bash(self.script, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        rc, skip, fail, self.sentinel, self.note, self.stop = result.stdout.strip().splitlines()[-1].split("|")
        return rc, skip, fail, result.stdout + result.stderr

    def assert_spoke_clean(self):
        meta = self.cluster("spoke")["metadata"]
        self.assertNotIn(OVERRIDE, meta["annotations"])
        self.assertNotIn(TRIGGER, meta["labels"])

    def assert_untouched(self):
        self.assertEqual(self.writes(), [])
        self.assertNotIn("patch_rs_features", "\n".join(self.calls()))

    def test_a_fixed_build_passes(self):
        rc, _, fail, log = self.run_phase()
        self.assertEqual(rc, "RC=0", fail + "\n" + log)
        self.assertEqual([w.split()[:3] for w in self.writes()],
                         [["patch", "managedcluster", "spoke"]] * 2)
        self.assertEqual([c for c in self.calls() if c.startswith("render")], ["render nonocp", "render ocp"])
        self.assertIn("patch_rs_features true true", self.calls())
        self.assertNotIn("metrics collection is", log)
        self.assertEqual((self.note, self.stop), ("", ""))
        self.assert_spoke_clean()

    def test_a_build_without_the_rendering_fix_fails(self):
        self.nonocp = render(openshift=False, unfixed=True)
        rc, _, _, log = self.run_phase()
        self.assertEqual(rc, "RC=1", log)
        self.assertIn("kube-rbac-proxy containers", log)
        self.assertIn("still bound for kube-rbac-proxy", log)
        self.assert_spoke_clean()

    def test_a_build_without_the_probe_fix_fails(self):
        self.mca_nonocp = addon("Unknown", "NoProbeResult", "Probe results are not returned")
        rc, _, _, log = self.run_phase()
        self.assertEqual(rc, "RC=1", log)
        self.assertIn("Available=Unknown/NoProbeResult", log)
        self.assertIn("Probe results are not returned", log)
        self.assert_spoke_clean()

    def test_metrics_collection_on_is_flagged_as_not_covering_acm_48483(self):
        """A pass that did not cover the regression says so in the summary too."""
        self.adc = adc(platformMetricsCollection="prometheusagents.v1alpha1.monitoring.rhobs")
        rc, _, fail, log = self.run_phase()
        self.assertEqual(rc, "RC=0", fail)
        self.assertIn("metrics collection is on", log)
        self.assertEqual(self.note, "not covered: ACM-48483 rendering (MCOA metrics collection on)")
        self.adc = "{not json"
        rc, _, fail, log = self.run_phase()
        self.assertEqual(rc, "RC=0", fail)
        self.assertIn("metrics collection is unreadable", log)
        self.assertEqual(self.note, "not covered: ACM-48483 rendering (MCOA metrics collection unreadable)")

    def test_the_pass_note_is_per_run(self):
        """A second run in the same shell does not inherit the first run's gaps."""
        self.adc = adc(platformMetricsCollection="prometheusagents.v1alpha1.monitoring.rhobs")
        self.script = ('phase_9f >/dev/null 2>&1 || true\n'
                       'echo \'{"spec": {"customizedVariables": []}}\' > "$FAKE/adc.json"\n'
                       'PHASE_PASS_NOTE=""\n') + PhaseTests.script
        rc, _, fail, log = self.run_phase()
        self.assertEqual(rc, "RC=0", fail + "\n" + log)
        self.assertEqual(self.note, "")

    def test_every_uncovered_check_is_in_the_pass_note(self):
        """A baseline without ruleName feedback or EMO metrics pieces passes, and
        the note lists each check it could not cover."""
        self.ocp_feedback = ("availableReplicas",)
        self.ocp = [m for m in render(openshift=True) if m["kind"] not in ("ClusterRole", "ClusterRoleBinding")]
        rc, _, fail, log = self.run_phase()
        self.assertEqual(rc, "RC=0", fail + "\n" + log)
        self.assertTrue(self.note.startswith("not covered: "), self.note)
        self.assertIn("metrics ClusterRole/Bindings (none in the OpenShift baseline)", self.note)
        self.assertIn("ACM-48626 unrendered-rule check (no ruleName feedback on OpenShift)", self.note)
        self.assertNotIn("ACM-48483 rendering", self.note)

    def test_a_spoke_with_mcoa_coo_resources_is_skipped(self):
        self.ocp = render(openshift=True, coo=True)
        rc, skip, _, _ = self.run_phase()
        self.assertEqual(rc, "RC=2")
        self.assertIn("Cluster Observability Operator MCOA installed", skip)
        self.assertIn("monitoring UIPlugin", skip)
        self.assertIn("RS_VENDOR_ALLOW_COO_CHURN", skip)
        self.assert_untouched()

        rc, _, fail, log = self.run_phase(RS_VENDOR_ALLOW_COO_CHURN="true")
        self.assertEqual(rc, "RC=0", fail + "\n" + log)

    def test_an_external_coo_is_not_called_mcoa_installed(self):
        """With COO installed outside MCOA only the UIPlugin comes from MCOA."""
        self.ocp = render(openshift=True, uiplugin=True)
        rc, skip, _, _ = self.run_phase()
        self.assertEqual(rc, "RC=2")
        self.assertIn("the monitoring UIPlugin MCOA ships", skip)
        self.assertNotIn("Cluster Observability Operator", skip)
        self.assert_untouched()

    def test_the_hub_is_skipped_while_the_metrics_ui_is_on(self):
        self.cluster_list = [managedcluster(HUB, name="local-cluster")]
        rc, skip, _, _ = self.run_phase()
        self.assertEqual(rc, "RC=2")
        self.assertIn("RS_VENDOR_ALLOW_LOCAL_CLUSTER", skip)
        self.adc = adc(platformMetricsUI="uiplugins.v1alpha1.observability.openshift.io")
        rc, skip, _, _ = self.run_phase(RS_VENDOR_ALLOW_LOCAL_CLUSTER="true")
        self.assertEqual(rc, "RC=2")
        self.assertIn("platform metrics UI is on", skip)
        self.assert_untouched()

    def test_a_killed_runs_override_is_lifted_first(self):
        self.cluster_list = [managedcluster(HUB, name="local-cluster"),
                             managedcluster(dict(OCP, **{TRIGGER: "1"}), {OVERRIDE: "AKS"}, name="spoke")]
        self.put("mw.json", manifestworks(self.nonocp))
        self.put("mca_spoke.json", addon())
        rc, _, fail, log = self.run_phase()
        self.assertEqual(rc, "RC=0", fail + "\n" + log)
        self.assertIn("earlier rs-e2e run", log)
        self.assertEqual(len(self.writes()), 3)
        self.assertIn('"rs-e2e-vendor-trigger":null', self.writes()[0])
        self.assert_spoke_clean()

    def test_a_lifted_leftover_is_given_time_to_recover(self):
        """Right after a lift the addon reads NoProbeResult for minutes; the
        picker must not pass over the spoke the lift just cleaned."""
        self.cluster_list = [managedcluster(HUB, name="local-cluster"),
                             managedcluster(dict(OCP, **{TRIGGER: "1"}), {OVERRIDE: "AKS"}, name="spoke")]
        self.put("mw.json", manifestworks(self.nonocp))
        self.put("mca_spoke.json", addon())
        self.put("recover_after", "150")
        rc, _, fail, log = self.run_phase()
        self.assertEqual(rc, "RC=0", fail + "\n" + log)
        self.assertEqual([c for c in self.calls() if c.startswith("render")],
                         ["render ocp", "render nonocp", "render ocp"])
        self.assert_spoke_clean()

    def test_a_failed_set_fails_and_leaves_the_spoke_clean(self):
        self.flag("fail_patch_managedcluster")
        rc, _, fail, _ = self.run_phase()
        self.assertEqual(rc, "RC=1")
        self.assertIn("Could not set annotation", fail)
        self.assertEqual((self.sentinel, self.stop), ("", ""))
        self.assert_spoke_clean()

    def test_a_failed_lift_stops_the_run_and_leaves_the_sentinel_for_exit(self):
        self.flag("sticky_lift")
        rc, _, fail, log = self.run_phase()
        self.assertEqual(rc, "RC=1", log)
        self.assertIn("Could not lift the vendor override from spoke after 3 attempts", fail)
        self.assertEqual(self.stop, "phase 9f could not lift the vendor override from spoke")
        self.assertIn("Skipping every later phase", log)
        self.assertEqual(self.sentinel, "spoke")
        self.assertEqual(self.cluster("spoke")["metadata"]["annotations"].get(OVERRIDE), "AKS")
        lifts = [w for w in self.writes() if '"mcoa-override-vendor":null' in w]
        self.assertEqual(len(lifts), 3)

    def test_a_lift_that_fails_once_is_retried(self):
        self.flag("sticky_lift_once")
        rc, _, fail, log = self.run_phase()
        self.assertEqual(rc, "RC=0", fail + "\n" + log)
        self.assertEqual((self.sentinel, self.stop), ("", ""))
        self.assertEqual(len([w for w in self.writes() if '"mcoa-override-vendor":null' in w]), 2)
        self.assert_spoke_clean()

    def test_a_foreign_override_is_left_alone(self):
        self.cluster_list = [managedcluster(HUB, name="local-cluster"),
                             managedcluster(OCP, {OVERRIDE: "EKS"}, name="spoke")]
        rc, skip, _, _ = self.run_phase(RS_VENDOR_SPOKE="spoke")
        self.assertEqual(rc, "RC=2")
        self.assertIn("did not set", skip)
        self.assert_untouched()


if __name__ == "__main__":
    unittest.main()
