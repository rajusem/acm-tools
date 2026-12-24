#!/bin/bash
# =============================================================================
# Common library for ACM Tools
# =============================================================================
# Source this file from any tool script:
#   SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
#   source "$SCRIPT_DIR/../lib/common.sh"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

# Logging
log_info()    { echo -e "${BLUE}[INFO]${NC} $*"; }
log_success() { echo -e "${GREEN}[OK]${NC} $*"; }
log_warn()    { echo -e "${YELLOW}[WARN]${NC} $*"; }
log_error()   { echo -e "${RED}[ERROR]${NC} $*" >&2; }
log_step()    { echo -e "${CYAN}==> ${BOLD}$*${NC}"; }
log_substep() { echo -e "    ${BLUE}-> $*${NC}"; }

# Print the API URL of the current cluster, "unknown" when it cannot be read. awk reads
# to the end: after `head -1` the client can fail on its next line (SIGPIPE).
cluster_api_url() {
    local url
    url=$($KUBE_CLI cluster-info --request-timeout=10s 2>/dev/null | awk 'NR==1 {print $NF}') || url=""
    echo "${url:-unknown}"
}

# Print the cluster this script will act on. Call after init_hub_context so
# ACM_NAMESPACE has been detected. Logs to stdout (status banners, not captured).
log_target_cluster() {
    local context
    context=$($KUBE_CLI config current-context 2>/dev/null || echo "unknown")
    echo -e "${BOLD}Target Cluster:${NC} $(cluster_api_url)"
    echo -e "${BOLD}Context:${NC}        $context"
    echo -e "${BOLD}ACM Namespace:${NC}  $ACM_NAMESPACE"
    echo ""
}

# Separator
print_separator() {
    echo -e "${CYAN}$(printf '%.0s─' {1..60})${NC}"
}

# Load configuration
load_config() {
    local tools_root
    tools_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    if [[ -f "$tools_root/config.sh" ]]; then
        source "$tools_root/config.sh"
    fi
}

# Ensure oc/kubectl is available
ensure_cli() {
    if command -v oc &>/dev/null; then
        KUBE_CLI="oc"
    elif command -v kubectl &>/dev/null; then
        KUBE_CLI="kubectl"
    else
        log_error "Neither 'oc' nor 'kubectl' found in PATH"
        exit 1
    fi
}

# Check cluster connectivity
check_cluster_connection() {
    local context
    context=$($KUBE_CLI config current-context 2>/dev/null || echo "")
    if [[ -z "$context" ]]; then
        log_error "No active kubeconfig context. Log in to a cluster first."
        exit 1
    fi
    if ! $KUBE_CLI cluster-info &>/dev/null; then
        log_error "Cannot connect to cluster (context: $context)"
        log_error "The cluster may be hibernating, unreachable, or credentials may have expired."
        log_info "Try: $KUBE_CLI cluster-info"
        exit 1
    fi
}

# Switch context with validation
switch_context() {
    local ctx="$1"
    if ! $KUBE_CLI config use-context "$ctx" &>/dev/null; then
        log_error "Failed to switch to context: $ctx"
        log_info "Available contexts:"
        $KUBE_CLI config get-contexts -o name 2>/dev/null | sed 's/^/  /'
        return 1
    fi
    return 0
}

# Wait with a countdown message
wait_with_message() {
    local seconds=$1
    local message="${2:-Waiting}"
    for ((i=seconds; i>0; i--)); do
        printf "\r  ${BLUE}%s (%ds remaining)...${NC}  " "$message" "$i" >&2
        sleep 1
    done
    printf "\r%-80s\r" " " >&2
}

# Retry a command on transient API server errors (connection lost, timeout, etc.)
# Usage: kube_retry <command...>
# Retries up to 3 times with exponential backoff (2s, 4s, 8s) when stderr contains
# transient error patterns. Prints the stdout of the last try only, when it has ended
# (safe in pipes): a list read with -o json prints an empty list before it fails, and
# the caller would get two JSON documents. So a long command such as rollout status
# shows no progress while it runs.
# A command with "-f -" gets the same stdin on every try: the first try uses it up.
# Returns: the code of the last try; 1 also when mktemp fails.
kube_retry() {
    local max_retries=3 attempt=0 rc=0 out="" reads_stdin=false input=""
    local stderr_file
    stderr_file=$(mktemp) || return 1
    if [[ " $* " == *" -f - "* ]]; then
        reads_stdin=true
        input=$(cat)
    fi
    while true; do
        rc=0
        if [[ "$reads_stdin" == "true" ]]; then
            out=$("$@" 2>"$stderr_file" <<< "$input") || rc=$?
        else
            out=$("$@" 2>"$stderr_file") || rc=$?
        fi
        if [[ $rc -ne 0 ]] && grep -qE 'connection lost|request canceled|Client\.Timeout|connection refused|was refused|TLS handshake timeout|unexpected EOF|server unavailable|transport is closing|connection reset|context deadline exceeded' "$stderr_file" 2>/dev/null; then
            attempt=$((attempt + 1))
            if [[ $attempt -le $max_retries ]]; then
                local delay=$((2 ** attempt))
                log_warn "Transient API error (attempt $attempt/$max_retries), retrying in ${delay}s..." >&2
                sleep "$delay"
                continue
            fi
        fi
        [[ -z "$out" ]] || printf '%s\n' "$out"
        cat "$stderr_file" >&2
        rm -f "$stderr_file"
        return $rc
    done
}

# Check if a resource exists. A failed read counts as "does not exist", so before a
# write or a delete ask not_resource_exists instead, and before telling the user that
# something is missing ask resource_state.
# Args: type, name, optional namespace.
# Returns: 0 it exists; non-zero it does not, or the read failed.
resource_exists() {
    local type="$1" name="$2" namespace="${3:-}"
    if [[ -n "$namespace" ]]; then
        $KUBE_CLI get "$type" "$name" -n "$namespace" &>/dev/null
    else
        $KUBE_CLI get "$type" "$name" &>/dev/null
    fi
}

# Whether a resource is there, with a failed read as an answer of its own.
# Args: type, name (-A: any object of the type), optional namespace.
# Stdout: present; absent (the read worked and found nothing, or the type has no CRD, as
#   Policy when ACM runs without GRC); or unreadable.
resource_state() {
    local out
    if out=$(kube_retry $KUBE_CLI get "$1" "$2" ${3:+-n "$3"} --ignore-not-found -o name \
            --request-timeout=15s 2>/dev/null); then
        if [[ -n "$out" ]]; then echo "present"; else echo "absent"; fi
        return 0
    fi
    out=$($KUBE_CLI get "$1" "$2" ${3:+-n "$3"} --request-timeout=15s 2>&1 >/dev/null) || true
    if [[ "$out" == *"doesn't have a resource type"* ]]; then echo "absent"; else echo "unreadable"; fi
}

# Whether a resource does not exist (resource_state says absent). Not `! resource_exists`,
# which would take a failed read for "does not exist".
# Args: type, name, optional namespace.
# Returns: 0 it does not exist; 1 it exists, or the read failed.
not_resource_exists() {
    [[ "$(resource_state "$@")" == "absent" ]]
}

# managed_cluster_rows prints one line per ManagedCluster for the status commands: name,
# hub accepted, available, joined, created. Not the default table by column number: an
# empty cell there (a cluster without a URL) shifts the rest. No rows while ACM is still
# installing (no CRD). Returns 1 with an error when the clusters could not be read.
managed_cluster_rows() {
    local err columns='NAME:.metadata.name,ACCEPTED:.spec.hubAcceptsClient'
    columns+=',AVAILABLE:.status.conditions[?(@.type=="ManagedClusterConditionAvailable")].status'
    columns+=',JOINED:.status.conditions[?(@.type=="ManagedClusterJoined")].status'
    columns+=',CREATED:.metadata.creationTimestamp'
    if ! { err=$(kube_retry $KUBE_CLI get managedcluster --no-headers -o custom-columns="$columns" \
            --request-timeout=15s 2>&1 >&3); } 3>&1; then
        [[ "$err" != *"doesn't have a resource type"* ]] || return 0
        log_error "Could not read the ManagedClusters: $err"
        return 1
    fi
}

# Get a jsonpath value from a resource
get_resource_field() {
    local type="$1" name="$2" namespace="${3:-}" jsonpath="$4"
    if [[ -n "$namespace" ]]; then
        $KUBE_CLI get "$type" "$name" -n "$namespace" -o jsonpath="$jsonpath" 2>/dev/null
    else
        $KUBE_CLI get "$type" "$name" -o jsonpath="$jsonpath" 2>/dev/null
    fi
}

# Confirm action (returns 0 for yes).
# Non-interactive / CI: set ACM_TOOLS_YES=true or pass --yes / --force-import.
confirm() {
    local message="${1:-Continue?}"
    local response
    if [[ "${ACM_TOOLS_YES:-}" == "true" ]]; then
        log_info "$message [yes]"
        return 0
    fi
    if [[ -t 0 ]]; then
        read -rp "$(echo -e "${YELLOW}$message [y/N]: ${NC}")" response
    else
        # Non-interactive stdin: honor piped input (the `echo "y" | ...` idiom that
        # rs-e2e and the documented recovery commands rely on), but fail loudly on
        # empty/EOF stdin so CI can't silently proceed or hang. Pass --yes /
        # --force-import (ACM_TOOLS_YES=true) for unattended runs.
        if ! read -r response; then
            log_error "$message — non-interactive stdin with no input; pass --yes or --force-import"
            return 1
        fi
    fi
    [[ "$response" =~ ^[Yy]$ ]]
}

# Common constants
MCO_NAME="observability"
MCOA_NAME="multicluster-observability-addon"
MCOA_DEPLOY="multicluster-observability-addon-manager"
MCOA_MW_PATTERN="addon-multicluster-observability-addon-deploy"
OBS_NAMESPACE="open-cluster-management-observability"
ACM_NAMESPACE="open-cluster-management"
GLOBAL_SET_NAMESPACE="open-cluster-management-global-set"
# Where the Cluster Observability Operator (COO) can live: MCOA installs it in the first
# namespace, an older or manual install can be in the second.
COO_NAMESPACES="openshift-cluster-observability-operator openshift-operators"
RS_ANNOTATION="observability.open-cluster-management.io/right-sizing-capable"
ANALYTICS_NAMESPACE="observability-analytics"

# Workload and pod right-sizing. Present on MCO CRDs from ACM 5.1 and main.
# Absent on ACM 2.16, 2.17, and 5.0. MCOA owns the ConfigMaps and
# PrometheusRules (no Policy resources).
RS_WORKLOAD_CONFIGMAP="rs-workload-config"
RS_POD_CONFIGMAP="rs-pod-config"
RS_WORKLOAD_PROMETHEUSRULE="acm-rs-workload-prometheus-rules"
RS_POD_PROMETHEUSRULE="acm-rs-pod-prometheus-rules"
RS_WORKLOAD_DASHBOARDS=(acm-rs-workload-overview acm-rs-workload-detail)
RS_POD_DASHBOARDS=(acm-rs-pod-overview acm-rs-pod-detail)

# rs_expected_dashboards ns virt workload pod
# namespace=1, virtualization=3, workload=2, pod=2. GPU is not included.
rs_expected_dashboards() {
    local n=0
    [[ "${1:-}" == "true" ]] && n=$((n + 1))
    [[ "${2:-}" == "true" ]] && n=$((n + 3))
    [[ "${3:-}" == "true" ]] && n=$((n + 2))
    [[ "${4:-}" == "true" ]] && n=$((n + 2))
    echo "$n"
}

# rs_missing_dashboards ns virt workload pod prints every dashboard required by the
# enabled features that the hub does not have. Extra leftover dashboards do not count.
# Returns 1 when the dashboards could not be read.
rs_missing_dashboards() {
    local ns="$1" virt="$2" wl="$3" pod="$4" have db
    local -a names=()
    [[ "$ns" == "true" ]] && names+=("acm-rs-namespace-overview")
    if [[ "$virt" == "true" ]]; then
        names+=("acm-rightsizing-openshift-virtualization" "acm-rightsizing-vm-overestimation" "acm-rightsizing-vm-underestimation")
    fi
    [[ "$wl" == "true" ]] && names+=("${RS_WORKLOAD_DASHBOARDS[@]}")
    [[ "$pod" == "true" ]] && names+=("${RS_POD_DASHBOARDS[@]}")
    have=$(kube_retry $KUBE_CLI get persesdashboard -n "$ANALYTICS_NAMESPACE" \
        -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' --request-timeout=10s 2>/dev/null) || return 1
    for db in ${names[@]+"${names[@]}"}; do
        grep -Fx "$db" <<< "$have" >/dev/null || echo "$db"
    done
}

# rs_expected_dashboards_present succeeds when none of them is missing.
rs_expected_dashboards_present() {
    local missing
    missing=$(rs_missing_dashboards "$@") && [[ -z "$missing" ]]
}

# count_managed_rs_dashboards prints how many namespace, virtualization,
# workload, and pod Perses dashboards exist. The GPU dashboard is omitted
# because enable/disable does not manage it, and it must not fill the count.
count_managed_rs_dashboards() {
    local lines filtered
    lines=$($KUBE_CLI get persesdashboard -n "$ANALYTICS_NAMESPACE" --no-headers 2>/dev/null \
        | grep -E 'acm-rs|acm-rightsizing' || true)
    [[ -z "${lines//[[:space:]]/}" ]] && { echo 0; return 0; }
    filtered=$(printf '%s\n' "$lines" | grep -v 'acm-rs-gpu' || true)
    [[ -z "${filtered//[[:space:]]/}" ]] && { echo 0; return 0; }
    printf '%s\n' "$filtered" | wc -l | tr -d ' '
}

# workload_pod_rs_supported — whether the hub MCO CRD has workload right-sizing.
# A missing field is cached for this process. API and connection errors are not,
# so a blip cannot hide the feature for the rest of the run.
# Returns: 0 the field exists; 1 the CRD does not have it; 2 the CRD could not
#   be read. Callers that change cluster state must stop on 2.
workload_pod_rs_supported() {
    case "${_WORKLOAD_POD_RS_SUPPORTED:-}" in
        yes) return 0 ;;
        no)  return 1 ;;
    esac
    local out rc=0
    out=$($KUBE_CLI explain mco.spec.capabilities.platform.analytics.workloadRightSizingRecommendation \
            --request-timeout=10s 2>&1) || rc=$?
    if [[ $rc -eq 0 ]]; then
        _WORKLOAD_POD_RS_SUPPORTED=yes
        return 0
    fi
    if [[ "$out" == *"does not exist"* || "$out" == *"not found"* || "$out" == *"doesn't have a resource type"* || "$out" == *"could not find the requested resource"* ]]; then
        _WORKLOAD_POD_RS_SUPPORTED=no
        return 1
    fi
    if [[ "${_WORKLOAD_POD_RS_EXPLAIN_WARNED:-}" != "yes" ]]; then
        _WORKLOAD_POD_RS_EXPLAIN_WARNED=yes
        log_warn "Could not read the MCO CRD for workload right-sizing" >&2
    fi
    return 2
}

# patch_mco_analytics_flags namespace=true virtualization=false [workload=true] [pod=false]
# Only the keys passed are written. Workload and pod are rejected when the CRD lacks them.
patch_mco_analytics_flags() {
    local parts=() arg key val
    for arg in "$@"; do
        key="${arg%%=*}"
        val="${arg#*=}"
        [[ "$val" == "true" || "$val" == "false" ]] || {
            log_error "Right-sizing flag $key must be true or false (got '$val')"
            return 1
        }
        case "$key" in
            namespace)      parts+=("\"namespaceRightSizingRecommendation\":{\"enabled\":${val}}") ;;
            virtualization) parts+=("\"virtualizationRightSizingRecommendation\":{\"enabled\":${val}}") ;;
            workload|pod)
                local support_rc=0
                workload_pod_rs_supported || support_rc=$?
                if [[ $support_rc -eq 2 ]]; then
                    log_error "Could not tell whether this MCO CRD has ${key} right-sizing"
                    return 1
                fi
                if [[ $support_rc -ne 0 ]]; then
                    log_error "This MCO CRD does not have ${key} right-sizing"
                    return 1
                fi
                if [[ "$key" == "workload" ]]; then
                    parts+=("\"workloadRightSizingRecommendation\":{\"enabled\":${val}}")
                else
                    parts+=("\"podRightSizingRecommendation\":{\"enabled\":${val}}")
                fi
                ;;
            *) log_error "Unknown right-sizing flag: $key"; return 1 ;;
        esac
    done
    [[ ${#parts[@]} -gt 0 ]] || { log_error "patch_mco_analytics_flags: no flags"; return 1; }
    local joined
    joined=$(IFS=,; echo "${parts[*]}")
    kube_retry $KUBE_CLI patch mco "$MCO_NAME" --type=merge -p \
        "{\"spec\":{\"capabilities\":{\"platform\":{\"analytics\":{${joined}}}}}}"
}

# detect_acm_namespace — finds the MCH namespace dynamically.
# Users can install MCH in any namespace (e.g., "ocm" instead of "open-cluster-management").
# Must be called after switch_context to hub (so it queries the hub, not whatever was active).
# ACM_NAMESPACE keeps its default without an MCH, and when they cannot be listed.
detect_acm_namespace() {
    local namespaces count
    namespaces=$(kube_retry $KUBE_CLI get mch -A --no-headers \
        -o jsonpath='{range .items[*]}{.metadata.namespace}{"\n"}{end}' \
        --request-timeout=10s 2>/dev/null) || namespaces=""
    [[ -z "$namespaces" ]] && return
    ACM_NAMESPACE="${namespaces%%$'\n'*}"
    count=$(echo "$namespaces" | wc -l | tr -d ' ')
    if [[ "$count" -gt 1 ]]; then
        log_warn "Multiple MCH CRs found ($count); using the one in the namespace $ACM_NAMESPACE" >&2
    fi
}

# RS_RELEASE: set by --release flag, inherited from parent via export, or auto-detected.
# The "${RS_RELEASE:-}" form is required for set -euo pipefail — referencing an unset
# variable would exit immediately; this form preserves any value exported by a parent
# process (e.g. rs-e2e → setup-observability) while defaulting to empty if unset.
RS_RELEASE="${RS_RELEASE:-}"
RS_MCH_VERSION="${RS_MCH_VERSION:-}"

# detect_release — sets RS_RELEASE from MCH status.currentVersion, and
# RS_MCH_VERSION to that exact version (release_at_least compares it).
# Any 5.x MCH maps to RS_RELEASE=5.0; an unrecognized version, or no MCH, defaults to
# 2.17 with a warning.
# Short-circuits if RS_RELEASE already set (--release flag or parent export wins):
# RS_MCH_VERSION is then empty, and an unrecognized RS_RELEASE exits 1.
# Returns: 0 set; 1 the MCH could not be read (logged, nothing set). With 2.17 instead,
#   the tools would take an ACM 5.x hub for one in MCO mode.
# Exports RS_RELEASE and RS_MCH_VERSION so subprocess calls (setup-observability,
# rs-mode-switch) inherit.
# Must be called after init_acm_tools() (needs $KUBE_CLI).
detect_release() {
    # An explicit --release is intentionally only a coarse behaviour token.
    # There is no exact MCH version to compare in this path.
    RS_MCH_VERSION=""
    if [[ -n "$RS_RELEASE" ]]; then
        [[ "$RS_RELEASE" =~ ^(2\.16|2\.17|5\.0|5\.1)$ ]] || {
            log_error "Inherited RS_RELEASE='$RS_RELEASE' is not a recognized release — set --release or unset RS_RELEASE"
            exit 1
        }
        export RS_RELEASE RS_MCH_VERSION; return
    fi
    local version major minor
    # In every namespace: ACM_NAMESPACE is a guess when detect_acm_namespace could not list them.
    if ! version=$(kube_retry $KUBE_CLI get mch -A \
            -o jsonpath='{range .items[*]}{.status.currentVersion}{"\n"}{end}' \
            --request-timeout=15s 2>/dev/null) && ! not_resource_exists mch -A; then
        log_error "Could not read the MultiClusterHub, so the ACM release is not known. Try again, or set RS_RELEASE to 2.16, 2.17, 5.0 or 5.1"
        return 1
    fi
    version="${version%%$'\n'*}"
    RS_MCH_VERSION="$version"
    major=$(echo "$version" | cut -d. -f1)
    minor=$(echo "$version" | cut -d. -f2)
    if   [[ "$major" == "5"  ]];                    then RS_RELEASE="5.0"
    elif [[ "$major" == "2" && "$minor" == "17" ]]; then RS_RELEASE="2.17"
    elif [[ "$major" == "2" && "$minor" == "16" ]]; then RS_RELEASE="2.16"
    else
        log_warn "MCH version '${version:-<not found>}' not recognized — defaulting to 2.17; use --release to override"
        RS_RELEASE="2.17"
    fi
    export RS_RELEASE RS_MCH_VERSION
    log_info "Release: $RS_RELEASE (auto-detected from MCH $version)"
}

# Compare the exact MCH version fetched by detect_release (RS_MCH_VERSION)
# with a required major.minor, e.g. release_at_least 5.1.
# Return 0 when the exact MCH major/minor meets the requirement.
# Return 1 when it is older, unavailable, or unparseable.
release_at_least() {
    local required="$1" version_major version_minor required_major required_minor

    [[ "$required" =~ ^([0-9]+)\.([0-9]+)$ ]] || return 1
    required_major="${BASH_REMATCH[1]}"
    required_minor="${BASH_REMATCH[2]}"
    [[ "$RS_MCH_VERSION" =~ ^([0-9]+)\.([0-9]+)(\.[0-9]+)?([+-].*)?$ ]] || return 1
    version_major="${BASH_REMATCH[1]}"
    version_minor="${BASH_REMATCH[2]}"

    if (( 10#$version_major > 10#$required_major )); then
        return 0
    fi
    if (( 10#$version_major < 10#$required_major )); then
        return 1
    fi
    (( 10#$version_minor >= 10#$required_minor ))
}

# --- Right-sizing prometheusRuleConfig helpers -------------------------------
# MCOA stores prometheusRuleConfig as YAML; older configurations may be JSON.
# JSON is read with jq alone. YAML needs yq v4, which README lists
# as a prerequisite. The helpers never fall back to line-based YAML parsing:
# quoted scalars and flow lists ([a, b]) would be misread.

# Detect yq v4 or newer (Python yq and yq v3 use another syntax).
# Caches the answer in RS_YQ_V4 ("yes"/"no") for the current shell.
# Returns: 0 available; 1 missing or incompatible. Produces no output.
rs_have_yq() {
    local version version_re='version v?([0-9]+)\.'
    if [[ -z "${RS_YQ_V4:-}" ]]; then
        RS_YQ_V4=no
        version=$(yq --version 2>/dev/null || true)
        if [[ "$version" == *mikefarah* && "$version" =~ $version_re ]] && \
            (( ${BASH_REMATCH[1]} >= 4 )); then
            RS_YQ_V4=yes
        fi
    fi
    [[ "$RS_YQ_V4" == "yes" ]]
}

# Normalize a prometheusRuleConfig blob (YAML or JSON) to one compact JSON object.
# Args: blob. An empty or comment-only blob is {} (MCOA then uses its defaults).
# Stdout: the compact JSON object.
# Returns: 0 ok; 1 not a single YAML/JSON object, or YAML without yq v4.
#   The reason goes to stderr.
rs_rule_config_to_json() {
    local blob="$1" json yaml_json
    local to_object='
        if length == 0 or (length == 1 and .[0] == null) then {}
        elif length == 1 and (.[0] | type) == "object" then .[0]
        else error("not a single object") end'

    if [[ -z "${blob//[[:space:]]/}" ]]; then
        printf '{}\n'
        return 0
    fi
    if json=$(printf '%s\n' "$blob" | jq -cs "$to_object" 2>/dev/null); then
        printf '%s\n' "$json"
        return 0
    fi
    if ! rs_have_yq; then
        log_error "Reading YAML prometheusRuleConfig requires yq v4 (brew install yq)"
        return 1
    fi
    # Two steps instead of one pipeline: without pipefail a failed yq would
    # hand jq an empty stream, which reads as {}.
    if yaml_json=$(printf '%s\n' "$blob" | yq -o=json -I=0 '.' 2>/dev/null) && \
        json=$(printf '%s\n' "$yaml_json" | jq -cs "$to_object" 2>/dev/null); then
        printf '%s\n' "$json"
        return 0
    fi
    log_error "prometheusRuleConfig is not a single YAML/JSON object"
    return 1
}

# Read one top-level key from a prometheusRuleConfig blob (YAML or JSON).
# Args: blob, key.
# Stdout: the value. Strings print raw; numbers and booleans print as-is;
#   lists and maps print as compact JSON, e.g. ["Max OverAll","P90"].
# Returns: 0 value printed; 1 key missing, null, or empty;
#   2 blob unreadable (see rs_rule_config_to_json; the reason goes to stderr).
rs_rule_config_get() {
    local blob="$1" key="$2" json value
    json=$(rs_rule_config_to_json "$blob") || return 2
    value=$(printf '%s\n' "$json" | jq -r --arg key "$key" '
        if has($key) and .[$key] != null
        then .[$key] | if type == "string" then . else tojson end
        else empty end') || return 2
    [[ -n "$value" ]] || return 1
    printf '%s\n' "$value"
}

# Apply a jq filter to a prometheusRuleConfig blob and print the result as YAML.
# Args: blob, jq filter, then extra jq arguments (e.g. --arg key K).
# Stdout: block-style YAML, the format MCOA writes; key order is kept.
# Returns: 0 ok; 1 unreadable blob, failed filter, or yq v4 unavailable.
rs_rule_config_edit() {
    local blob="$1" filter="$2" json
    shift 2
    if ! rs_have_yq; then
        log_error "Editing prometheusRuleConfig requires yq v4 (brew install yq)"
        return 1
    fi
    json=$(rs_rule_config_to_json "$blob") || return 1
    json=$(printf '%s\n' "$json" | jq -c "$@" "$filter") || return 1
    printf '%s\n' "$json" | yq -P '.'
}

# Set one top-level key in a prometheusRuleConfig blob.
# Args: blob (YAML or JSON, may be empty), key, value. The value is read as
#   YAML: 125 is a number, 10m a string, [a, b] a list; '125' forces a string.
# Stdout: the updated blob as block-style YAML.
# Returns: 0 ok; 1 unreadable blob or value, or yq v4 unavailable.
rs_rule_config_set() {
    local blob="$1" key="$2" value="$3" value_json
    if ! rs_have_yq; then
        log_error "Editing prometheusRuleConfig requires yq v4 (brew install yq)"
        return 1
    fi
    value_json=$(printf 'value: %s\n' "$value" | yq -o=json -I=0 '.value' 2>/dev/null) || {
        log_error "Cannot read '$value' as a YAML value for prometheusRuleConfig key '$key'"
        return 1
    }
    rs_rule_config_edit "$blob" '.[$key] = $value' --arg key "$key" --argjson value "$value_json"
}

# Remove one top-level key from a prometheusRuleConfig blob.
# Args: blob (YAML or JSON, may be empty), key.
# Stdout: the updated blob as block-style YAML ({} when no key remains).
# Returns: 0 ok; 1 unreadable blob or yq v4 unavailable.
rs_rule_config_unset() {
    rs_rule_config_edit "$1" 'del(.[$key])' --arg key "$2"
}

# Print the live prometheusRuleConfig blob of a right-sizing ConfigMap.
# Args: ConfigMap name, namespace.
# Stdout: the raw blob (empty when the key is not set).
# Returns: the oc/kubectl status (non-zero when the ConfigMap is missing or the
#   API is unreachable).
rs_rule_config_from_cluster() {
    local cm="$1" namespace="$2"
    $KUBE_CLI get configmap "$cm" -n "$namespace" \
        -o jsonpath='{.data.prometheusRuleConfig}' --request-timeout=10s
}

# Convert a single-unit Prometheus duration to milliseconds.
# Args: duration such as 300s, 5m or 1h (units ms, s, m, h, d, w, y).
#   Compound durations (1h30m) are rejected, matching MCOA's pattern; so is zero.
# Stdout: the number of milliseconds.
# Returns: 0 ok; 1 not a valid single-unit duration.
rs_duration_ms() {
    local value="$1" number unit multiplier
    [[ "$value" =~ ^([0-9]+)(ms|s|m|h|d|w|y)$ ]] || return 1
    number="${BASH_REMATCH[1]}"
    unit="${BASH_REMATCH[2]}"
    [[ "$number" =~ [1-9] ]] || return 1
    case "$unit" in
        ms) multiplier=1 ;;
        s)  multiplier=1000 ;;
        m)  multiplier=60000 ;;
        h)  multiplier=3600000 ;;
        d)  multiplier=86400000 ;;
        w)  multiplier=604800000 ;;
        y)  multiplier=31536000000 ;;
    esac
    awk -v number="$number" -v multiplier="$multiplier" 'BEGIN { printf "%.0f\n", number * multiplier }'
}

# Validate an optional duration against inclusive minimum/maximum bounds.
# Args: value, minimum, maximum (single-unit durations).
# Returns: 0 valid/empty; 1 parsing failure; 2 outside bounds.
# Produces no output and does not access or modify the cluster.
rs_eval_interval_check() {
    local value="$1" min="$2" max="$3" value_ms min_ms max_ms rc
    [[ -z "$value" ]] && return 0
    value_ms=$(rs_duration_ms "$value") || return 1
    min_ms=$(rs_duration_ms "$min") || return 1
    max_ms=$(rs_duration_ms "$max") || return 1
    # Keep the comparison in awk: Bash arithmetic is signed 64-bit and wraps
    # for sufficiently large, otherwise well-formed durations. The operator
    # rejects those values as overflow, so the local validator must not accept
    # a wrapped value as being inside the configured range.
    if awk -v value="$value_ms" -v minimum="$min_ms" -v maximum="$max_ms" \
        'BEGIN { if (value < minimum || value > maximum) exit 2; exit 0 }' \
        >/dev/null 2>&1; then
        return 0
    else
        rc=$?
    fi
    [[ "$rc" -eq 2 ]] && return 2
    return 1
}

# --- Percentile profile helpers ----------------------------------------------
# cpuAggregator and memoryAggregator are independent lists inside prometheusRuleConfig.
# Missing, null, and empty lists mean the MCOA defaults. An invalid name rejects the
# whole list; the effective set is then unknown because only the operator has its
# last-valid cache.

# Parse one JSON/YAML object from a string argument and print compact JSON.
# A blank or comment-only blob is {} (the same defaults as rs_rule_config_to_json).
# JSON null and other non-objects stay errors. JSON needs only jq. YAML uses rs_have_yq.
# Args: blob.
# Stdout: the compact JSON object.
# Returns: 0 and the object; 1 on a bad blob or when YAML needs yq v4.
#   The reason goes to stderr.
rs_profile_object_json() {
    local blob="$1" json yaml_json=""
    if [[ -z "${blob//[[:space:]]/}" ]]; then
        printf '{}\n'
        return 0
    fi
    if json=$(printf '%s\n' "$blob" | jq -cse 'select(length == 1) | .[0] | select(type == "object")' 2>/dev/null); then
        printf '%s\n' "$json"
        return 0
    fi
    # A JSON null is not a comment-only YAML blob. jq -e exits 1 when its
    # last output is null, so test the type instead of selecting the value.
    if printf '%s\n' "$blob" | jq -e 'type == "null"' >/dev/null 2>&1; then
        log_error "Profile configuration must contain one YAML/JSON object"
        return 1
    fi
    if ! rs_have_yq; then
        log_error "Reading YAML profile configuration requires yq v4 (brew install yq)"
        return 1
    fi
    if yaml_json=$(printf '%s\n' "$blob" | yq -o=json -I=0 '.' 2>/dev/null) && \
        json=$(printf '%s\n' "$yaml_json" | jq -cse 'select(length == 1) | .[0] | select(type == "object")' 2>/dev/null); then
        printf '%s\n' "$json"
        return 0
    fi
    # yq emits null for a comment-only document. Keep that as {} and leave every
    # other non-object as an error, so a failed yq is not read as an empty object.
    if [[ -n "$yaml_json" ]] && printf '%s\n' "$yaml_json" | jq -e 'type == "null"' >/dev/null 2>&1 && \
        ! printf '%s\n' "$blob" | grep -v '^[[:space:]]*#' | grep '[^[:space:]]' >/dev/null; then
        printf '{}\n'
        return 0
    fi
    log_error "Profile configuration must contain one YAML/JSON object"
    return 1
}

# Describe CPU/memory profile lists from a rule-config blob as JSON.
# Missing/null/empty lists use MCOA defaults; invalid edits have unknown effective
# values because only the running operator knows its last-valid cache. Returns 1
# on parsing/dependency failure; invalid lists are reported with valid=false.
rs_profile_config_summary() {
    local json
    json=$(rs_profile_object_json "$1") || return 1
    jq -c '
        def canonical:
            if type != "string" then null
            else gsub("^\\s+|\\s+$"; "") |
                if . == "Max OverAll" then .
                elif test("^[Pp][0-9]{1,2}$") then
                    .[1:] | tonumber | if . > 0 and . < 100 then "P\(.)" else null end
                else null end
            end;
        def summary:
            . as $raw |
            if . == null or . == [] then
                {configured:$raw, effective:["Max OverAll","P99","P95"], source:"default", valid:true}
            elif type != "array" then
                {configured:$raw, effective:null, source:"invalid", valid:false, error:"Expected a list of profile names"}
            else map(canonical) as $names |
                if any($names[]; . == null) then
                    {configured:$raw, effective:null, source:"invalid", valid:false,
                     error:"Expected Max OverAll or integer P1 through P99; the entire list is rejected"}
                else {configured:$raw, effective:(reduce $names[] as $p ([];
                    if index($p) == null then . + [$p] else . end)), source:"custom", valid:true} end
            end;
        {cpu:(.cpuAggregator | summary), memory:(.memoryAggregator | summary)}
    ' <<< "$json"
}

# Print the right-sizing ConfigMaps that carry prometheusRuleConfig profiles.
# Stdout: one ConfigMap name per line.
# Returns: 0.
rs_profile_configmap_names() {
    printf '%s\n' rs-namespace-config rs-virt-config rs-workload-config rs-pod-config
}

# Map one right-sizing ConfigMap to the PrometheusRule it renders.
# Args: ConfigMap name.
# Stdout: the PrometheusRule name.
# Returns: 0 printed; 1 the name is not a profile ConfigMap.
rs_profile_rule_name() {
    case "$1" in
        rs-namespace-config) printf '%s\n' acm-rs-namespace-prometheus-rules ;;
        rs-virt-config) printf '%s\n' acm-rs-virt-prometheus-rules ;;
        rs-workload-config) printf '%s\n' acm-rs-workload-prometheus-rules ;;
        rs-pod-config) printf '%s\n' acm-rs-pod-prometheus-rules ;;
        *) return 1 ;;
    esac
}

# Map one profile ConfigMap to the MCO analytics feature that owns it.
# Args: ConfigMap name.
# Stdout: the feature field name under spec.capabilities.platform.analytics.
# Returns: 0 printed; 1 the name is not a profile ConfigMap.
rs_profile_feature_name() {
    case "$1" in
        rs-namespace-config) printf '%s\n' namespaceRightSizingRecommendation ;;
        rs-virt-config) printf '%s\n' virtualizationRightSizingRecommendation ;;
        rs-workload-config) printf '%s\n' workloadRightSizingRecommendation ;;
        rs-pod-config) printf '%s\n' podRightSizingRecommendation ;;
        *) return 1 ;;
    esac
}

# Classify one profile feature on an MCO object.
# A missing field means the release does not have that feature. enabled:false
# means the feature exists and is off. Stock ACM 5.0 has no workload or pod field.
# Args: MCO JSON, ConfigMap name.
# Stdout: enabled, disabled, or absent.
# Returns: 0.
rs_profile_feature_state() {
    local feature
    feature=$(rs_profile_feature_name "$2") || { printf '%s\n' absent; return 0; }
    jq -r --arg feature "$feature" '
        .spec.capabilities.platform.analytics[$feature] as $value |
        if $value == null then "absent"
        elif $value.enabled == true then "enabled"
        else "disabled" end
    ' <<< "$1"
}

# Read addon ManifestWorks once; print their metadata and RS PrometheusRules.
# Rule names come from rs_profile_configmap_names and rs_profile_rule_name.
# Retries a transient API error the way mcoa_rs_snapshot_retry does.
# Args: none.
# Stdout: a ManifestWork List containing only the profile PrometheusRules.
# Returns: 0 printed; 1 every attempt failed, or it could not be printed. Does not change
#   the current context.
rs_profile_manifestworks_json() {
    local attempt=1 works rules='[]' cm rule filtered
    while IFS= read -r cm; do
        rule=$(rs_profile_rule_name "$cm") || return 1
        rules=$(jq -c --arg rule "$rule" '. + [$rule]' <<< "$rules") || return 1
    done < <(rs_profile_configmap_names)
    while true; do
        if works=$(kube_retry $KUBE_CLI --context="$HUB_CONTEXT" get manifestwork -A -o json --request-timeout=15s); then
            if filtered=$(jq -ce --arg pattern "$MCOA_MW_PATTERN" --argjson rules "$rules" '
                select(.items | type == "array") |
                {items:[.items[] | select((.metadata.name // "") | contains($pattern)) |
                    {metadata:{name:.metadata.name,namespace:.metadata.namespace},
                     spec:{workload:{manifests:[.spec.workload.manifests[]? |
                        select(.kind == "PrometheusRule" and ((.metadata.name // "") as $name | $rules | index($name)))]}}}]}
            ' <<< "$works"); then
                # Not printf: bash 3.2 stops one that waits on a full pipe when a child
                # nobody waits for ends, and the < <(...) above is one.
                cat <<< "$filtered"
                return
            fi
        fi
        [[ "$attempt" -ge 3 ]] && return 1
        sleep 10
        attempt=$((attempt + 1))
    done
}

# Print recommendation profile labels per cluster/daily group from a work List.
# Args: ManifestWork List JSON, PrometheusRule name.
# Stdout: a JSON array. An empty array means no observed recommendations, not
#   proof that the feature is disabled or healthy.
# Returns: 0 printed; 1 the work List is not JSON.
rs_profile_rendered_summary() {
    jq -ce --arg rule "$2" '
        select(.items | type == "array") |
        [ .items[] as $work | $work.spec.workload.manifests[]? |
          select(.kind == "PrometheusRule" and .metadata.name == $rule) |
          .spec.groups[]? | select(.name | test("-1d\\.rules?$")) |
          {cluster:$work.metadata.namespace, group:.name,
           cpu:([.rules[]? | select((.record // "") | endswith(":cpu_recommendation")) | .labels.profile] | unique),
           memory:([.rules[]? | select((.record // "") | endswith(":memory_recommendation")) | .labels.profile] | unique)} ]
    ' <<< "$1"
}

# Combine one ConfigMap JSON object and a work List (or null on read failure).
# ACM 2.16 and 2.17 render only Max OverAll, so those releases report that fixed
# set and leave matches_config null instead of calling the 5.x default a drift.
# Args: ConfigMap JSON, ManifestWork List JSON or null.
# Stdout: the report. A parse failure is {"error":"<reason>"} with no color codes.
# Returns: 0 for a profile report; 1 for an unreadable ConfigMap.
#   Comparisons cover observed groups only, not placement completeness.
rs_profile_report() {
    local cm="$1" works="$2" name blob summary rendered rule errfile reason
    name=$(jq -er '.metadata.name' <<< "$cm") || {
        printf '%s\n' '{"error":"ConfigMap JSON has no metadata.name"}'
        return 1
    }
    rule=$(rs_profile_rule_name "$name") || {
        printf '%s\n' '{"error":"ConfigMap is not a right-sizing profile ConfigMap"}'
        return 1
    }
    rendered='null'
    if [[ "$works" != null ]]; then
        rendered=$(rs_profile_rendered_summary "$works" "$rule") || rendered='null'
    fi
    if release_is_216 || release_is_217; then
        jq -cn --arg release "$RS_RELEASE" --argjson rendered "$rendered" '
            def fixed: {configured:null, effective:["Max OverAll"], source:"fixed", valid:true};
            {cpu:fixed, memory:fixed,
             note:("ACM " + $release + " renders only Max OverAll; percentile lists are not configurable"),
             rendered:(if $rendered == null then null else
                [$rendered[] | . + {matches_config:null}] end),
             rendered_error:(if $rendered == null then "ManifestWorks unavailable" else null end)}
        '
        return 0
    fi
    if ! jq -e '.data.prometheusRuleConfig | type == "string"' <<< "$cm" >/dev/null; then
        printf '%s\n' '{"error":"prometheusRuleConfig is missing or not a string"}'
        return 1
    fi
    blob=$(jq -r '.data.prometheusRuleConfig' <<< "$cm")
    errfile=$(mktemp)
    if ! summary=$(rs_profile_config_summary "$blob" 2>"$errfile"); then
        reason=$(sed $'s/\033\\[[0-9;]*m//g' "$errfile" | tr '\n' ' ' | sed 's/[[:space:]]*$//')
        rm -f "$errfile"
        jq -nc --arg error "${reason:-Profile configuration could not be parsed}" '{error:$error}'
        return 1
    fi
    rm -f "$errfile"
    jq -cn --argjson config "$summary" --argjson rendered "$rendered" '
        $config + {rendered: (if $rendered == null then null else
            [$rendered[] | . + {matches_config:
                (if $config.cpu.valid and $config.memory.valid then
                    (.cpu == ($config.cpu.effective | sort) and .memory == ($config.memory.effective | sort))
                 else null end)}] end),
            rendered_error:(if $rendered == null then "ManifestWorks unavailable" else null end)}
    '
}

# Assert every daily group of one rule across a cluster work List.
# Args: works, rule name, canonical CPU array, canonical memory array, headroom percentage.
# Namespace uses namespace plus cluster groups and includes request_hard.
# Virtualization uses those two groups with request, usage and recommendation.
# Workload and pod use one group and include limit records.
# Stdout: none.
# Returns: 0 every expected record matches; 1 a group, record, quantile or headroom differs.
rs_profile_rules_match() {
    local prefix group_prefix scopes metrics
    case "$2" in
        acm-rs-namespace-prometheus-rules)
            prefix="acm_rs"; group_prefix="acm-right-sizing"
            scopes='["namespace","cluster"]'; metrics='["request","usage","recommendation","request_hard"]' ;;
        acm-rs-virt-prometheus-rules)
            prefix="acm_rs_vm"; group_prefix="acm-vm-right-sizing"
            scopes='["namespace","cluster"]'; metrics='["request","usage","recommendation"]' ;;
        acm-rs-workload-prometheus-rules)
            prefix="acm_rs"; group_prefix="acm-right-sizing"
            scopes='["workload"]'; metrics='["request","limit","usage","recommendation"]' ;;
        acm-rs-pod-prometheus-rules)
            prefix="acm_rs"; group_prefix="acm-right-sizing"
            scopes='["pod"]'; metrics='["request","limit","usage","recommendation"]' ;;
        *) return 1 ;;
    esac
    jq -e --arg rule "$2" --argjson cpu "$3" --argjson memory "$4" \
        --argjson percent "$5" --arg prefix "$prefix" --arg group_prefix "$group_prefix" \
        --argjson scopes "$scopes" --argjson metrics "$metrics" '
        [ .items[]? | .spec.workload.manifests[]? |
          select(.kind == "PrometheusRule" and .metadata.name == $rule) | .spec.groups[]? ] as $groups |
        all($scopes[]; . as $scope |
            ($group_prefix + "-" + $scope + (if $scope == "cluster" then "-1d.rule" else "-1d.rules" end)) as $name |
            [$groups[] | select(.name == $name)] as $daily |
            ($daily | length) == 1 and
            all(["cpu", "memory"][]; . as $resource |
                (if $resource == "cpu" then $cpu else $memory end) as $profiles |
                all($metrics[];
                    ($prefix + ":" + $scope + ":" + $resource + "_" + .) as $record |
                    [$daily[0].rules[]? | select(.record == $record)] as $records |
                    ($records | map(.labels.profile) | sort) == ($profiles | sort) and
                    all($records[];
                        .labels.profile as $profile |
                        (if $record | endswith("_recommendation") then
                            $prefix + ":" + $scope + ":" + $resource + "_usage:5m"
                         else $record + ":5m" end) as $input |
                        (if $profile == "Max OverAll" then "max_over_time(" + $input + "[1d])"
                         else "quantile_over_time(" + (($profile[1:] | tonumber) / 100 | tostring) + ", " + $input + "[1d])" end) as $aggregation |
                        ((.expr // "") | startswith($aggregation)) and
                        (if $record | endswith("_recommendation") then
                            ((.expr // "") | contains("* (" + ($percent | tostring) + "/100)")) else true end)
                    )
                )
            )
        )
    ' <<< "$1" >/dev/null
}

release_is_50()  { [[ "$RS_RELEASE" == "5.0"  ]]; }
# Any ACM 5.x hub. They are MCOA-only, with no MCO mode to switch to. An
# auto-detected 5.x hub is "5.0"; only an explicit --release 5.1 gives "5.1".
release_is_5x()  { [[ "$RS_RELEASE" == 5.* ]]; }
release_is_217() { [[ "$RS_RELEASE" == "2.17" ]]; }
release_is_216() { [[ "$RS_RELEASE" == "2.16" ]]; }

# Print the right-sizing mode: "mcoa" on 5.x, "mco" on 2.16; on 2.17 "mcoa" when
# the MCO CR has the right-sizing-capable annotation, else "mco".
# Args: [the CR from mco_cr_json; without it, it is read here].
# Returns: 0; 1 the MCO CR could not be read (the error of oc goes to stderr, no
#   mode is printed).
get_current_mode() {
    if release_is_5x;  then echo "mcoa"; return; fi
    if release_is_216; then echo "mco";  return; fi
    local annotation
    if [[ $# -gt 0 ]]; then
        annotation=$(mco_cr_field "$1" ".metadata.annotations[\"$RS_ANNOTATION\"]")
    else
        annotation=$(kube_retry $KUBE_CLI get mco "$MCO_NAME" --request-timeout=15s \
            -o jsonpath="{.metadata.annotations.${RS_ANNOTATION//./\\.}}") || return 1
    fi
    if [[ -n "$annotation" ]]; then echo "mcoa"; else echo "mco"; fi
}

# Print the MCO CR as JSON.
# Stdout: the object; nothing when it does not exist (also when its CRD does not).
# Returns: 0 read, or it does not exist; non-zero the read failed.
mco_cr_json() {
    kube_retry $KUBE_CLI get mco "$MCO_NAME" -o json --ignore-not-found --request-timeout=15s 2>/dev/null ||
        not_resource_exists mco "$MCO_NAME"
}

# One field of the MCO CR, so that one read answers every question about it.
# Args: the CR from mco_cr_json (may be empty), jq path of the field.
# Stdout: the value; nothing when the field is not set.
mco_cr_field() {
    jq -r "$2 | if . == null then empty else . end" <<< "${1:-null}"
}

# The namespace of the Policy, Placement and PlacementBinding of one right-sizing feature
# in MCO mode: its namespaceBinding, or GLOBAL_SET_NAMESPACE when that is not set.
# Args: the CR from mco_cr_json (may be empty), the feature's ConfigMap name.
# Stdout: the namespace.
rs_policy_namespace() {
    local ns
    ns=$(mco_cr_field "$1" ".spec.capabilities.platform.analytics.$(rs_profile_feature_name "$2").namespaceBinding")
    echo "${ns:-$GLOBAL_SET_NAMESPACE}"
}

# The right-sizing flags of the MCO CR.
# Args: the CR from mco_cr_json (may be empty).
# Stdout: namespace|virtualization|workload|pod, each true, false or unset.
mco_rs_flags() {
    jq -r '.spec.capabilities.platform.analytics |
        [.namespaceRightSizingRecommendation, .virtualizationRightSizingRecommendation,
         .workloadRightSizingRecommendation, .podRightSizingRecommendation] |
        map(.enabled | if . == null then "unset" else tostring end) | join("|")' <<< "${1:-null}"
}

# Print the AddOnDeploymentConfig of the MCOA addon as JSON.
# Stdout: the object; nothing when it does not exist.
# Returns: 0 read, or it does not exist; non-zero the read failed.
mcoa_adc_json() {
    kube_retry $KUBE_CLI get addondeploymentconfig "$MCOA_NAME" -n "$OBS_NAMESPACE" -o json \
        --ignore-not-found --request-timeout=20s 2>/dev/null
}

# ── MCOA vendor (OpenShift or not) ──
# MCOA renders right-sizing PrometheusRules for OpenShift clusters only, so a
# non-OpenShift cluster with none is correct. rs-e2e, rs-status, rs-mode-switch,
# rs-collect-must-gather and cluster-diagnose all decide the vendor with MCOA_VENDOR_JQ.

# The vendor override annotation key. MCOA hardcodes it
# (VendorOverrideAnnotationKey), so it is a constant rather than a config.sh
# setting: any other key would be ignored by MCOA. MCOA_VENDOR_JQ below spells
# the same key literally; keep the two in step.
MCOA_VENDOR_OVERRIDE_ANNOTATION="mcoa-override-vendor"

# Throwaway label rs-e2e phase 9f sets (to a new value each run) beside the
# override annotation, because the ACM 2.17 and 5.0 MCOA re-renders on label changes
# only. A constant, not a config.sh setting: a later run finds the overrides a
# killed run left behind by this label, so it must be the same in every run.
VENDOR_TRIGGER_LABEL="rs-e2e-vendor-trigger"

# IsOpenShiftVendor (MCOA internal/addon/common/managedcluster.go): a non-empty
# mcoa-override-vendor annotation decides; otherwise the vendor label, the
# openshiftVersion label or the id.openshift.io claim. Every vendor decision goes
# through it, so an override is understood everywhere.
# Input: an object with .labels, .annotations and .claims.
MCOA_VENDOR_JQ='
def is_openshift:
    (.annotations["mcoa-override-vendor"] // "") as $override |
    if $override != "" then $override == "OpenShift"
    else .labels.vendor == "OpenShift" or (.labels | has("openshiftVersion")) or
        any(.claims[]; .name == "id.openshift.io")
    end;
'

# Every ManagedCluster as MCOA sees its vendor, with any vendor override on it.
# Stdout: a JSON array of {name, openshift, override, trigger, deleting}: override is
#   the mcoa-override-vendor annotation (null when absent or empty: MCOA ignores an
#   empty one), trigger the rs-e2e-vendor-trigger label (null when absent), and
#   deleting whether the cluster is being deleted (see mc_deleting_names).
# Returns: 0 read; 1 the read or jq failed (nothing printed). A failed read must
#   not look like an empty fleet, or every 0-rule cluster would pass as expected.
mc_vendor_json() {
    local json
    json=$(kube_retry $KUBE_CLI --context="$HUB_CONTEXT" get managedcluster -o json --request-timeout=20s) || return 1
    mc_vendor_json_from "$json"
}

# mc_vendor_json for a ManagedCluster list already read (a must-gather bundle).
# Args: the list as JSON. Stdout and returns: as mc_vendor_json.
mc_vendor_json_from() {
    local out
    [[ -n "$1" ]] || return 1
    out=$(jq -c --arg a "$MCOA_VENDOR_OVERRIDE_ANNOTATION" --arg l "$VENDOR_TRIGGER_LABEL" "$MCOA_VENDOR_JQ"'
        [.items[] |
         {name: .metadata.name, labels: (.metadata.labels // {}),
          annotations: (.metadata.annotations // {}),
          claims: (.status.clusterClaims // []),
          deleting: (.metadata.deletionTimestamp != null)} |
         {name, openshift: is_openshift, trigger: .labels[$l],
          override: (.annotations[$a] | if . == "" then null else . end), deleting}]
    ' <<< "$1" 2>/dev/null) || return 1
    [[ -n "$out" ]] || return 1
    printf '%s\n' "$out"
}

# The vendor of one cluster in an mc_vendor_json result.
# Args: the mc_vendor_json output (empty when that read failed), cluster name.
# Stdout: openshift, non-openshift, or unknown (not read, or not in the list).
mc_vendor_of() {
    local vendor
    [[ -n "$1" ]] || { echo "unknown"; return 0; }
    vendor=$(jq -r --arg n "$2" 'first(.[] | select(.name == $n) |
        if .openshift then "openshift" else "non-openshift" end) // "unknown"' <<< "$1" 2>/dev/null) || vendor=""
    echo "${vendor:-unknown}"
}

# The clusters in an mc_vendor_json result that are being deleted. The add-ons of such a
# cluster go before its ManagedCluster does, so a ManifestWork or a rule that is missing
# there is no fault. The status tools name these clusters and check the others.
# Args: the mc_vendor_json output (may be empty).
# Stdout: the names, such as "a, b"; nothing when there is none.
mc_deleting_names() {
    jq -r '[.[] | select(.deleting) | .name] | join(", ")' <<< "$1"
}

# An mc_vendor_json result without the clusters that are being deleted.
# Args and stdout: an mc_vendor_json output (empty stays empty).
mc_not_deleting() {
    jq -c 'map(select(.deleting | not))' <<< "$1"
}

# The vendor overrides in an mc_vendor_json result, one line per cluster that
# carries the annotation or the trigger label:
#   <name>: mcoa-override-vendor=<value> rs-e2e-vendor-trigger=<value>
# The trigger label comes from rs-e2e phase 9f, which has not lifted it (yet).
# The annotation is free text that the spoke's own agent may write, and the
# tools print it (some with echo -e) next to a command to copy. So every
# character outside a small set becomes "?": no value can start a new line, send
# an escape sequence or change that command.
# Args: the mc_vendor_json output. Stdout: the lines (empty when none).
mc_vendor_override_lines() {
    [[ -n "$1" ]] || return 0
    jq -r --arg a "$MCOA_VENDOR_OVERRIDE_ANNOTATION" --arg l "$VENDOR_TRIGGER_LABEL" '
        .[] | select(.override != null or .trigger != null) |
        .name + ":" +
        (if .override != null then " " + $a + "=" + (.override | tostring) else "" end) +
        (if .trigger != null then " " + $l + "=" + (.trigger | tostring) else "" end) |
        gsub("[^A-Za-z0-9 ._:=/-]"; "?")
    ' <<< "$1" 2>/dev/null
}

# What to know about these overrides, for the tools to print below them.
MCOA_VENDOR_OVERRIDE_NOTE="The $VENDOR_TRIGGER_LABEL label comes from rs-e2e phase 9f, which has not lifted its override (yet). On ACM 2.17 and 5.0, lifting an override without that label can take up to 10 minutes: its MCOA re-renders at once on label changes only."

# Merge patch for the vendor override: with a vendor and a trigger value it sets
# the annotation and the trigger label; with no args it removes both. Both keys
# always change in the same write (see set_vendor_override in rs-e2e).
# Args: [vendor, trigger value]. Stdout: the patch JSON.
# The args are optional on purpose: rs-e2e passes them to set the override and
# mc_vendor_lift_hint passes none to lift it. shellcheck sees only the call here.
# shellcheck disable=SC2120
vendor_override_patch() {
    jq -cn --arg a "$MCOA_VENDOR_OVERRIDE_ANNOTATION" --arg l "$VENDOR_TRIGGER_LABEL" \
        --arg v "${1:-}" --arg t "${2:-}" --argjson set "$#" '
        {metadata: {annotations: {($a): (if $set > 0 then $v else null end)},
                    labels: {($l): (if $set > 0 then $t else null end)}}}'
}

# The command that lifts the vendor override from one ManagedCluster.
# Args: cluster name, [hub context: $HUB_CONTEXT when not given; "" for a
#   command with no --context, when the hub is not the one here, as in an
#   offline analysis of a must-gather bundle].
# Stdout: the command line, for the user to run.
mc_vendor_lift_hint() {
    local context="${2-$HUB_CONTEXT}" context_flag=""
    [[ -z "$context" ]] || context_flag=$(printf ' --context=%q' "$context")
    # No args to vendor_override_patch on purpose: the patch lifts both keys.
    # shellcheck disable=SC2119
    printf '%s%s patch managedcluster %q --type=merge -p '\''%s'\''\n' \
        "${KUBE_CLI:-oc}" "$context_flag" "$1" "$(vendor_override_patch)"
}

# jq filter: the right-sizing PrometheusRule names in one ManifestWork, one per
# output. workload.manifests only: manifestConfigs names every RS rule of the
# release, deployed or not. Used by mcoa_rs_rule_names and rs-collect-must-gather.
MCOA_RS_RULE_NAMES_JQ='.spec.workload.manifests[]? | select(.kind == "PrometheusRule") | .metadata.name | select(test("acm-rs"))'

# The right-sizing PrometheusRule names in one cluster's MCOA addon
# ManifestWorks (MCOA_RS_RULE_NAMES_JQ).
# Args: cluster name (its namespace on the hub).
# Stdout: rule names, one per line (empty when MCOA renders none).
# Returns: 0 read; 1 the ManifestWork read or jq failed. A failed read must not
#   come back as "no rules".
mcoa_rs_rule_names() {
    local raw
    raw=$(kube_retry $KUBE_CLI --context="$HUB_CONTEXT" get manifestwork -n "$1" -o json --request-timeout=20s) || return 1
    [[ -n "$raw" ]] || return 1
    jq -r --arg pattern "$MCOA_MW_PATTERN" \
        '.items[] | select(.metadata.name | contains($pattern)) | '"$MCOA_RS_RULE_NAMES_JQ" \
        <<< "$raw" 2>/dev/null || return 1
}

# Load config at source time (safe — no CLI dependency).
# CLI detection is deferred to init_acm_tools so --help works without oc/kubectl.
load_config

init_acm_tools() {
    ensure_cli
    check_cluster_connection
}

# Save current context, set EXIT trap to restore it, and switch to hub.
# Call after init_acm_tools (requires $KUBE_CLI and $HUB_CONTEXT).
init_hub_context() {
    ORIGINAL_CONTEXT=$($KUBE_CLI config current-context 2>/dev/null || echo "")
    trap '$KUBE_CLI config use-context "$ORIGINAL_CONTEXT" &>/dev/null 2>&1 || true' EXIT
    switch_context "$HUB_CONTEXT" || { log_error "Failed to switch to hub context"; exit 1; }
    detect_acm_namespace
}

# Map a ManagedCluster name to its kubeconfig context.
# Falls back to the cluster name itself if no mapping exists.
mc_to_context() {
    case "$1" in
        local-cluster)   echo "$HUB_CONTEXT" ;;
        namespace-spoke) echo "$NAMESPACE_SPOKE_CONTEXT" ;;
        vm-spoke)        echo "$VM_SPOKE_CONTEXT" ;;
        *)               echo "$1" ;;
    esac
}

# The ClusterServiceVersion of the Cluster Observability Operator, in COO_NAMESPACES.
# Stdout: its name and phase, such as "cluster-observability-operator.v1.2.3 Succeeded".
# Returns: 0 found; 1 not found (also when the cluster has no ClusterServiceVersion type);
#   2 not found, but a namespace could not be read.
coo_csv() {
    local ns out csv rc=1
    for ns in $COO_NAMESPACES; do
        out=$(kube_retry $KUBE_CLI get csv -n "$ns" --no-headers --request-timeout=10s 2>&1) ||
            [[ "$out" == *"doesn't have a resource type"* ]] || rc=2
        csv=$(awk '!n && $1 ~ /^cluster-observability-operator/ {print $1, $NF; n = 1}' <<< "$out")
        [[ -z "$csv" ]] || { echo "$csv"; return 0; }
    done
    return "$rc"
}

# Check if Cluster Observability Operator (COO) is installed.
# Returns: as coo_csv.
check_coo_installed() {
    coo_csv >/dev/null
}

# The Perses pod (perses-0, not perses-operator-...), in whichever of COO_NAMESPACES it runs.
# The namespace of coo_csv does not tell: OLM copies a ClusterServiceVersion into others.
# Args: [more arguments for oc get pods; the pod name must stay the first column].
# Stdout: its line; nothing when there is none.
# Returns: 0 found, or there is none; 1 not found, but a namespace could not be read.
perses_pod() {
    local ns out pod rc=0
    for ns in $COO_NAMESPACES; do
        out=$(kube_retry $KUBE_CLI get pods -n "$ns" --no-headers --request-timeout=10s "$@" 2>/dev/null) || rc=1
        pod=$(awk '!n && $1 ~ /^perses-[0-9]+$/ {print; n = 1}' <<< "$out")
        [[ -z "$pod" ]] || { echo "$pod"; return 0; }
    done
    return "$rc"
}

# --- Version-cycle helpers (OBSINTA-1606 T1/T3/T6/T7) -------------------------

# Clear OCM CRDs stuck Terminating after ACM uninstall/reinstall (T1).
clear_terminating_ocm_crds() {
    local crd resource ns name ts
    for crd in \
        managedclusteraddons.addon.open-cluster-management.io \
        manifestworks.work.open-cluster-management.io
    do
        ts=$($KUBE_CLI get crd "$crd" -o jsonpath='{.metadata.deletionTimestamp}' \
            --request-timeout=10s 2>/dev/null || echo "")
        [[ -z "$ts" ]] && continue
        resource="${crd%%.*}"
        log_warn "CRD $crd is terminating — clearing instance and CRD finalizers"
        while read -r ns name; do
            [[ -z "${name:-}" ]] && continue
            if [[ -n "${ns:-}" && "$ns" != "<none>" && "$ns" != "null" ]]; then
                $KUBE_CLI patch "$resource" "$name" -n "$ns" --type=merge \
                    -p '{"metadata":{"finalizers":[]}}' --request-timeout=15s 2>/dev/null || true
            else
                $KUBE_CLI patch "$resource" "$name" --type=merge \
                    -p '{"metadata":{"finalizers":[]}}' --request-timeout=15s 2>/dev/null || true
            fi
        done < <($KUBE_CLI get "$resource" -A --no-headers \
            -o custom-columns=NS:.metadata.namespace,NAME:.metadata.name \
            --request-timeout=15s 2>/dev/null || true)
        $KUBE_CLI patch crd "$crd" --type=merge \
            -p '{"metadata":{"finalizers":[]}}' --request-timeout=15s 2>/dev/null || true
    done
}

# MCH validating/mutating webhooks can block uninstall (T7).
remove_mch_admission_webhooks() {
    local webhooks
    webhooks=$($KUBE_CLI get validatingwebhookconfiguration,mutatingwebhookconfiguration \
        -o name --request-timeout=15s 2>/dev/null | grep -Ei 'multiclusterhub|multicluster-hub|mch-operator' || true)
    [[ -z "$webhooks" ]] && return 0
    log_substep "Removing MCH admission webhooks that can block uninstall"
    while IFS= read -r wh; do
        [[ -z "$wh" ]] && continue
        log_info "  Deleting $wh"
        $KUBE_CLI delete "$wh" --ignore-not-found --timeout=30s 2>/dev/null || true
    done <<< "$webhooks"
}

# Leftover MCE CSV/CR from a prior ACM major blocks the next install (T3).
cleanup_mce_leftovers() {
    local mce_ns="multicluster-engine"
    if ! $KUBE_CLI get namespace "$mce_ns" --request-timeout=10s &>/dev/null; then
        return 0
    fi
    log_substep "Removing leftover MCE (namespace $mce_ns)"
    local mce_list
    mce_list=$($KUBE_CLI get mce -o name --request-timeout=15s 2>/dev/null || true)
    if [[ -n "$mce_list" ]]; then
        $KUBE_CLI delete mce --all --timeout=180s 2>/dev/null || true
        while IFS= read -r mce; do
            [[ -z "$mce" ]] && continue
            $KUBE_CLI patch "$mce" --type=merge -p '{"metadata":{"finalizers":[]}}' \
                --request-timeout=15s 2>/dev/null || true
        done <<< "$mce_list"
        $KUBE_CLI delete mce --all --timeout=60s --ignore-not-found 2>/dev/null || true
    fi
    $KUBE_CLI delete subscription.operators.coreos.com --all -n "$mce_ns" \
        --timeout=60s --ignore-not-found 2>/dev/null || true
    local csv
    while IFS= read -r csv; do
        [[ -z "$csv" ]] && continue
        $KUBE_CLI delete "$csv" -n "$mce_ns" --timeout=60s --ignore-not-found 2>/dev/null || true
    done < <($KUBE_CLI get csv -n "$mce_ns" -o name --request-timeout=15s 2>/dev/null | \
        grep -Ei 'multicluster-engine|mce' || true)
}

# Fail install if an existing MCE CSV major.minor does not match the target channel (T3).
# CSVs that OLM copies into multicluster-engine from AllNamespaces operators
# (label olm.copiedFrom, e.g. COO) are not MCE and are ignored.
# Args: target channel (stable-X.Y); empty skips the check.
# Returns: 0 no mismatch; 1 a leftover MCE CSV of another version (logged).
preflight_mce_csv_channel() {
    local expected_channel="${1:-}"
    [[ -z "$expected_channel" ]] && return 0
    local csv_names expected_ver csv_name leftover
    # Skip CSVs OLM copies from AllNamespaces operators (e.g. COO); they are not MCE.
    csv_names=$($KUBE_CLI get csv -n multicluster-engine -l '!olm.copiedFrom' --no-headers \
        -o custom-columns=NAME:.metadata.name --request-timeout=15s 2>/dev/null || true)
    [[ -z "$csv_names" ]] && return 0
    expected_ver="${expected_channel#stable-}"
    while IFS= read -r csv_name; do
        [[ -z "$csv_name" ]] && continue
        if [[ "$csv_name" =~ \.v([0-9]+)\.([0-9]+) ]]; then
            leftover="${BASH_REMATCH[1]}.${BASH_REMATCH[2]}"
            if [[ "$leftover" != "$expected_ver" ]]; then
                log_error "Leftover MCE CSV '$csv_name' does not match channel $expected_channel"
                log_info "Uninstall first: bin/install-custom-acm uninstall --force-remove"
                return 1
            fi
        fi
    done <<< "$csv_names"
    return 0
}
