"""Offline regression coverage for the rs-e2e phase 9f helpers, the UIPlugin ACM
check, and the right-sizing flags and ConfigMaps a run changes and restores.

The helpers run as real Bash, extracted from bin/rs-e2e, against a fake
$KUBE_CLI shell function that serves JSON fixtures and records every call.
PhaseTests also run the whole of phase_9f against a simulated MCOA that
re-renders the ManifestWork when the ManagedCluster labels change, as the
ACM 5.0 MCOA does. FeatureStateTests use a simulated MCO that deletes the
ConfigMap of a disabled feature and recreates it with the defaults, and
FeaturePhaseTests run whole phases against it.
"""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "bin/rs-e2e").read_text()
ANSI = re.compile(r"\x1b\[[0-9;]*m")

# Helpers under test, in dependency order.
FUNCTIONS = [
    "expand_phase_ranges", "apply_release_phase_defaults", "wait_until",
    "ensure_mode",
    "mc_is_openshift", "mcoa_mw_json", "mcoa_mw_vendor_summary",
    "mcoa_mw_rule_count", "mcoa_mw_rule_count_is", "mcoa_mw_nonocp_rendered", "mcoa_mw_rules_settled",
    "mcoa_mw_applied_current", "mcoa_mw_feedback_names", "mcoa_mw_feedback_line",
    "mcoa_mw_feedback_has", "mcoa_mw_feedback_lacks",
    "mcoa_mca_available", "mcoa_mca_is_available", "mcoa_mca_stably_available", "mcoa_mca_message",
    "mcoa_adc_flag", "summary_count", "assert_count_dropped", "assert_summary_dropped",
    "count_mw_prometheusrules", "mcoa_addons_in_place", "mw_prometheusrules_settled",
    "verify_all_rs_resources_exist", "verify_all_rs_resources_deleted",
    "vendor_override_leftover", "set_vendor_override",
    "lift_vendor_override", "lift_leftover_vendor_overrides", "restore_vendor_override",
    "uiplugin_crd_read", "uiplugin_read", "uiplugin_acm_settled",
    "uiplugin_acm_fail", "verify_uiplugin_acm_config", "verify_perses_dashboards",
    "assert_bind_unproxied", "pick_vendor_spoke", "phase_9f",
    "vendor_not_covered", "lift_vendor_override_or_stop",
    "format_duration", "record_result", "phase_selected", "run_phase",
    "mcoa_rs_snapshot", "mcoa_rs_rule_eval", "rs_features_match",
    "capture_rs_feature_state", "patch_rs_config_data", "unset_rs_config_data",
    "patch_rs_rule_config_blob", "restore_rs_rule_config", "restore_rs_placement",
    "capture_rs_rule_configs", "capture_rs_originals", "patch_rs_features", "patch_rs_all_off",
    "patch_rs_baseline", "patch_rs_ns_virt", "patch_rs_namespace_binding",
    "wl_pod_support_state", "ensure_rs_baseline", "mco_is_ready", "ensure_mco_installed", "adc_not_mco_mode",
    "mco_placements_ready", "policy_contains",
    "patch_incident_detection", "restore_incident_detection",
    "restore_captured_rs_configs", "print_captured_rs_state", "restore_captured_rs_state", "e2e_profile_patch",
    "e2e_profile_restore", "remove_test_objects", "e2e_restore_pending", "hub_api_answers", "stop_thanos_port_forward", "e2e_on_exit", "e2e_own_context",
    "verify_adc_state", "verify_adc_delegation",
    "namespace_spoke_cluster_name", "rs_recommendation_percentage", "check_ideal_range_recommendation",
    "assert_exists", "assert_not_exists", "wait_for_reconcile", "verify_adc_flags", "mw_namespace_rule_clusters",
    "patch_rs_rule_config", "mcoa_rs_rule_ok", "mcoa_manifestwork_rule_has_percentage",
    "phase_0", "phase_0a", "phase_1", "phase_2a", "phase_2c", "phase_2e", "phase_3", "phase_4", "phase_4a", "phase_5", "phase_6", "phase_7", "phase_8",
    "phase_9a", "phase_9b", "phase_9c", "phase_9d", "phase_9e", "phase_10a", "phase_11", "phase_12", "phase_13", "phase_14", "phase_15", "phase_16", "phase_21b",
    "rs_interval_phase_abort", "patch_rs_intervals", "phase_10c", "phase_10d",
]

# A fake kubectl. Fixtures live in $FAKE:
#   mc.json      one ManagedCluster, served for every managedcluster read, or
#   mcs.json     a ManagedCluster list, served by name, by -l label and whole;
#   mw.json      the ManifestWork list (mw_<namespace>.json wins when present);
#   mca_<ns>.json, adc.json, crd, uiplugin.json (uiplugin.<n>.json for the
#                n-th read, uiplugin.<n>.fail to fail it);
#   mcas.json    the ManagedClusterAddOns of all clusters (none when absent).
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
    [[ "$1" != --context=* ]] || shift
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
            if [[ " $* " == *" -A "* ]]; then
                if [[ -e "$FAKE/mcas.json" ]]; then cat "$FAKE/mcas.json"; else echo '{"items": []}'; fi
            elif [[ -e "$FAKE/mca_$ns.json" ]]; then cat "$FAKE/mca_$ns.json"
            elif [[ " $* " != *" --ignore-not-found "* ]]; then return 1
            fi ;;
        "get addondeploymentconfig")
            if [[ -e "$FAKE/adc.json" ]]; then cat "$FAKE/adc.json"
            elif [[ " $* " != *" --ignore-not-found "* ]]; then return 1
            fi ;;
        "get crd") [[ -e "$FAKE/crd" ]] && echo "customresourcedefinition/$name"; return 0 ;;
        "explain "*) echo 'error: field "workloadRightSizingRecommendation" does not exist' >&2; return 1 ;;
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


# A simulated MCO and MCOA for the feature flags. hub.json holds the analytics
# block and the mode annotation of the MCO CR, and the data of the right-sizing
# ConfigMaps. A flag that goes off deletes its ConfigMap and one that goes on
# creates it with the defaults, OPERATOR_DELAY simulated seconds after the patch.
# In MCO mode a feature that has its ConfigMap has a Policy, a Placement and a
# PlacementBinding in its namespaceBinding. In MCOA mode it has none, and with the
# file mcoa the ADC and the ManifestWorks follow the flags and the ConfigMaps: a
# rule goes to every OpenShift cluster, or only to those that match the filter of
# phase 8 or local-cluster when its placement names one of them.
# old_crd is an MCO CRD without the workload and pod fields, gone_mco a hub
# without the MCO CR, no_crd_<kind> one without that CRD. fail_<verb>_<kind> and
# fail_get_<kind>_<name> fail that call, fail_install and fail_uninstall that of
# setup-observability; drop_<verb>_<kind> fails only the next one, like a lost
# connection. refuse holds a regular expression: a change that matches it fails.
# signal_on_patch_mco holds the signal that each flag patch sends to the script.
# namespace_<name> is a namespace, and legacy lists the objects that phase 0a
# applies until the operator restarts and deletes them. As in oc, the last
# --context counts; another one than the hub is a spoke. Every other kind goes to
# fake_kube.
FEATURE_HUB = r'''
RS_FEATURE_CMS='{"namespaceRightSizingRecommendation": "rs-namespace-config",
    "virtualizationRightSizingRecommendation": "rs-virt-config",
    "workloadRightSizingRecommendation": "rs-workload-config",
    "podRightSizingRecommendation": "rs-pod-config"}'
RS_DEFAULTS='{"prometheusRuleConfig": "recommendationPercentage: 110\n", "placementConfiguration": "spec: {}\n"}'
SCRIPT_DIR=/nonexistent
sleep() { SECONDS=$((SECONDS + ${1%.*})); }
# What the phases call as "$SCRIPT_DIR/setup-observability". A new MCO CR has the defaults.
function /nonexistent/setup-observability {
    echo "setup-observability $*" >> "$FAKE/calls"
    [[ ! -e "$FAKE/fail_$1" ]] || return 1
    if [[ "$1" == uninstall ]]; then
        : > "$FAKE/gone_mco"
        hub_edit '.cms = {} | .queue = []'
    else
        rm -f "${FAKE:?}/gone_mco"
        hub_edit --argjson cms "$RS_FEATURE_CMS" --argjson fill "$RS_DEFAULTS" '.annotation = "" | .queue = [] |
            .analytics |= map_values({enabled: true}) | .cms = (.analytics | with_entries({key: $cms[.key], value: $fill}))'
    fi
}
hub_edit() {
    jq "$@" "$FAKE/hub.json" > "$FAKE/hub.tmp"
    mv "$FAKE/hub.tmp" "$FAKE/hub.json"
}
# "true" or "false": 5.x is always in MCOA mode, 2.17 when the MCO CR has the annotation.
hub_is_mcoa() { if [[ "$RS_RELEASE" == 5.* ]]; then echo true; else jq '.annotation != ""' "$FAKE/hub.json"; fi; }
mcoa_render_adc() {
    jq --argjson mcoa "$(hub_is_mcoa)" '{spec: {customizedVariables: ([{name: "rightSizingDelegated", value: "\($mcoa)"}] +
        [.analytics | to_entries[] |
         {name: ("platform" + (.key[:1] | ascii_upcase) + (.key[1:] | rtrimstr("Recommendation"))),
          value: (if $mcoa and .value.enabled then "enabled" else "disabled" end)}])}}' "$FAKE/hub.json" > "$FAKE/adc.json"
}
mcoa_render_manifestwork() {
    jq -n --arg mc "$1" --argjson mcoa "$(hub_is_mcoa)" --slurpfile hub "$FAKE/hub.json" --slurpfile mcs "$FAKE/mcs.json" '
        ($mcs[0].items[] | select(.metadata.name == $mc) | .metadata.labels) as $labels |
        [("namespace", "virt", "workload", "pod") as $f |
         $hub[0].cms["rs-\($f)-config"] | select($mcoa and . != null and $labels.vendor == "OpenShift") |
         (.placementConfiguration // "") as $placement |
         select(($placement | contains("rs-e2e-filter") | not) or $labels["rs-e2e-filter"] == "selected") |
         select(($placement | contains("local-cluster") | not) or $labels["local-cluster"] == "true") |
         ([.prometheusRuleConfig // "" | scan("recommendationPercentage: ([0-9]+)")[]][0] // "110") as $percentage |
         {kind: "PrometheusRule", metadata: {name: "acm-rs-\($f)-prometheus-rules"},
          spec: {groups: [{name: "g", rules: [{expr: "usage * (\($percentage)/100)"}]}]}}] |
        {items: [{metadata: {name: "addon-multicluster-observability-addon-deploy-0"},
                  spec: {workload: {manifests: .}}}]}' > "$FAKE/mw_$1.json"
}
hub_kube() {
    local context="$HUB_CONTEXT"
    while [[ "$1" == --context=* ]]; do context="${1#*=}"; shift; done
    if [[ "$context" != "$HUB_CONTEXT" ]]; then
        [[ "$1 $2" != "get prometheusrule" ]] || echo "acm-rs-namespace-prometheus-rules   1d"
        return 0
    fi
    local verb="$1" kind="${2:-}" name="${3:-}" args=" $* " patch="" ns="" prev="" a
    for a in "$@"; do
        case "$prev" in -p) patch="$a" ;; -n) ns="$a" ;; esac
        prev="$a"
    done
    [[ "$(< "$FAKE/hub.json")" == *'"queue": []'* ]] || \
        hub_edit --argjson now "$SECONDS" --argjson cms "$RS_FEATURE_CMS" --argjson fill "$RS_DEFAULTS" '
        reduce (.queue[] | select(.at <= $now)) as $q (.;
            reduce ($cms | to_entries[]) as $f (.;
                if $q.analytics[$f.key].enabled then .cms[$f.value] //= $fill else del(.cms[$f.value]) end)) |
        .queue |= map(select(.at > $now))'
    if [[ "$verb $kind" != "label managedcluster" ]]; then
        if [[ -e "$FAKE/mcoa" ]]; then
            case "$kind" in
                manifestwork*) mcoa_render_manifestwork "$ns" ;;
                addondeploymentconfig)
                    mcoa_render_adc
                    if [[ "$args" == *" -o jsonpath="* ]]; then   # adc_not_mco_mode reads this one value
                        jq -j '.spec.customizedVariables[] | select(.name == "platformNamespaceRightSizing") | .value' \
                            "$FAKE/adc.json"
                        return
                    fi ;;
            esac
        fi
        case "$kind" in managedcluster|managedclusteraddon|manifestwork*|addondeploymentconfig) fake_kube "$@"; return ;; esac
    fi
    echo "$*" >> "$FAKE/calls"
    if [[ -e "$FAKE/fail_${verb}_$kind" || -e "$FAKE/fail_${verb}_${kind}_$name" ]]; then return 1; fi
    if [[ -e "$FAKE/drop_${verb}_$kind" ]]; then
        rm -f "${FAKE:?}/drop_${verb}_$kind"
        echo "Unable to connect to the server: net/http: TLS handshake timeout" >&2
        return 1
    fi
    if [[ -e "$FAKE/no_crd_$kind" ]]; then
        echo "error: the server doesn't have a resource type \"$kind\"" >&2
        return 1
    fi
    if [[ "$verb" != get && -e "$FAKE/refuse" ]] && grep -E -f "$FAKE/refuse" <<< "$*" >/dev/null; then return 1; fi
    case "$verb $kind" in
        "explain "*)
            [[ -e "$FAKE/old_crd" ]] || return 0
            echo 'error: field "workloadRightSizingRecommendation" does not exist' >&2
            return 1 ;;
        "get mco")
            if [[ -e "$FAKE/gone_mco" ]]; then
                [[ "$args" == *" --ignore-not-found "* ]]
            elif [[ "$args" == *" -o name "* ]]; then
                echo "multiclusterobservability.observability.open-cluster-management.io/$name"
            elif [[ "$args" == *'@.type=="Ready"'* ]]; then
                echo True
            elif [[ "$args" == *'jsonpath={.metadata.annotations'* ]]; then
                jq -j .annotation "$FAKE/hub.json"
            elif [[ "$args" == *'jsonpath={.spec.capabilities.platform'* ]]; then
                a="${args#*jsonpath=}"
                a=$(sed -E 's/\{\.spec\.capabilities\.platform([^}]*)\}/\\(\1 | if . == null then "" else . end)/g' <<< "${a%% *}")
                jq -j "\"$a\"" "$FAKE/hub.json"
            fi ;;
        "patch mco")
            if [[ -e "$FAKE/signal_on_patch_mco" ]]; then kill -"$(cat "$FAKE/signal_on_patch_mco")" $$; fi
            hub_edit --argjson p "$patch" --argjson at "$((SECONDS + ${OPERATOR_DELAY:-0}))" '
                .analytics *= $p.spec.capabilities.platform.analytics |
                .queue += [{at: $at, analytics: .analytics}]' ;;
        "annotate mco")   # <key>=<value>, or <key>- to remove it
            a=""
            if [[ "$4" == *=* ]]; then a="${4#*=}"; fi
            hub_edit --arg a "$a" '.annotation = $a' ;;
        "get policy"|"get placement"|"get placementbinding")
            a=namespace
            if [[ "$name" == rs-virt-* ]]; then a=virt; fi
            if [[ -e "$FAKE/legacy" ]] && grep -x "$kind/$name" "$FAKE/legacy"; then
                :   # the match is what -o name prints
            elif [[ "$(hub_is_mcoa)" == true ]] || ! jq -e --arg f "$a" --arg ns "$ns" --arg default "$GLOBAL_SET_NAMESPACE" '
                    .cms["rs-\($f)-config"] != null and
                    (.analytics | to_entries[] | select(.key | startswith($f)) | .value.namespaceBinding // "" |
                     if . == "" then $default else . end) == $ns' "$FAKE/hub.json" >/dev/null; then
                [[ "$args" == *" --ignore-not-found "* ]]
            elif [[ "$args" == *" -o name "* ]]; then
                echo "$kind/$name"
            elif [[ "$args" == *'{.status.compliant}'* ]]; then
                echo Compliant
            fi ;;
        "get placementdecision") if [[ "$(hub_is_mcoa)" != true ]]; then echo spoke; fi ;;
        "get deployment")   # the MCOA addon manager
            [[ "$(hub_is_mcoa)" == true ]] || jq -e .analytics.incidentDetection.enabled "$FAKE/hub.json" >/dev/null ;;
        "get configmap")
            if [[ "$name" == -* ]]; then
                jq -r '.cms | keys[] | "configmap/" + .' "$FAKE/hub.json"
            elif ! jq -e --arg n "$name" '.cms[$n]' "$FAKE/hub.json" >/dev/null; then
                [[ "$args" == *" --ignore-not-found "* ]]
            elif [[ "$args" == *" -o name "* ]]; then
                echo "configmap/$name"
            elif [[ "$args" == *' jsonpath={.data.'* ]]; then
                a="${args#* jsonpath=\{.data.}"
                jq -j --arg n "$name" --arg key "${a%%\}*}" '.cms[$n][$key] // ""' "$FAKE/hub.json"
            else
                jq --arg n "$name" '{data: .cms[$n]}' "$FAKE/hub.json"
            fi ;;
        "patch configmap")   # a merge patch, or the JSON patch of phase 10p
            jq -e --arg n "$name" '.cms[$n]' "$FAKE/hub.json" >/dev/null || return 1
            hub_edit --arg n "$name" --argjson p "$patch" '
                (if ($p | type) == "array" then {prometheusRuleConfig: $p[1].value} else $p.data end) as $data |
                .cms[$n] |= (. * $data | with_entries(select(.value != null)))' ;;
        "label managedcluster")
            jq --arg n "$name" --arg l "$4" '.items |= map(if .metadata.name != $n then .
                elif ($l | endswith("-")) then del(.metadata.labels[$l | rtrimstr("-")])
                else .metadata.labels[$l | split("=")[0]] = ($l | split("=")[1]) end)' "$FAKE/mcs.json" > "$FAKE/mc.tmp"
            mv "$FAKE/mc.tmp" "$FAKE/mcs.json" ;;
        "get mch") echo multiclusterhub ;;
        "get clustermanagementaddon") [[ "$args" == *" --ignore-not-found "* ]] ;;
        "create namespace") : > "$FAKE/namespace_$name" ;;
        "delete namespace") rm -f "${FAKE:?}/namespace_$name" ;;
        "apply -f") awk '/^kind:/ {kind = tolower($2)} /^  name:/ && !n {n = $2} END {print kind "/" n}' >> "$FAKE/legacy" ;;
        "rollout restart") rm -f "${FAKE:?}/legacy" ;;
        "delete policy."*)   # every type that phase 0a creates, and only those with its label
            [[ "$args" == *",placementbinding."*",placement."*" -n open-cluster-management-global-set -l observability.open-cluster-management.io/managed-by=analytics-rightsizing "* ]] || return 1
            rm -f "${FAKE:?}/legacy" ;;
        "get --raw"|"config use-context"|"rollout "*|"cluster-info "|"get pod"|"logs "*) ;;
        *) return 1 ;;
    esac
}
KUBE_CLI=hub_kube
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
    """The top-level assignments the helpers read. The vendor constants
    (MCOA_VENDOR_JQ and the override keys) come from lib/common.sh, which
    Harness.bash sources first."""
    out = []
    for name in ("MCOA_RULES_LAST",
                 "MCOA_RULES_SINCE", "VENDOR_LIFTED", "MCA_AVAILABLE_SINCE", "UIPLUGIN_CRD_NAME", "UIPLUGIN_JSON", "E2E_VENDOR_OVERRIDE_CLUSTER",
                 "VENDOR_PICK_NAME", "VENDOR_PICK_IS_HUB", "VENDOR_PICK_REASON",
                 "E2E_STOP_REASON", "VENDOR_NOT_COVERED", "SELECTED_PHASES", "PHASE_FAIL_REASON",
                 "PHASE_SKIP_REASON", "PHASE_PASS_NOTE", "MW_PR_COUNT", "MW_PR_ERRORS", "MW_PR_MISSING",
                 "RESULT_IDS", "RESULT_NAMES", "RESULT_STATUSES", "RESULT_NOTES", "RESULT_DURATIONS",
                 "TOTAL_PASS", "TOTAL_FAIL", "TOTAL_SKIP", "RS_FEATURE_MISMATCHES",
                 "E2E_STOPPED_VM", "E2E_TEST_OBJECTS", "E2E_CONTEXT_FILE", "THANOS_PF_PID", "RS_BINDING_TEST_NS",
                 "CURRENT_MODE", "FORCE_MODE"):
        out.append(re.search(r"^" + name + r"=.*$", SOURCE, re.M).group())
    out += re.findall(r"^E2E_(?:CAPTURED|PROFILE)_\w+=.*$", SOURCE, re.M)
    for name in ("MCOA_RS_TARGETS_JQ", "MCOA_RS_EVAL_JQ", "MCOA_RS_PERCENTAGE_JQ"):
        out.append(re.search(r"^" + name + r"=(?:\"\$\w+\")?'\n.*?'$", SOURCE, re.M | re.S).group())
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


def terminating_addons(*clusters, name="multicluster-observability-addon"):
    """The ManagedClusterAddOns of all clusters, being deleted."""
    return {"items": [{"metadata": {"name": name, "namespace": cluster, "deletionTimestamp": "2026-12-21T00:00:00Z"}}
                      for cluster in clusters]}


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
        """Run a script after the extracted helpers, under the repo's strict mode. Under nohup, or in
        the background, a test would inherit ignored signals, and bash cannot trap those."""
        return subprocess.run(
            ["/bin/bash", "-c", 'set -euo pipefail\nsource "$1/lib/common.sh"\n' + self.prelude + script,
             "vendor-test", str(ROOT)],
            env=dict(self.env, **env), text=True, capture_output=True, timeout=300,
            preexec_fn=lambda: [signal.signal(s, signal.SIG_DFL) for s in (signal.SIGHUP, signal.SIGINT)])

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
        """Rules on a non-OpenShift cluster are an error, and so is an unreadable cluster
        list. A cluster that is being deleted is named and not counted."""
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

        gone = managedcluster(OCP, name="gone")
        gone["metadata"]["deletionTimestamp"] = "2026-12-21T00:00:00Z"
        self.put("mcs.json", {"items": self.get("mcs.json")["items"] + [gone]})
        self.put("mw_gone.json", {"items": []})
        result = self.bash(script, E="false")
        self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=0 errors=0 count=2")
        self.assertIn("Not counted, being deleted: gone\n", result.stdout)

        self.flag("fail_mc_list_json")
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

    def test_wait_until_follows_the_clock_when_a_try_takes_long(self):
        """On a hub that hangs, one try can take over a minute. A slow hub still gets three of them,
        and one that answers gets as many as the pauses allow, also when the computer sleeps meanwhile."""
        script = """sleep() { SECONDS=$((SECONDS + $1 + ASLEEP)); }
            try() { echo x >> "$FAKE/tries"; SECONDS=$((SECONDS + TAKES)); [[ $(wc -l < "$FAKE/tries") -eq $GOOD ]]; }
            rc=0; wait_until 90 5 "it" try || rc=$?
            echo "$rc $(grep -c x "$FAKE/tries")" """
        for takes, asleep, good, result in (
                (0, 0, 0, "1 18"), (9, 0, 0, "1 18"), (60, 0, 0, "1 5"), (80, 0, 0, "1 4"), (300, 0, 0, "1 3"),
                (0, 0, 18, "0 18"), (300, 0, 3, "0 3"), (0, 3600, 0, "1 18"), (0, 3600, 5, "0 5")):
            with self.subTest(takes=takes, asleep=asleep, good=good):
                self.put("tries", "")
                self.assertEqual(self.out(script, TAKES=str(takes), ASLEEP=str(asleep), GOOD=str(good)), result)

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

    def test_a_rule_check_waits_for_an_addon_still_to_be_replaced(self):
        """With every feature off MCOA deletes its addons. Turned on again before
        that is done, the old ManifestWork shows its rules at once and is replaced
        up to a minute later: live, phase 9d counted in that gap. The addon of a
        cluster that is not Available stays terminating and is not waited for."""
        self.put("mcs.json", {"items": [managedcluster(OCP, name="ocp"),
                                        managedcluster(OCP, name="down", joined=False)]})
        script = '''
            assert_exists() { :; }
            n=0
            sleep() { n=$((n + 1)); if [[ -e "$FAKE/mcas.$n.json" ]]; then mv "$FAKE/mcas.$n.json" "$FAKE/mcas.json"; fi; }
            rc=0; verify_all_rs_resources_exist mcoa || rc=$?
            echo "rc=$rc sleeps=$n"
        '''
        for name in ("ocp", "down"):
            self.put(f"mw_{name}.json", manifestworks(render(openshift=True)))
        self.put("mcas.json", terminating_addons("ocp", "down"))
        self.put("mcas.3.json", terminating_addons("down"))
        self.assertEqual(self.out(script).splitlines()[-1], "rc=0 sleeps=3")
        # One that stays terminating delays the check; it does not fail it.
        self.put("mcas.json", terminating_addons("ocp"))
        self.assertEqual(self.out(script).splitlines()[-1], "rc=0 sleeps=9")

    def test_an_addon_is_in_place(self):
        """No read that fails counts as "nothing to replace"."""
        self.put("mcs.json", {"items": [managedcluster(OCP, name="ocp"),
                                        managedcluster(OCP, name="down", joined=False)]})
        script = 'rc=0; mcoa_addons_in_place || rc=$?; echo "rc=$rc"'
        for addons, knob, rc in ((terminating_addons(), None, 0), (terminating_addons("down"), None, 0),
                                 (terminating_addons("ocp"), None, 1), (terminating_addons("down", "ocp"), None, 1),
                                 (terminating_addons("ocp", name="search-collector"), None, 0),
                                 ({"items": [{"metadata": {"name": "multicluster-observability-addon",
                                                           "namespace": "ocp"}}]}, None, 0),
                                 (terminating_addons(), "fail_get_managedclusteraddon", 1),
                                 (terminating_addons(), "fail_mc_list_json", 1)):
            with self.subTest(addons=addons, knob=knob):
                self.put("mcas.json", addons)
                if knob:
                    self.flag(knob)
                result = self.bash(script)
                if knob:
                    (self.fake / knob).unlink()
                self.assertEqual((result.stdout.strip(), result.stderr), (f"rc={rc}", ""))

    def test_a_removal_check_waits_for_the_rules_to_go(self):
        """After a disable or an uninstall, rules MCOA has not removed yet are
        waited for; only rules that stay are reported as remaining. The addon
        may still be terminating then."""
        self.put("mcs.json", {"items": [managedcluster(OCP, name="ocp")]})
        self.put("mcas.json", terminating_addons("ocp"))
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

    def test_every_settings_change_is_checked(self):
        """run_phase runs a phase without `set -e`: after a refused change that
        nobody checks, the phase would judge a hub it did not change. So every
        change has a `||`, or ends its function and so returns its status."""
        # One line for each command: join what a backslash, or the JSON of a -p, continues.
        source = re.sub(r"\\\n\s*", "", SOURCE)
        lines = re.sub(r"""(-p ['"]\{)\n.*?\n(\s*\}['"])""", r"\1\2", source, flags=re.S).splitlines()
        change = re.compile(r"\s+(patch_rs_\w+|unset_rs_config_data|patch_mco_analytics_flags|restore_(?:captured_)?rs_\w+"
                            r"|\w+_incident_detection|kube_retry \$KUBE_CLI (?:patch|annotate) mco)\b")
        calls = [i for i, line in enumerate(lines) if change.match(line)]
        self.assertGreaterEqual(len(calls), 55)
        for i in calls:
            with self.subTest(line=lines[i].strip()):
                self.assertTrue("||" in lines[i] or lines[i + 1] == "}")
                # A failure that nobody looks at is right only in a phase that fails anyway.
                if re.search(r'["\w] \|\| true$', lines[i]):
                    self.assertRegex("\n".join(lines[i + 1:i + 3]), r"_phase_abort |return 1|continue")


class FeatureHarness(Harness):
    """A simulated hub (FEATURE_HUB) with the four right-sizing features."""

    extra = FEATURE_HUB
    KEYS = ("namespace", "virtualization", "workload", "pod")
    CMS = ("rs-namespace-config", "rs-virt-config", "rs-workload-config", "rs-pod-config")
    RULES = ("acm-rs-namespace-prometheus-rules", "acm-rs-virt-prometheus-rules",
             "acm-rs-workload-prometheus-rules", "acm-rs-pod-prometheus-rules")
    # With the last line break, as the operator writes them: a plain $(...) would lose it.
    TUNED = {"prometheusRuleConfig": "recommendationPercentage: 150\n",
             "placementConfiguration": "spec:\n  numberOfClusters: 2\n"}
    # A placement that selects the hub only.
    LOCAL_ONLY = ('spec:\n  predicates:\n  - requiredClusterSelector:\n      labelSelector:\n'
                  '        matchLabels:\n          local-cluster: "true"\n')

    def hub(self, off=(), old_crd=False, data=None, annotation=""):
        """A hub with the given features off; the others are on, with settings that are not the defaults.
        The annotation is the one that puts ACM 2.17 in MCOA mode."""
        keys = self.KEYS[:2] if old_crd else self.KEYS
        (self.flag if old_crd else lambda name: (self.fake / name).unlink(missing_ok=True))("old_crd")
        self.put("hub.json", {
            "analytics": {k + "RightSizingRecommendation": {"enabled": k not in off} for k in keys},
            "cms": {cm: dict(data or self.TUNED) for k, cm in zip(keys, self.CMS) if k not in off},
            "annotation": annotation, "queue": []})
        self.put("calls", "")
        return self.get("hub.json")

    def fleet(self, rules):
        """Two OpenShift clusters and one AKS cluster, each with a ManifestWork that holds rules[name]."""
        self.put("mcs.json", {"items": [managedcluster(HUB, name="local-cluster"), managedcluster(OCP, name="spoke"),
                                        managedcluster({"vendor": "AKS"}, name="aks")]})
        for name in ("local-cluster", "spoke", "aks"):
            manifests = [{"kind": "PrometheusRule", "metadata": {"name": rule}, "spec": {"groups": [{"name": "g"}]}}
                         for rule in rules.get(name, ())]
            self.put(f"mw_{name}.json", manifestworks(manifests))


class FeatureStateTests(FeatureHarness):
    """The right-sizing flags and ConfigMaps a run changes, and what it puts back."""

    # Let the simulated operator finish, so hub.json shows where the hub ends up.
    SETTLE = '; SECONDS=$((SECONDS + 99)); hub_kube get mco observability'

    def test_the_original_settings_come_back(self):
        """After an off-and-on, which leaves new ConfigMaps with the defaults, and also
        from an operator that still has the deletion to do when the restore starts."""
        restore = 'patch_rs_all_off; sleep 9; patch_rs_baseline; sleep 9; patch_rs_all_off; restore_captured_rs_state'
        for off, old_crd, delay in (((), False, "0"), ((), False, "7"), (("workload", "pod"), False, "7"),
                                    (("virtualization",), True, "7"), (self.KEYS, False, "7")):
            with self.subTest(off=off, old_crd=old_crd, delay=delay):
                before = self.hub(off, old_crd)
                result = self.bash(restore + self.SETTLE, OPERATOR_DELAY=delay)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("[WARN]", ANSI.sub("", result.stdout + result.stderr))
                self.assertEqual(self.get("hub.json"), before)
                self.assertTrue([c for c in self.calls() if c.startswith("patch mco")])

    def test_an_unreadable_original_changes_nothing(self):
        """What the run could not put back, it does not change."""
        for read in ("mco", "configmap_rs-virt-config", "configmap_rs-pod-config"):
            with self.subTest(read=read):
                before = self.hub()
                self.flag("fail_get_" + read)
                result = self.bash("patch_rs_all_off")
                (self.fake / ("fail_get_" + read)).unlink()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("Could not read the original right-sizing settings", result.stdout + result.stderr)
                self.assertEqual(self.get("hub.json"), before)
                self.assertFalse([c for c in self.calls() if c.startswith("patch")])
        # A flag that is neither true nor false cannot be put back either.
        for key in self.KEYS:
            with self.subTest(unset=key):
                hub = self.hub()
                del hub["analytics"][key + "RightSizingRecommendation"]["enabled"]
                self.put("hub.json", hub)
                self.assertEqual(self.bash("patch_rs_all_off").returncode, 1)
                self.assertEqual(self.get("hub.json"), hub)

    def test_the_original_namespace_binding_comes_back(self):
        script = 'patch_rs_namespace_binding test test; patch_rs_namespace_binding "" ""; patch_rs_namespace_binding x x; '
        for original in (("team-a", "team-b"), ("", "team-b"), ("", "")):
            with self.subTest(original=original):
                hub = self.hub()
                for key, binding in zip(self.KEYS, original):
                    hub["analytics"][key + "RightSizingRecommendation"]["namespaceBinding"] = binding
                self.put("hub.json", hub)
                self.assertEqual(self.bash(script + "e2e_on_exit").returncode, 0)
                self.assertEqual(self.get("hub.json")["analytics"], hub["analytics"])
        # One that was never set goes back to empty, which the operator reads as not set.
        self.hub()
        self.out(script + "e2e_on_exit")
        self.assertEqual({f.get("namespaceBinding") for f in self.get("hub.json")["analytics"].values()}, {"", None})
        before = self.hub()
        self.flag("fail_get_mco")
        self.assertEqual(self.bash("patch_rs_namespace_binding test test").returncode, 1)
        self.assertEqual(self.get("hub.json"), before)

    def test_a_signal_does_not_stop_the_restore(self):
        """Neither the one that ends the run nor a second one while the settings go back."""
        for end, status, second in (("exit 7", 7, "INT"), ("exit 7", 7, "PIPE"),
                                    ("kill -TERM $$", 143, "TERM"), ("kill -HUP $$", -signal.SIGHUP, "HUP")):
            with self.subTest(end=end, second=second):
                before = self.hub()
                result = self.bash(f"""trap e2e_on_exit EXIT; trap 'exit 143' TERM
                    patch_rs_all_off; echo {second} > "$FAKE/signal_on_patch_mco"
                    {end}; echo unreachable""")
                (self.fake / "signal_on_patch_mco").unlink()
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertIn("Ctrl-C is ignored until this is done", result.stdout)
                self.assertEqual(self.get("hub.json")["analytics"], before["analytics"])
                self.assertEqual(self.get("hub.json")["cms"], before["cms"])

    def test_a_dead_output_does_not_stop_the_restore(self):
        """Ctrl-C also ends the `tee` of `rs-e2e | tee log`, so the restore has no reader."""
        for redirect in ("", " 2>&1"):
            with self.subTest(redirect=redirect):
                before = self.hub()
                self.bash(f"( trap e2e_on_exit EXIT; patch_rs_all_off; command sleep 1 ){redirect} | true")
                self.assertEqual(self.get("hub.json")["analytics"], before["analytics"])
                self.assertEqual(self.get("hub.json")["cms"], before["cms"])

    def test_one_failed_read_does_not_lose_the_settings(self):
        """A read that fails once during the restore is not "there is no MCO" or "it is deleted".
        The error is not one that kube_retry repeats, and one feature is on: with two, the
        wait for the second would cover the first."""
        script = """flaky_kube() {
                if [[ "$1" == get && -e "$FAKE/reads" ]]; then
                    echo x >> "$FAKE/reads"
                    if [[ $(wc -l < "$FAKE/reads") -eq $FAIL_AT ]]; then
                        : > "$FAKE/failed"
                        echo "Error from server (InternalError): synthetic failure" >&2
                        return 1
                    fi
                fi
                hub_kube "$@"
            }
            KUBE_CLI=flaky_kube
            patch_rs_all_off; : > "$FAKE/reads"; e2e_on_exit; rm "$FAKE/reads" """
        fail_at, failed = 0, True
        while failed:   # until the restore has no such read any more
            fail_at += 1
            with self.subTest(fail_at=fail_at):
                before = self.hub(("virtualization",), old_crd=True)
                (self.fake / "failed").unlink(missing_ok=True)
                result = self.bash(script + self.SETTLE, OPERATOR_DELAY="7", FAIL_AT=str(fail_at))
                failed = (self.fake / "failed").exists()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.get("hub.json"), before)
        self.assertGreater(fail_at, 8)

    def test_what_was_not_put_back_is_printed(self):
        """The captured settings are the only copy left, and the run must not end as a success."""
        change = ('patch_rs_all_off; hub_kube create namespace test; E2E_TEST_OBJECTS=("delete namespace test"); '
                  'patch_rs_namespace_binding test test; sleep 9; printf %s "$REFUSE" > "$FAKE/$KNOB"; e2e_on_exit')
        for knob, refuse, status, text in (
                ("fail_patch_mco", "", 1, "Could not restore the captured right-sizing feature flags"),
                ("refuse", "namespaceBinding", 1, "Could not restore the captured namespaceBinding"),
                ("fail_patch_configmap", "", 1, "Could not restore the captured prometheusRuleConfig of rs-pod-config"),
                ("refuse", "placementConfiguration", 1, "Could not restore the captured placementConfiguration of rs-pod-config"),
                ("refuse", "recommendationPercentage: 150", 1, "Could not restore the captured prometheusRuleConfig of rs-pod-config"),
                ("fail_get_configmap_rs-pod-config", "", 1, "rs-pod-config was not recreated"),
                ("fail_get_--raw", "", 1, "The hub does not answer"),
                ("gone_mco", "", 0, "There is no MCO CR observability")):   # phase 13 deletes it on purpose
            with self.subTest(knob=knob, refuse=refuse):
                hub = self.hub(off=("workload",))
                hub["analytics"]["namespaceRightSizingRecommendation"]["namespaceBinding"] = "team-a"
                self.put("hub.json", hub)
                result = self.bash(change, KNOB=knob, REFUSE=refuse)
                (self.fake / knob).unlink()
                log = ANSI.sub("", result.stdout + result.stderr)
                self.assertEqual(result.returncode, status, log)
                self.assertEqual("[ERROR]" in log, status == 1, log)
                self.assertIn("[ERROR] " * status + text, log)
                self.assertIn("Original flags: namespace=true virtualization=true workload=false pod=true", log)
                self.assertEqual(log.count("Original flags:"), 1, log)
                self.assertIn('Original namespaceBinding: namespace="team-a" virtualization=""', log)
                for cm in ("rs-namespace-config", "rs-virt-config", "rs-pod-config"):
                    self.assertIn(f"Original {cm} (prometheusRuleConfig, then placementConfiguration):\n"
                                  "      recommendationPercentage: 150\n      ---\n      spec:\n        numberOfClusters: 2", log)
                self.assertNotIn("Original rs-workload-config", log)
                # The namespace stays as long as namespaceBinding may name it.
                self.assertEqual((self.fake / "namespace_test").exists(), status == 1)
                self.assertEqual("remove it with: hub_kube --context=hub delete namespace test \n" in log, status == 1, log)

    def test_the_printed_command_can_be_pasted(self):
        """The JSON of a patch must reach oc as it is."""
        entry = 'patch configmap rs-namespace-config --type=merge -p {"data":{"testKey":null}}'
        self.hub()
        self.flag("fail_get_--raw")
        result = self.bash('E2E_TEST_OBJECTS=("$ENTRY"); e2e_on_exit', ENTRY=entry)
        self.assertEqual(result.returncode, 1, result.stderr)
        command = re.search(r"remove it with: (.*)", ANSI.sub("", result.stderr)).group(1)
        pasted = subprocess.run(["/bin/bash", "-c", 'hub_kube() { printf "%s\\n" "$@"; }; ' + command], text=True, capture_output=True)
        self.assertEqual(pasted.stdout.splitlines(), ["--context=hub", *entry.split()], command)

    def test_a_test_object_is_forgotten_when_it_is_gone(self):
        script = """gone_kube() { echo "$ERROR" >&2; return 1; }; KUBE_CLI=gone_kube
            E2E_TEST_OBJECTS=("label managedcluster spoke rs-e2e-filter-" "delete namespace test")
            rc=0; remove_test_objects || rc=$?; echo "rc=$rc left=${#E2E_TEST_OBJECTS[@]}" """
        for error, left in (('Error from server (NotFound): managedclusters "spoke" not found', "rc=0 left=0"),
                            ('error: the server doesn\'t have a resource type "managedcluster"', "rc=0 left=0"),
                            ("error: timed out waiting for the condition on namespaces/test", "rc=1 left=2")):
            with self.subTest(error=error):
                result = self.bash(script, ERROR=error)
                self.assertEqual(result.stdout.splitlines()[-1], left, result.stderr)
                self.assertEqual(result.stderr.count(error), int(left[3]) * 2, result.stderr)

    def test_a_removal_is_tried_again(self):
        """An API server that restarts refuses connections for a moment."""
        result = self.bash("""late_kube() {
                [[ ! -e "$FAKE/up" ]] || return 0
                : > "$FAKE/up"; echo "The connection to the server hub:6443 was refused" >&2; return 1
            }; KUBE_CLI=late_kube
            E2E_TEST_OBJECTS=("delete namespace test"); remove_test_objects; echo "left=${#E2E_TEST_OBJECTS[@]}" """)
        self.assertEqual(result.stdout.splitlines()[-1:], ["left=0"], result.stderr)

    def test_the_exit_knows_every_change(self):
        """What is missing in e2e_restore_pending stays on the hub when nothing else has to go back."""
        changes = ["E2E_TEST_OBJECTS=(test)", "E2E_VENDOR_OVERRIDE_CLUSTER=spoke", "E2E_CAPTURED_INCIDENT=unset"]
        changes += [f"E2E_CAPTURED_{what}_SET=true" for what in
                    ("FEATURES", "BINDING", "NS_PLACEMENT", "VIRT_PLACEMENT", "WL_PLACEMENT", "POD_PLACEMENT")]
        changes += [f"E2E_PROFILE_{what}_PENDING=true" for what in ("NS", "VIRT", "WORKLOAD", "POD")]
        self.assertEqual(self.out("if e2e_restore_pending; then echo without a change; fi\n" + "".join(
            f"({change}; e2e_restore_pending) || echo '{change}'\n" for change in changes)), "")

    def test_the_settings_phase_10p_left(self):
        """Phase 10p holds its own copy of a ConfigMap. It goes back byte for byte, or it is printed:
        when the phase runs alone there is no other copy. The status of a run that was stopped stays."""
        blob = "cpuAggregator: [Max OverAll]\n"
        snapshot = json.dumps({"metadata": {"name": "rs-namespace-config", "uid": "u1"}, "data": {"prometheusRuleConfig": blob}})
        for knob, ended, status in (("", 0, 0), ("", 130, 130), ("fail_get_--raw", 0, 1), ("fail_patch_configmap", 0, 1),
                                    ("fail_patch_configmap", 130, 130)):
            with self.subTest(knob=knob, ended=ended):
                self.hub()
                if knob:
                    self.flag(knob)
                result = self.bash("E2E_PROFILE_NS_PENDING=true; E2E_PROFILE_NS_SNAPSHOT=$SNAPSHOT; "
                                   f"trap e2e_on_exit EXIT; exit {ended}", SNAPSHOT=snapshot)
                log = ANSI.sub("", result.stdout + result.stderr)
                self.assertEqual(result.returncode, status, log)
                self.assertEqual("Original prometheusRuleConfig of rs-namespace-config before phase 10p:\n"
                                 "      " + blob in log, bool(knob), log)
                if knob:
                    (self.fake / knob).unlink()
                else:
                    self.assertEqual(self.get("hub.json")["cms"]["rs-namespace-config"],
                                     dict(self.TUNED, prometheusRuleConfig=blob))

    def test_a_failed_read_is_not_an_absent_object(self):
        """Absent is what a read that worked says. A type without a CRD has no objects either."""
        configmap = "configmap rs-pod-config open-cluster-management-observability"
        policy = "policy rs-prom-rules-policy open-cluster-management-global-set"
        for what, release, knob, off, status in (
                ("mco observability", "5.0", "", (), 1), ("mco observability", "5.0", "gone_mco", (), 0),
                ("mco observability", "5.0", "fail_get_mco", (), 1), ("mco observability", "5.0", "no_crd_mco", (), 0),
                (configmap, "5.0", "", (), 1), (configmap, "5.0", "", ("pod",), 0),
                (configmap, "5.0", "fail_get_configmap", ("pod",), 1),
                (policy, "2.17", "", (), 1), (policy, "5.0", "", (), 0),
                (policy, "5.0", "fail_get_policy", (), 1), (policy, "5.0", "no_crd_policy", (), 0)):
            with self.subTest(what=what, release=release, knob=knob, off=off):
                self.hub(off)
                if knob:
                    self.flag(knob)
                for check in ("not_resource_exists", "assert_not_exists"):
                    self.assertEqual(self.bash(f"{check} {what}", RS_RELEASE=release).returncode, status, check)
                if knob:
                    (self.fake / knob).unlink()

    def test_an_api_server_that_restarts_is_waited_for(self):
        """It refuses connections at once. A phase that starts then waits for it, and so does the restore at the
        exit, but not much longer than a minute: a dead hub refuses too, and Ctrl-C is ignored at the exit."""
        late = """late_kube() {
                [[ $SECONDS -lt $UP_AT ]] || { hub_kube "$@"; return; }
                echo "$*" >> "$FAKE/calls"
                echo "The connection to the server hub:6443 was refused" >&2
                return 1
            }
            KUBE_CLI=late_kube
            """
        for up_at, status in (("50", 0), ("999", 1)):
            with self.subTest(up_at=up_at):
                self.hub()
                result = self.bash(late + 'rc=0; ensure_mco_installed || rc=$?; echo "waited $SECONDS"; exit $rc', UP_AT=up_at)
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                for text in ("The connection to the server hub:6443 was refused", "The hub does not answer"):
                    self.assertEqual(text in result.stderr, status == 1, result.stderr)
                self.assertLess(int(result.stdout.split()[-1]), 120)
                if status:   # nothing else: on a hub that hangs, one normal read can take longer than all of this
                    self.assertEqual(set(self.calls()), {"get --raw /version --request-timeout=10s"})
                before = self.hub()
                result = self.bash(late + "patch_rs_all_off; sleep 9; UP_AT=$((SECONDS + LATER)); e2e_on_exit",
                                   UP_AT="0", LATER=up_at)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(self.get("hub.json") == before, status == 0)

    def test_an_mco_that_becomes_ready_is_waited_for(self):
        self.put("mcs.json", {"items": [managedcluster(HUB, name="the-hub"), managedcluster(OCP, name="spoke")]})
        script = """mco_is_ready() { echo x >> "$FAKE/looks"; [[ $(grep -c x "$FAKE/looks") -ge $LOOKS ]]; }
            rc=0; $CHECK || rc=$?; exit $rc"""
        for check in ("ensure_mco_installed", "phase_0"):
            for looks, status in (("3", 0), ("99", 1)):
                with self.subTest(check=check, looks=looks):
                    self.hub()
                    self.put("looks", "")
                    result = self.bash(script, CHECK=check, LOOKS=looks, TIMEOUT_MCO_READY="60")
                    self.assertEqual(result.returncode, status, result.stdout + result.stderr)

    def test_an_unreadable_mode_is_not_mco_mode(self):
        """Else a phase for MCO mode would run in MCOA mode and pass without having tested anything."""
        for knob, status in (("none", 0), ("drop_get_mco", 0), ("fail_get_mco", 1)):
            with self.subTest(knob=knob):
                self.hub(old_crd=True, annotation="true")
                for flag in ("mcoa", knob):
                    self.flag(flag)
                self.put("calls", "")
                result = self.bash("rc=0; ensure_mode mco || rc=$?; exit $rc", RS_RELEASE="2.17")
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertEqual("Could not read the right-sizing mode" in result.stderr, status == 1, result.stderr)
                self.assertEqual(self.get("hub.json")["annotation"], "" if status == 0 else "true")
        # What phase 21b does before it reads the mode.
        ready = """DATA_PLANE=true SKIP_VM=false THANOS_URL=x E2E_CLOCK_OFFSET=0
            vm_is_running() { :; }; vm_stat_check_reset() { :; }; e2e_sync_clock() { :; }; aligned_now() { echo 60; }
            thanos_query_range() { echo "[1]"; }; vm_stat_check_prepare() { echo "judged as mode [$1]"; exit; }"""
        for check in ("phase_1", "verify_adc_state enabled enabled", "phase_21b"):   # fail_get_mco is still set
            with self.subTest(check=check):
                out = self.bash(f'{ready}\nCURRENT_MODE=""; rc=0; {check} || rc=$?; echo "rc=$rc|${{PHASE_FAIL_REASON:-}}"',
                                RS_RELEASE="2.17")
                self.assertIn("rc=1|", out.stdout)
                self.assertIn("Could not read the right-sizing mode", out.stdout + out.stderr)
        (self.fake / "fail_get_mco").unlink()
        out = self.bash("""e2e_confirm() { :; }; ensure_mode() { :; }; get_current_mode() { return 1; }; rs_defaults_populated() { :; }
            rc=0; phase_15 || rc=$?; echo "rc=$rc" """, RS_RELEASE="2.17")
        self.assertIn("Expected MCO mode after reinstall, got: unreadable\n", ANSI.sub("", out.stderr))
        self.assertEqual(out.stdout.splitlines()[-1], "rc=1")

    def test_a_failed_read_installs_no_second_mco(self):
        """`setup-observability install` would write the default MCO CR over the one that is there."""
        self.put("mcs.json", {"items": [managedcluster(HUB, name="the-hub"), managedcluster(OCP, name="spoke")]})
        install = ["setup-observability install --force-cleanup-mw"]
        for check in ("ensure_mco_installed", "phase_0"):
            for knob, status, installs in (("", 0, []), ("drop_get_mco", 0, []), ("fail_get_mco", 1, []), ("gone_mco", 0, install)):
                with self.subTest(check=check, knob=knob):
                    self.hub()
                    if knob:
                        self.flag(knob)
                    result = self.bash(f"rc=0; {check} || rc=$?; exit $rc", TIMEOUT_MCO_READY="20")
                    self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                    self.assertEqual([c for c in self.calls() if c.startswith("setup-observability")], installs)
                    (self.fake / (knob or "none")).unlink(missing_ok=True)

    def test_a_failed_installation_is_named(self):
        """setup-observability itself ends with the words of oc."""
        self.hub()
        self.flag("gone_mco")
        self.flag("fail_install")
        result = self.bash("rc=0; ensure_mco_installed || rc=$?; exit $rc")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("The MCO installation failed", result.stderr)

    def test_a_removed_placement_is_not_invented(self):
        """A ConfigMap without placementConfiguration has none after the run."""
        hub = self.hub(data={"prometheusRuleConfig": "recommendationPercentage: 150"})
        self.out("patch_rs_all_off; sleep 9; patch_rs_baseline; e2e_on_exit")
        self.assertEqual(self.get("hub.json")["cms"], hub["cms"])

    def test_the_exit_lifts_the_vendor_override(self):
        """One that phase 9f still holds when the run ends. When it stays on, the run is not a success."""
        for sticky in (False, True):
            with self.subTest(sticky=sticky):
                self.hub()
                if sticky:
                    self.flag("sticky_lift")
                self.put("mcs.json", {"items": [managedcluster(dict(OCP, **{TRIGGER: "1"}), {OVERRIDE: "AKS"}, name="spoke")]})
                result = self.bash("E2E_VENDOR_OVERRIDE_CLUSTER=spoke; e2e_on_exit")
                self.assertEqual(result.returncode, int(sticky), result.stderr)
                metadata = self.cluster("spoke")["metadata"]
                self.assertEqual(metadata != managedcluster(OCP, name="spoke")["metadata"], sticky, metadata)

    def test_the_baseline_waits_for_every_feature(self):
        """MCOA creates four ConfigMaps, the Policy controller of MCO mode two."""
        script = 'rc=0; CURRENT_MODE=$MODE; ensure_rs_baseline || rc=$?; echo "rc=$rc $PHASE_FAIL_REASON"'
        self.put("mcs.json", {"items": [managedcluster(OCP, name="spoke")]})
        self.flag("mcoa")
        for old_crd, cms in ((False, 4), (True, 2)):
            for mode in ("mcoa", "mco"):
                with self.subTest(old_crd=old_crd, mode=mode):
                    self.hub(self.KEYS, old_crd)
                    result = self.bash(script, MODE=mode, OPERATOR_DELAY="7", TIMEOUT_E2E_RECONCILE="30")
                    self.assertEqual(result.stdout.strip().splitlines()[-1], "rc=0", result.stderr)
                    self.assertEqual(len(self.get("hub.json")["cms"]), cms)
                    # The addons and the rules are checked in MCOA mode only, and there after the ConfigMaps.
                    for kind in ("managedclusteraddon", "manifestwork"):
                        self.assertEqual(any(c.startswith("get " + kind) for c in self.calls()), mode == "mcoa", kind)
        # Rules in a ManifestWork that MCOA is about to replace are not enough.
        self.hub()
        self.put("mcas.json", terminating_addons("spoke"))
        self.out('''sleep() { SECONDS=$((SECONDS + $1)); if (( SECONDS >= 40 )); then echo '{"items": []}' > "$FAKE/mcas.json"; fi; }
            ''' + script, MODE="mcoa")
        self.assertEqual(self.get("mcas.json"), terminating_addons())
        self.hub(self.KEYS)
        out = self.out(script, MODE="mcoa", OPERATOR_DELAY="99", TIMEOUT_E2E_RECONCILE="30")
        self.assertEqual(out.splitlines()[-1], "rc=1 rs-namespace-config did not appear within 30s after right-sizing was turned on")
        for cm in self.CMS:
            for mode in ("mcoa", "mco"):
                with self.subTest(missing=cm, mode=mode):
                    self.hub()
                    out = self.out(f'capture_rs_originals; : > "$FAKE/fail_get_configmap_{cm}"; ' + script,
                                   MODE=mode, TIMEOUT_E2E_RECONCILE="30")
                    (self.fake / f"fail_get_configmap_{cm}").unlink()
                    waited_for = mode == "mcoa" or cm in self.CMS[:2]
                    self.assertEqual(out.splitlines()[-1], f"rc=1 {cm} did not appear within 30s after right-sizing "
                                                           "was turned on" if waited_for else "rc=0")
        for knob, reason in (("fail_patch_mco", "Could not enable the right-sizing baseline"),
                             ("fail_get_mco", "Could not enable the right-sizing baseline")):
            with self.subTest(knob=knob):
                self.hub(self.KEYS)
                self.flag(knob)
                self.assertEqual(self.out(script, MODE="mcoa").splitlines()[-1], "rc=1 " + reason)
                (self.fake / knob).unlink()
        # A ConfigMap that appeared only now is captured too, or the run could not put it back.
        self.hub(self.KEYS)
        out = self.out('wl_pod_support_state() { : > "$FAKE/fail_get_configmap_rs-pod-config"; return 1; }; ' + script, MODE="mcoa")
        self.assertEqual(out.splitlines()[-1], "rc=1 Could not read the original right-sizing ConfigMaps")

    def test_a_dead_hub_ends_the_restore_early(self):
        """The signals are ignored by then, so it must not hang; and it says what is left to do."""
        self.hub(off=("pod",))
        out = self.bash("""patch_rs_all_off; : > "$FAKE/fail_get_--raw"; : > "$FAKE/calls"
            E2E_VENDOR_OVERRIDE_CLUSTER=spoke; e2e_on_exit""")
        text = ANSI.sub("", out.stdout + out.stderr)
        self.assertEqual(out.returncode, 1, text)
        self.assertIn("was NOT restored", text)
        self.assertIn("Original flags: namespace=true virtualization=true workload=true pod=false", text)
        self.assertEqual(text.count("Original flags:"), 1, text)
        self.assertIn("The vendor override is still on ManagedCluster spoke", text)
        self.assertEqual({" ".join(c.split()[:2]) for c in self.calls()}, {"get --raw"})
        # A run that changed nothing does not ask the hub at all.
        self.put("calls", "")
        self.assertNotIn("Restoring", self.out("e2e_on_exit"))
        self.assertEqual(self.calls(), [])

    def test_rs_features_match(self):
        """Each feature has its ConfigMap and its rule on every cluster its placement selects, or neither."""
        every = {"local-cluster": self.RULES, "spoke": self.RULES}
        no_workload = {name: self.RULES[:2] + self.RULES[3:] for name in every}
        script = 'rc=0; rs_features_match $W || rc=$?; echo "$RS_FEATURE_MISMATCHES"; exit $rc'
        for want, off, rules, change, wrong in (
                ("true true true true", (), every, None, ""),
                ("true true false true", ("workload",), no_workload, None, ""),
                ("true true true true", (), dict(every, spoke=self.RULES[:3]), None,
                 "acm-rs-pod-prometheus-rules is missing on: spoke"),
                ("true true true true", (), {}, None, "\n".join(
                    rule + " is missing on: local-cluster, spoke" for rule in self.RULES)),
                ("true true false true", (), no_workload, None, "ConfigMap rs-workload-config still exists"),
                ("true true false true", ("workload",), dict(no_workload, spoke=self.RULES), None,
                 "acm-rs-workload-prometheus-rules is still rendered on: spoke"),
                ("true true true true", ("pod",), every, None, "ConfigMap rs-pod-config is missing"),
                # A placement that selects one cluster: the others do not need the rule.
                ("true true true true", (), dict(every, spoke=self.RULES[:1] + self.RULES[2:]), self.LOCAL_ONLY, ""),
                ("true true true true", (), {"spoke": self.RULES, "local-cluster": self.RULES[:1] + self.RULES[2:]},
                 self.LOCAL_ONLY, "acm-rs-virt-prometheus-rules is missing on: local-cluster")):
            with self.subTest(want=want, off=off, rules=rules, narrowed=bool(change)):
                hub = self.hub(off, data={"prometheusRuleConfig": "", "placementConfiguration": "spec: {}\n"})
                if change:
                    hub["cms"]["rs-virt-config"]["placementConfiguration"] = change
                    self.put("hub.json", hub)
                self.fleet(rules)
                result = self.bash(script, W=want)
                self.assertEqual(result.stdout.strip(), wrong, result.stderr)
                self.assertEqual(result.returncode, 1 if wrong else 0)
        # Without an OpenShift cluster nothing renders the rules, so nothing proves that they are on.
        self.hub()
        self.fleet({})
        self.put("mcs.json", {"items": [managedcluster({"vendor": "AKS"}, name="aks")]})
        result = self.bash(script, W="true true true true")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.strip().splitlines(), [r + ": no cluster is expected to render it" for r in self.RULES])
        # A failed read is never "the features are off".
        self.hub(off=self.KEYS)
        self.fleet({})
        self.assertEqual(self.bash(script, W="false false false false").returncode, 0)
        for read, text in (("fail_get_configmap", "Could not list the ConfigMaps"),
                           ("fail_get_managedcluster", "Could not read the ManagedClusters"),
                           ("fail_mw_list_spoke", "Could not read the ManagedClusters")):
            with self.subTest(read=read):
                self.flag(read)
                result = self.bash(script, W="false false false false")
                (self.fake / read).unlink()
                self.assertEqual(result.returncode, 1)
                self.assertIn(text, result.stdout)

    def test_a_failed_adc_read_is_not_a_missing_adc(self):
        """MCO deletes the ADC when every feature is off; a read that failed says nothing about it."""
        off = "disabled disabled disabled disabled"
        on = "enabled enabled enabled enabled"
        self.hub()
        script = 'CURRENT_MODE=mcoa; rc=0; %s || rc=$?; exit $rc'
        for check, rc, text in (("verify_adc_state " + off, 0, "RS features disabled"),
                                ("verify_adc_state " + on, 1, "ADC not found (expected in MCOA mode)"),
                                ("verify_adc_delegation true", 0, "delegation check skipped")):
            with self.subTest(check=check, adc="absent"):
                result = self.bash(script % check)
                self.assertEqual(result.returncode, rc, result.stderr)
                self.assertIn(text, result.stdout + result.stderr)
        self.flag("fail_get_addondeploymentconfig")
        for check in ("verify_adc_state " + off, "verify_adc_state " + on, "verify_adc_delegation true"):
            with self.subTest(check=check, adc="unreadable"):
                result = self.bash(script % check)
                self.assertEqual(result.returncode, 1)
                self.assertIn("Could not read the ADC", result.stdout + result.stderr)
        (self.fake / "fail_get_addondeploymentconfig").unlink()
        self.put("adc.json", adc(platformNamespaceRightSizing="enabled", platformVirtualizationRightSizing="enabled",
                                 platformWorkloadRightSizing="enabled", platformPodRightSizing="disabled",
                                 rightSizingDelegated="true"))
        for check, rc in (("verify_adc_state enabled enabled enabled disabled", 0), ("verify_adc_state " + on, 1),
                          ("verify_adc_state enabled enabled disabled disabled", 1),
                          ("verify_adc_state " + off, 3), ("verify_adc_state enabled enabled", 0),
                          ("verify_adc_delegation true", 0), ("verify_adc_delegation false", 1)):
            with self.subTest(check=check, adc="present"):
                self.assertEqual(self.bash(script % check).returncode, rc)

    def test_the_namespace_spoke_is_found_by_its_context(self):
        """A ManagedCluster with the name of the context, else the one of the default context."""
        self.hub()
        self.put("mcs.json", {"items": [managedcluster(name=n) for n in ("local-cluster", "team-a", "namespace-spoke")]})
        for context, name in (("namespace-spoke", "namespace-spoke"), ("my-kube-context", "namespace-spoke"),
                              ("team-a", "team-a")):
            with self.subTest(context=context):
                self.assertEqual(self.out("namespace_spoke_cluster_name", NAMESPACE_SPOKE_CONTEXT=context), name)
        self.put("mcs.json", {"items": [managedcluster(name=n) for n in ("local-cluster", "team-b")]})
        self.assertEqual(self.bash("namespace_spoke_cluster_name", NAMESPACE_SPOKE_CONTEXT="team-a").returncode, 1)
        self.flag("fail_get_managedcluster")
        self.assertEqual(self.bash("namespace_spoke_cluster_name", NAMESPACE_SPOKE_CONTEXT="team-b").returncode, 1)

    def test_the_ideal_range_check_follows_the_configured_percentage(self):
        """MCOA takes 0 and a missing recommendationPercentage as 110."""
        stubs = """RS_NS_IDEAL_NS=ideal
            thanos_query_metric() { echo "$REQUEST"; }
            thanos_query_promql() { echo "$1" >> "$FAKE/queries"; echo "$RATIO"; }
            """
        check = stubs + "check_ideal_range_recommendation pod rs-pod-config spoke"
        for config, ratio, request, errors in (
                ("recommendationPercentage: 110\n", "1.1", "0.05", 0),
                ("recommendationPercentage: 130\n", "1.3000000000000003", "0.05", 0),
                ("recommendationPercentage: 130\n", "1.1", "0.05", 1),
                ("recommendationPercentage: 0\n", "1.1", "0.05", 0),
                ("recommendationPercentage: 0\n", "0", "0.05", 1),
                ("evaluationInterval: 5m\n", "1.1", "0.05", 0),
                ("recommendationPercentage: 110\n", "", "0.05", 1),
                ("recommendationPercentage: 110\n", "NaN", "0.05", 1),
                ("recommendationPercentage: 110\n", "1.1", "0.5", 1),
                ("recommendationPercentage: 110\n", "", "", 2)):
            with self.subTest(config=config, ratio=ratio, request=request):
                self.hub(data={"prometheusRuleConfig": config})
                result = self.bash(check, RATIO=ratio, REQUEST=request)
                self.assertEqual(result.returncode, errors, result.stdout + result.stderr)
        # Both sides of the ratio come from one query, so they are from the same moment.
        queries = (self.fake / "queries").read_text().splitlines()
        self.assertEqual(len(queries), 10)
        self.assertRegex(queries[0], r"acm_rs:pod:cpu_recommendation\{.*\) / last_over_time\(acm_rs:pod:cpu_usage\{")
        self.flag("fail_get_configmap")
        result = self.bash(check, RATIO="1.1", REQUEST="0.05")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Could not read recommendationPercentage", result.stdout + result.stderr)


class FeaturePhaseTests(FeatureHarness):
    """Whole phases against the simulated MCO and MCOA, then the exit restore."""

    extra = FEATURE_HUB + """
RS_NS_DASHBOARD=ns; RS_VM_DASHBOARDS=(vm)
ensure_mco_installed() { return 0; }
e2e_confirm() { return 0; }
cleanup_stuck_mcoa_mw() { return 0; }
verify_perses_flags() { return 0; }
perses_dashboard_exists() { return 1; }
verify_no_perses_dashboards() { return 0; }
verify_spec_hashes_populated() { return 0; }
get_all_spec_hashes() { hub_kube get mco observability >/dev/null; jq -c '.cms | keys' "$FAKE/hub.json"; }
rs_have_yq() { return 0; }
rs_rule_config_set() { echo "$2: $3"; }
"""

    def phase(self, name, off=(), old_crd=False, items=None, knob="", refuse="", first=":", data=None, annotation="", **env):
        """Run one phase with run_phase, after the commands in first, on an operator that takes 7 s. Returns its
        status, its reason and the ConfigMaps it left; then the exit restore must bring back the whole hub."""
        before = self.hub(off, old_crd, data, annotation)
        self.flag("mcoa")
        items = items or [managedcluster(HUB, name="the-hub"), managedcluster({"vendor": "AKS"}, name="aks"),
                          managedcluster(OCP, name="spoke"), managedcluster(OCP, name="spoke-2")]
        self.put("mcs.json", {"items": items})
        if knob:
            self.flag(knob)
        if refuse:
            self.put("refuse", refuse)
        result = self.bash(f"""trap e2e_on_exit EXIT
            under_test() {{ {name}; }}
            set +e; {first}; set -e; run_phase 0 "{name}" under_test
            case "${{RESULT_STATUSES[0]}}" in PASS) rc=0 ;; SKIP) rc=2 ;; *) rc=1 ;; esac
            jq -c .cms "$FAKE/hub.json" > "$FAKE/left.json"; rm -f "${{FAKE:?}}"/fail_* "${{FAKE:?}}/refuse"
            echo "RC=$rc|$PHASE_FAIL_REASON|$PHASE_SKIP_REASON" > "$FAKE/result"
            """, OPERATOR_DELAY="7", TIMEOUT_E2E_RECONCILE="30", TIMEOUT_ROLLOUT="5", **env)
        self.log = ANSI.sub("", result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0, self.log)
        self.out("SECONDS=999; hub_kube get mco observability")
        after = self.get("hub.json")
        for feature in after["analytics"].values():
            if not feature.get("namespaceBinding"):   # empty means not set
                feature.pop("namespaceBinding", None)
        after["annotation"] = annotation   # the mode stays as the phase left it
        self.assertEqual(after, before)
        self.assertEqual(self.get("mcs.json")["items"], items)
        self.assertEqual(self.created(), [])
        return (self.fake / "result").read_text().strip(), self.get("left.json")

    def created(self):
        """The namespaces and the legacy objects that are still on the hub."""
        return sorted(p.name for name in ("namespace_*", "legacy") for p in self.fake.glob(name))

    def test_a_feature_that_was_off_does_not_fail_a_phase(self):
        """Each phase turns on what it needs and waits for it, and the run turns it off again."""
        for name, off, old_crd in (("phase_0a", ("virtualization",), True), ("phase_1", self.KEYS, False),
                                   ("phase_6", self.KEYS, False), ("phase_7", self.KEYS, True),
                                   ("phase_8", self.KEYS, False), ("phase_9a", self.KEYS, False),
                                   ("phase_9b", self.KEYS, False), ("phase_9d", self.KEYS, False),
                                   ("phase_9e", self.KEYS, True), ("phase_10a", self.KEYS, False)):
            with self.subTest(phase=name, off=off, old_crd=old_crd):
                self.assertEqual(self.phase(name, off, old_crd)[0], "RC=0||", self.log)
        self.assertEqual(self.phase("phase_1", first="FORCE_MODE=mco")[0], "RC=0||", self.log)   # 5.x stays in MCOA mode

    def test_the_phases_of_217_pass(self):
        """In MCO mode, and after a switch from the other mode. Phases 11, 12 and 16 expect the features to be on."""
        for name, off, annotation, first in (
                ("phase_1", self.KEYS, "", ":"), ("phase_1", self.KEYS, "", "FORCE_MODE=mcoa"),
                ("phase_2a", self.KEYS, "", ":"), ("phase_2a", self.KEYS, "true", ":"), ("phase_2e", self.KEYS, "", ":"),
                ("phase_5", self.KEYS, "", ":"), ("phase_6", self.KEYS, "", ":"), ("phase_7", self.KEYS, "", ":"),
                ("phase_11", (), "", ":"), ("phase_11", (), "true", ":"), ("phase_12", (), "", ":"), ("phase_16", (), "", ":")):
            with self.subTest(phase=name, annotation=annotation, first=first):
                result, _ = self.phase(name, off, True, annotation=annotation, first=first, RS_RELEASE="2.17")
                self.assertEqual(result, "RC=0||", self.log)

    def test_a_phase_leaves_the_configmaps_as_they_were(self):
        """Not only the exit restore: the next phase starts from the original settings."""
        for name, old_crd in (("phase_7", True), ("phase_9e", True), ("phase_10a", False)):
            with self.subTest(phase=name):
                result, left = self.phase(name, old_crd=old_crd)
                self.assertEqual(result, "RC=0||", self.log)
                self.assertEqual(left, {cm: self.TUNED for cm in (self.CMS[:2] if old_crd else self.CMS)})

    def test_the_exit_removes_a_test_object_without_a_setting_to_put_back(self):
        self.hub()
        result = self.bash("""$KUBE_CLI create namespace rs-binding-test; ls "$FAKE"
            E2E_TEST_OBJECTS=("delete namespace rs-binding-test --ignore-not-found"); e2e_on_exit""")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("namespace_rs-binding-test", result.stdout)
        self.assertEqual(self.created(), [])

    def test_an_interrupted_phase_leaves_no_test_object(self):
        """Ctrl-C while the hub creates it: run_phase does not get to remove it, so the exit does."""
        items = [managedcluster(HUB, name="the-hub"), managedcluster(OCP, name="spoke")]
        for name, release, write in (
                ("phase_0a", "5.0", "apply -f -"), ("phase_2e", "2.17", "create namespace rs-binding-test"),
                ("phase_7", "5.0", '"testKey": "testValue"'), ("phase_8", "5.0", "rs-e2e-filter=selected"),
                ("phase_8", "5.0", "rs-e2e-filter: selected"), ("phase_9e", "5.0", "create namespace rs-binding-test")):
            with self.subTest(phase=name, write=write):
                before = self.hub(old_crd=True)
                self.flag("mcoa")
                self.put("mcs.json", {"items": items})
                result = self.bash(f"""interrupted_kube() {{
                        local rc=0
                        hub_kube "$@" || rc=$?
                        [[ "$*" != *"$WRITE"* ]] || {{ : > "$FAKE/interrupted"; kill -INT $$; }}
                        return $rc
                    }}
                    KUBE_CLI=interrupted_kube
                    trap e2e_on_exit EXIT; trap 'exit 130' INT
                    run_phase 0 {name} {name}""", WRITE=write, RS_RELEASE=release, OPERATOR_DELAY="7", TIMEOUT_E2E_RECONCILE="30")
                log = ANSI.sub("", result.stdout + result.stderr)
                self.assertEqual(result.returncode, 130, log)
                (self.fake / "interrupted").unlink()   # it exists, so the phase came to the write
                self.assertNotIn("[ERROR]", log)
                self.assertEqual(self.created(), [])
                self.assertEqual(self.get("mcs.json")["items"], items)
                self.assertEqual(self.get("hub.json")["cms"], before["cms"])
                self.assertEqual({f.get("namespaceBinding", "") for f in self.get("hub.json")["analytics"].values()}, {""})

    BASELINE = "Could not enable the right-sizing baseline"

    def refused(self, *rows):
        """A phase that could not change the hub must not judge what the change did."""
        for name, how, reason in rows:
            with self.subTest(phase=name, how=how):
                self.assertEqual(self.phase(name, **how)[0], f"RC=1|{reason}|", self.log)

    def test_a_refused_change_fails_phases_1_to_8(self):
        # The one read of phase 8 that only it makes.
        unreadable = 'ensure_rs_baseline() { patch_rs_baseline; : > "$FAKE/fail_get_configmap_rs-namespace-config"; }'
        self.refused(
                ("phase_1", {"knob": "fail_patch_mco"}, self.BASELINE),
                ("phase_6", {"knob": "fail_patch_mco"}, self.BASELINE),
                ("phase_7", {"knob": "fail_patch_configmap"}, "Could not update rs-namespace-config"),
                ("phase_7", {"refuse": '"testKey":null'}, "A test object could not be removed"),
                ("phase_8", {"first": unreadable}, "Could not read the placementConfiguration of rs-namespace-config"),
                ("phase_8", {"knob": "fail_patch_configmap"}, "Could not apply the placement filter to rs-namespace-config"),
                ("phase_8", {"refuse": "numberOfClusters"}, "2 assertion(s) failed"),   # to put the original back
                ("phase_8", {"knob": "fail_label_managedcluster"}, "Could not label ManagedCluster spoke"),
                ("phase_8", {"refuse": "rs-e2e-filter- "}, "A test object could not be removed"),
                ("phase_8", {"knob": "fail_get_managedcluster"}, "Could not list the ManagedClusters"))

    def test_a_refused_change_fails_phases_9_and_10(self):
        gate = "rs_eval_interval_gate() { return 0; }"
        self.refused(
                ("phase_9a", {"knob": "fail_patch_mco"}, "Could not disable namespace right-sizing"),
                ("phase_9c", {"refuse": '"enabled":false'}, "Could not disable right-sizing features"),
                ("phase_9d", {"knob": "fail_patch_mco"}, self.BASELINE),
                ("phase_9e", {"knob": "fail_patch_mco"}, self.BASELINE),
                ("phase_9e", {"refuse": "^delete namespace"}, "A test object could not be removed"),
                ("phase_9e", {"refuse": "namespaceBinding"}, "Could not change namespaceBinding"),
                ("phase_9e", {"refuse": 'namespaceBinding": ""'}, "1 assertion(s) failed during MCOA namespaceBinding change"),
                ("phase_10a", {"knob": "fail_patch_mco"}, self.BASELINE),
                ("phase_10a", {"refuse": "recommendationPercentage: 120"}, "Could not update rs-namespace-config"),
                ("phase_10d", {"first": gate, "refuse": '"enabled":false'}, "Could not disable namespace right-sizing"),
                ("phase_10d", {"first": gate, "refuse": r'"namespaceRightSizingRecommendation":\{"enabled":true'},
                 "Could not re-enable namespace right-sizing"))

    def test_a_refused_restore_is_named(self):
        """The reason of the phase only counts it. An [ERROR] line says what was not put back."""
        configmap = "Could not restore the captured {} of rs-{}-config\n"
        for name, how, reason, texts in (
                ("phase_8", {"refuse": "numberOfClusters"}, "2 assertion(s) failed",
                 [configmap.format("placementConfiguration", "namespace")]),
                ("phase_8", {"data": {"prometheusRuleConfig": "x: 1"}, "refuse": '"placementConfiguration": null'}, "2 assertion(s) failed",
                 [configmap.format("placementConfiguration", "namespace")]),
                ("phase_10a", {"refuse": "recommendationPercentage: 150"}, "3 assertion(s) failed for the ConfigMap change in MCOA mode",
                 [configmap.format("prometheusRuleConfig", cm) for cm in ("namespace", "workload", "pod")]),
                ("phase_10a", {"off": ("workload",), "refuse": r'"workloadRightSizingRecommendation":\{"enabled":false'},
                 "1 assertion(s) failed for the ConfigMap change in MCOA mode",
                 ["  Could not restore the captured workload and pod feature flags\n"])):
            with self.subTest(phase=name, how=how):
                self.assertEqual(self.phase(name, **how)[0], f"RC=1|{reason}|", self.log)
                for text in texts:
                    self.assertEqual(self.log.count("[ERROR] " + text), 1, self.log)

    def test_a_refused_change_fails_a_phase_of_217(self):
        to_mco, to_mcoa = "Failed to switch to MCO mode", "Failed to switch to MCOA mode"
        for name, annotation, refuse, reason in (
                ("FORCE_MODE=mcoa; phase_1", "", "capable=true", "Failed to switch to mcoa mode"),
                ("phase_2a", "true", "capable-", to_mco), ("phase_2c", "", '"enabled":false', "Could not disable right-sizing features"),
                ("phase_2e", "", "namespaceBinding", "Could not change namespaceBinding"),
                ("phase_2e", "", 'namespaceBinding": ""', "7 assertion(s) failed during namespaceBinding change"),
                ("phase_5", "", "capable=true", to_mcoa), ("phase_6", "", "capable=true", to_mcoa),
                ("phase_11", "true", "capable-", to_mco), ("phase_12", "", "capable=v99", "Could not set the annotation to v99"),
                ("phase_12", "", "capable-", to_mco), ("phase_16", "", "capable=true", to_mcoa),
                ("phase_16", "", "capable-", to_mco)):
            with self.subTest(phase=name, refuse=refuse):
                result, _ = self.phase(name, old_crd=True, annotation=annotation, refuse=refuse, RS_RELEASE="2.17")
                self.assertEqual(result, f"RC=1|{reason}|", self.log)

    def test_phase_8_labels_an_openshift_spoke_only(self):
        """The hub is the cluster labelled local-cluster=true, whatever its name is. The
        original placement is back when the phase ends."""
        result, left = self.phase("phase_8")
        self.assertEqual(result, "RC=0||", self.log)
        self.assertEqual(left, {cm: self.TUNED for cm in self.CMS})
        self.assertIn("Namespace filter: only spoke (was: the-hub spoke spoke-2)", self.log)
        self.assertEqual({c.split()[2] for c in self.calls() if c.startswith("label")}, {"spoke"})
        result, _ = self.phase("phase_8", items=[managedcluster(HUB, name="the-hub"), managedcluster({"vendor": "AKS"}, name="aks")])
        self.assertEqual(result, "RC=2||No OpenShift spoke available")
        self.assertFalse([c for c in self.calls() if c.split()[0] in ("label", "patch")])

    def test_phase_8_puts_back_the_placement_it_found(self):
        """After an earlier phase turned the feature off and on that is the default, not the original of the run."""
        result, left = self.phase("phase_8", first="patch_rs_all_off; sleep 9; patch_rs_baseline; sleep 9",
                                  data=dict(self.TUNED, placementConfiguration=self.LOCAL_ONLY))
        self.assertEqual(result, "RC=0||", self.log)
        self.assertIn("Original placement restored: the-hub spoke spoke-2", self.log)
        self.assertEqual(left["rs-namespace-config"]["placementConfiguration"], "spec: {}\n")

    def test_phase_3_says_when_it_checked_no_spoke(self):
        """No context is named like a managed cluster. In bash 3.2 an empty array is unbound."""
        self.put("mcs.json", {"items": [managedcluster(HUB, name="the-hub"), managedcluster(OCP, name="spoke")]})
        for context, text, note in (
                ("spoke", "Spoke spoke: 1 RS PrometheusRule(s)", ""),
                ("a", "No reachable spoke context is named like a ManagedCluster",
                 "spoke PrometheusRules not checked (no reachable context named like a ManagedCluster)")):
            with self.subTest(context=context):
                self.hub(old_crd=True)
                out = self.out('rc=0; phase_3 || rc=$?; echo "rc=$rc|$PHASE_FAIL_REASON|$PHASE_PASS_NOTE"',
                               RS_RELEASE="2.17", NAMESPACE_SPOKE_CONTEXT=context, VM_SPOKE_CONTEXT="b")
                self.assertIn(text, out)
                self.assertEqual(out.splitlines()[-1], "rc=0||" + note)

    def uninstall(self, phases, *knobs, off=()):
        """Run phases 13 and 14 on ACM 2.17, then the exit. Returns its status, its output and what was
        run of setup-observability."""
        self.put("mcs.json", {"items": [managedcluster(HUB, name="the-hub"), managedcluster(OCP, name="spoke")]})
        self.hub(off, old_crd=True)
        for knob in ("mcoa", *knobs):
            self.flag(knob)
        result = self.bash("""trap e2e_on_exit EXIT
            for p in $PHASES; do rc=0; "phase_$p" || rc=$?; echo "phase $p: rc=$rc $PHASE_FAIL_REASON"; done""",
                           PHASES=phases, RS_RELEASE="2.17", OPERATOR_DELAY="7", TIMEOUT_E2E_RECONCILE="30",
                           TIMEOUT_RS_CLEANUP="10")
        for knob in ("gone_mco", *knobs):
            (self.fake / knob).unlink(missing_ok=True)
        ran = [c.split()[1] for c in self.calls() if c.startswith("setup-observability")]
        return result.returncode, ANSI.sub("", result.stdout + result.stderr), ran

    def test_phases_13_and_14_print_the_settings_they_delete(self):
        """The flags and the ConfigMaps go with the MCO CR. The new CR that phase 14 installs has the defaults."""
        for phases, knob, runs in (("13", "none", ["uninstall"]), ("14", "none", ["uninstall", "install", "uninstall"]),
                                   ("13 14", "none", ["uninstall", "install", "uninstall"]),
                                   ("14", "drop_get_mco", ["uninstall", "install", "uninstall"])):
            with self.subTest(phases=phases, knob=knob):
                status, log, ran = self.uninstall(phases, knob, off=("virtualization",))
                self.assertEqual((status, ran), (0, runs), log)
                for phase in phases.split():
                    self.assertIn(f"phase {phase}: rc=0 \n", log)
                self.assertIn("There is no MCO CR observability", log)
                self.assertIn("Original flags: namespace=true virtualization=false", log)
                self.assertNotIn("Original rs-virt-config", log)   # the first CR had none
                self.assertIn("Original rs-namespace-config (prometheusRuleConfig, then placementConfiguration):\n"
                              "      recommendationPercentage: 150\n      ---\n      spec:\n        numberOfClusters: 2", log)

    def test_phases_13_and_14_delete_nothing_they_could_not_read(self):
        for phase in ("13", "14"):
            with self.subTest(phase=phase):
                _, log, ran = self.uninstall(phase, "fail_get_configmap")
                self.assertIn(f"phase {phase}: rc=1 Could not read the original right-sizing settings\n", log)
                self.assertEqual(ran, [])

    def test_phase_14_does_not_take_a_failed_read_for_a_removed_addon(self):
        for knob, count, text in (   # the unreadable list also fails both rule counts
                ("fail_get_managedcluster", 3, "Could not list the ManagedClusters — their MCAs were not checked"),
                ("fail_get_managedclusteraddon", 2, "still exists in spoke, or it could not be read"),
                ("none", 1, "still exists in spoke, or it could not be read")):
            with self.subTest(knob=knob):
                if knob == "none":   # nothing fails, but the addon stays
                    self.put("mca_spoke.json", addon())
                _, log, _ = self.uninstall("14", knob)
                self.assertIn(text, log)
                self.assertIn(f"phase 14: rc=1 {count} assertion(s) failed before or after the MCOA uninstall\n", log)

    def test_the_reason_blames_no_single_check(self):
        """Several checks count into it, or a failed read, and the [ERROR] lines above it name what failed."""
        for name, first, reason in (
                ("phase_4", "restore_rs_rule_config() { return 1; }",
                 "2 assertion(s) failed for the ConfigMap change in MCO mode"),
                ("phase_10a", "restore_rs_rule_config() { return 1; }",
                 "1 assertion(s) failed for the ConfigMap change in MCOA mode"),
                ("phase_7", ': > "$FAKE/fail_get_policy"',
                 "Policy already exists, or could not be read — test precondition not met"),
                ("phase_7", 'patch_rs_config_data() { : > "$FAKE/fail_get_policy"; }',
                 "A Policy or PlacementBinding exists after the ConfigMap change, or could not be read"),
                ("phase_13", "verify_all_rs_resources_deleted() { return 1; }",
                 "Right-sizing resources remain after the uninstall, or could not be read"),
                ("phase_11", ': > "$FAKE/fail_get_policy"', "2 assertion(s) failed after the MCOA->MCO switch"),
                ("phase_16", ': > "$FAKE/fail_get_policy"', "3 assertion(s) failed during the switch to MCOA mode and back"),
                ("phase_4a", "verify_adc_delegation() { return 1; }",
                 "1 assertion(s) failed in MCO mode with incident detection on")):
            with self.subTest(phase=name):
                self.put("mcs.json", {"items": [managedcluster(HUB, name="the-hub"), managedcluster(OCP, name="spoke")]})
                self.hub(old_crd=True)
                self.flag("mcoa")
                out = self.out(f'{first}; rc=0; {name} || rc=$?; echo "rc=$rc|$PHASE_FAIL_REASON"', RS_RELEASE="2.17")
                self.assertEqual(out.splitlines()[-1], "rc=1|" + reason, out)
                for flag in ("fail_get_policy", "gone_mco"):   # phase 13 deletes the MCO CR
                    (self.fake / flag).unlink(missing_ok=True)

    def test_phase_10c_expects_the_interval_the_configmap_had(self):
        """After an earlier phase turned the feature off and on, that is the default and not the original of
        the run. MCOA is not simulated here: each wait passes, and is logged with the value it waited for."""
        stubs = """
            rs_eval_interval_gate() { return 0; }
            mcoa_log_contains() { return 0; }
            mcoa_manifestwork_rule_has_intervals() { return 0; }
            wait_rs_config_value() { echo "wait for $*" >> "$FAKE/calls"; }
            rs_rule_config_get() { sed -n "s/^$2: //p" <<< "$1"; }
            rs_rule_config_unset() { grep -v "^$2: " <<< "$1" || true; }
            rs_rule_config_set() { rs_rule_config_unset "$1" "$2"; echo "$2: $3"; }
        """
        data = dict(self.TUNED, prometheusRuleConfig="recommendationPercentage: 150\nevaluationInterval: 15m\n")
        for first, interval in ((":", "15m"), ("patch_rs_all_off; sleep 9; patch_rs_baseline; sleep 9", "5m")):
            with self.subTest(first=first):
                result, _ = self.phase("phase_10c", first=stubs + first, data=data)
                self.assertEqual(result, "RC=0||", self.log)
                self.assertIn(f"wait for rs-virt-config evaluationInterval {interval}", self.calls())

    def test_phase_4a_puts_incident_detection_back(self):
        """Also when the run stops inside the phase, here in its one sleep of 30 s."""
        script = """sleep() { SECONDS=$((SECONDS + ${1%.*})); [[ "$1" != "$STOP_AT" ]] || kill -TERM $$; }
            ensure_mode() { [[ ! -e "$FAKE/later" ]] || mv "$FAKE/later" "$FAKE/fail_get_mco"; }   # it could still read the CR
            trap e2e_on_exit EXIT; trap 'exit 143' TERM
            rc=0; phase_4a || rc=$?; echo "RC=$rc|$PHASE_FAIL_REASON"; exit "$rc" """
        self.flag("mcoa")
        self.put("mcs.json", {"items": [managedcluster(HUB, name="the-hub"), managedcluster(OCP, name="spoke")]})
        for before, stop_at, knob, refuse, status, text, after in (
                (None, "", "none", "", 0, "RC=0|\n", False), (True, "", "none", "", 0, "RC=0|\n", True),
                (False, "30", "none", "", 143, "Restoring the original right-sizing state", False),
                (False, "", "later", "", 1, "RC=1|Could not read the original incidentDetection setting\n", False),
                (False, "", "refuse", r'"incidentDetection":\{"enabled":true', 1, "RC=1|Could not turn incident detection on\n", False),
                (False, "", "refuse", r'"incidentDetection":\{"enabled":false', 1,
                 "RC=1|Could not set incidentDetection back to false\n", True)):
            with self.subTest(before=before, stop_at=stop_at, knob=knob, refuse=refuse):
                hub = self.hub(old_crd=True)
                if before is not None:
                    hub["analytics"]["incidentDetection"] = {"enabled": before}
                    self.put("hub.json", hub)
                self.put(knob, refuse)
                result = self.bash(script, RS_RELEASE="2.17", STOP_AT=stop_at)
                for flag in (knob, "fail_get_mco"):
                    (self.fake / flag).unlink(missing_ok=True)
                log = ANSI.sub("", result.stdout + result.stderr)
                self.assertEqual(result.returncode, status, log)
                self.assertIn(text, log)
                self.assertEqual(self.get("hub.json")["analytics"]["incidentDetection"], {"enabled": after})
                # Refused again at the exit: then the original value is printed.
                for line in ("[ERROR] Could not set incidentDetection back to false\n", "Original incidentDetection: false\n"):
                    self.assertEqual(line in log, after is True and before is False, log)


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

    def test_a_phase_removes_the_test_objects_it_added(self):
        """One that could not be removed stays noted for the exit. It fails its own phase, and no later one."""
        script = (
            'remover() { echo "$*" >> "$FAKE/calls"; [[ "$*" != *stuck* ]] || { echo "Error: refused" >&2; return 1; }; }\n'
            'KUBE_CLI=remover; SELECTED_PHASES=9\n'
            'phase_a() { E2E_TEST_OBJECTS+=("delete namespace stuck" "delete namespace one"); }\n'
            'phase_b() { :; }\n'
            'phase_c() { E2E_TEST_OBJECTS+=("delete namespace two"); }\n'
            'run_phase "9a" "A" phase_a; run_phase "9b" "B" phase_b; run_phase "9c" "C" phase_c\n'
            'for i in "${!RESULT_IDS[@]}"; do echo "${RESULT_IDS[$i]}|${RESULT_STATUSES[$i]}|${RESULT_NOTES[$i]}"; done\n'
            'printf "left: %s\\n" "${E2E_TEST_OBJECTS[@]}"\n')
        self.assertEqual(self.out(script).splitlines()[-4:], [
            "9a|FAIL|A test object could not be removed", "9b|PASS|", "9c|PASS|", "left: delete namespace stuck"])
        self.assertEqual(self.calls(), ["delete namespace stuck", "delete namespace one", "delete namespace two"])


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

    def test_waits_for_an_addon_that_an_earlier_phase_had_removed(self):
        """MCOA replaces it up to a minute after the flags are back. The override must not come before that."""
        self.put("mcas.json", terminating_addons("spoke"))
        self.script = """sleep() {
                SECONDS=$((SECONDS + ${1%.*}))
                if (( SECONDS >= 40 )) && [[ -e "$FAKE/mcas.json" ]]; then
                    rm -f "${FAKE:?}/mcas.json"
                    echo "addon replaced" >> "$FAKE/calls"
                fi
            }
            """ + PhaseTests.script
        rc, _, fail, log = self.run_phase(TIMEOUT_MCA_STABLE="5")
        self.assertEqual(rc, "RC=0", fail + "\n" + log)
        order = [c for c in self.calls() if c.startswith(("patch", "addon replaced"))]
        self.assertEqual(order[:2], ["patch_rs_features true true", "addon replaced"], order)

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
