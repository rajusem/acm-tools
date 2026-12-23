#!/bin/bash
# =============================================================================
# ACM Tools Configuration
# =============================================================================
# Override any of these via environment variables before running tools.

# --- Registry ---
export ACM_TOOLS_REGISTRY="${ACM_TOOLS_REGISTRY:-quay.io/rzalavad}"

# --- Image Names ---
export MCO_IMAGE_NAME="${MCO_IMAGE_NAME:-multicluster-observability-operator}"
export MCOA_IMAGE_NAME="${MCOA_IMAGE_NAME:-multicluster-observability-addon}"

# --- Cluster Contexts ---
export HUB_CONTEXT="${HUB_CONTEXT:-hub}"

# Hub that owns the SNO ClusterDeployments sno-virt operates on. Every cluster
# it manages is claimed from a pool here, so this is the default rather than the
# generic HUB_CONTEXT, which points at whatever hub the other tools target.
# Accepts an API server URL or a kubeconfig context name.
export SNO_VIRT_HUB="${SNO_VIRT_HUB:-https://api.collective.aws.red-chesterfield.com:6443}"
export NAMESPACE_SPOKE_CONTEXT="${NAMESPACE_SPOKE_CONTEXT:-namespace-spoke}"
export VM_SPOKE_CONTEXT="${VM_SPOKE_CONTEXT:-vm-spoke}"

# --- Hive ClusterPools ---
export CLUSTERPOOL_SERVER="${CLUSTERPOOL_SERVER:-https://api.collective.aws.red-chesterfield.com:6443}"
export CLUSTERPOOL_NAMESPACE="${CLUSTERPOOL_NAMESPACE:-obs-int-analytics}"

# --- Source Repos (relative to acm-tools root, or absolute) ---
_ACM_TOOLS_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export MCO_REPO_DIR="${MCO_REPO_DIR:-${_ACM_TOOLS_ROOT}/../multicluster-observability-operator}"
export MCOA_REPO_DIR="${MCOA_REPO_DIR:-${_ACM_TOOLS_ROOT}/../multicluster-observability-addon}"
export MCO_DOCKERFILE="${MCO_DOCKERFILE:-operators/multiclusterobservability/Dockerfile.local}"
export MCOA_DOCKERFILE="${MCOA_DOCKERFILE:-Dockerfile}"

# --- Container Engine ---
export CONTAINER_ENGINE="${CONTAINER_ENGINE:-$(command -v podman 2>/dev/null || command -v docker 2>/dev/null)}"

# --- Build Platform ---
export BUILD_PLATFORM="${BUILD_PLATFORM:-linux/amd64}"

# --- Timeouts (seconds) ---
export TIMEOUT_ROLLOUT="${TIMEOUT_ROLLOUT:-120}"
export TIMEOUT_MCO_READY="${TIMEOUT_MCO_READY:-300}"
export TIMEOUT_MCH_READY="${TIMEOUT_MCH_READY:-900}"
export TIMEOUT_MODE_SWITCH="${TIMEOUT_MODE_SWITCH:-30}"
export TIMEOUT_COO_INSTALL="${TIMEOUT_COO_INSTALL:-120}"
export TIMEOUT_PERSES_READY="${TIMEOUT_PERSES_READY:-90}"
export TIMEOUT_RS_CLEANUP="${TIMEOUT_RS_CLEANUP:-60}"
export TIMEOUT_CLUSTER_IMPORT="${TIMEOUT_CLUSTER_IMPORT:-120}"
export TIMEOUT_MW_STUCK="${TIMEOUT_MW_STUCK:-120}"

# --- E2E Test Timeouts ---
export TIMEOUT_E2E_RECONCILE="${TIMEOUT_E2E_RECONCILE:-90}"
export TIMEOUT_E2E_MODE_SWITCH="${TIMEOUT_E2E_MODE_SWITCH:-60}"
export TIMEOUT_RS_INTERVAL_PROPAGATION="${TIMEOUT_RS_INTERVAL_PROPAGATION:-180}"

# --- Right-sizing evaluation intervals (MCOA, ACM 5.1+) ---
# Defaults and inclusive bounds of the MCOA contract, shared by rs-e2e, rs-status
# and rs-collect-must-gather. The *_TEST values are what phase 10b writes.
export RS_EVAL_INTERVAL_DEFAULT="${RS_EVAL_INTERVAL_DEFAULT:-5m}"
export RS_EVAL_INTERVAL_MIN="${RS_EVAL_INTERVAL_MIN:-5m}"
export RS_EVAL_INTERVAL_MAX="${RS_EVAL_INTERVAL_MAX:-1h}"
export RS_EVAL_INTERVAL_1D_DEFAULT="${RS_EVAL_INTERVAL_1D_DEFAULT:-15m}"
export RS_EVAL_INTERVAL_1D_MIN="${RS_EVAL_INTERVAL_1D_MIN:-15m}"
export RS_EVAL_INTERVAL_1D_MAX="${RS_EVAL_INTERVAL_1D_MAX:-6h}"
export RS_EVAL_INTERVAL_TEST="${RS_EVAL_INTERVAL_TEST:-10m}"
export RS_EVAL_INTERVAL_1D_TEST="${RS_EVAL_INTERVAL_1D_TEST:-30m}"

# --- Non-OpenShift vendor simulation (rs-e2e phase 9f, ACM 5.0+) ---
# MCOA honours the mcoa-override-vendor annotation ahead of the vendor label
# (internal/addon/common/managedcluster.go), which lets an OpenShift spoke
# exercise the non-OpenShift rendering and probe paths. The annotation key is
# fixed by MCOA, so it is not configurable here. On ACM 5.0 the annotation alone
# never re-renders: MCOA's AgentDeployTriggerClusterFilter compares labels only,
# so phase 9f also sets the rs-e2e-vendor-trigger label (to a new value each
# run) to raise the event. Later MCOA also re-renders on the annotation itself.
# That label is fixed too: a later run finds what a killed run left behind by
# it, so it must not change between runs.
# RS_VENDOR_OVERRIDE_VALUE must be non-empty and not "OpenShift".
export RS_VENDOR_OVERRIDE_VALUE="${RS_VENDOR_OVERRIDE_VALUE:-AKS}"
# ManagedCluster phase 9f overrides. Empty (the default) picks the first
# available OpenShift spoke, by name, whose MCOA addon is available. This is a
# ManagedCluster name, not a kube context.
export RS_VENDOR_SPOKE="${RS_VENDOR_SPOKE:-}"
# Phase 9f never picks the hub (the ManagedCluster labelled local-cluster=true)
# on its own, and skips when there is no other spoke. Set this true to override
# the hub instead. On ACM 5.0 MCOA renders no COO chart for a non-OpenShift
# cluster, so while the override holds the hub also loses its monitoring
# UIPlugin, its Perses dashboards and (when MCOA installed it) COO; they come
# back when the override is lifted.
export RS_VENDOR_ALLOW_LOCAL_CLUSTER="${RS_VENDOR_ALLOW_LOCAL_CLUSTER:-false}"
# MCOA ships COO resources to OpenShift spokes only: the monitoring UIPlugin
# when a UI feature such as incident detection is on, and the COO install
# itself (its OLM Subscription) when no COO was installed outside MCOA. The
# override makes the work agent delete them from the chosen spoke, and lifting
# it recreates them (COO through OLM). Phase 9f skips such a spoke unless this
# is true.
export RS_VENDOR_ALLOW_COO_CHURN="${RS_VENDOR_ALLOW_COO_CHURN:-false}"
# How long phase 9f waits for MCOA to re-render the ManifestWork after the
# override is set or lifted.
export TIMEOUT_VENDOR_RERENDER="${TIMEOUT_VENDOR_RERENDER:-120}"
# How long phase 9f waits for the work agent to apply the current ManifestWorks
# (baseline and override) and, under the override, for statusFeedback to
# refresh and the addon to turn available (plus TIMEOUT_MCA_STABLE).
export TIMEOUT_MCA_AVAILABLE="${TIMEOUT_MCA_AVAILABLE:-120}"
# How long the addon must stay Available=True/ProbeAvailable before phase 9f
# counts it as available. A single True read straight after a spec change can
# still be the condition from before it. The baseline RS PrometheusRule count
# must hold this long too.
export TIMEOUT_MCA_STABLE="${TIMEOUT_MCA_STABLE:-30}"
# Lifting the override makes MCOA re-render the OpenShift-only resources, which
# the work agent must delete and recreate on the spoke before the addon can be
# probed green again. Measured at ~2.5 min on a SNO hub, so this is deliberately
# more generous than the two above — phase 9f must not hand a degraded addon to
# the phases that follow it. Phase 9f also gives the baseline addon, and the
# addon of a cluster whose leftover override it just lifted, this long (plus
# TIMEOUT_MCA_STABLE) to turn available.
export TIMEOUT_MCA_RECOVERY="${TIMEOUT_MCA_RECOVERY:-300}"

# --- Monitoring UIPlugin ACM block (ACM-48605) ---
# The ACM console reads these two endpoints out of the UIPlugin. MCOA writes
# them as literals (ACM 5.0: charts/coo/templates/monitoring-plugin.yaml; 5.1
# and later: reconcileUIPlugin in internal/coo/resource/resource.go), so the
# defaults are what every hub should carry. Override them only to test an MCOA
# build that changes those literals.
# MCOA rewrites the whole UIPlugin spec in one reconcile, so a check that runs
# straight after a feature toggle needs a convergence budget of its own.
export TIMEOUT_UIPLUGIN_ACM="${TIMEOUT_UIPLUGIN_ACM:-60}"
export RS_UIPLUGIN_NAME="${RS_UIPLUGIN_NAME:-monitoring}"
export RS_UIPLUGIN_ALERTMANAGER_URL="${RS_UIPLUGIN_ALERTMANAGER_URL:-https://alertmanager.open-cluster-management-observability.svc:9095}"
export RS_UIPLUGIN_THANOS_URL="${RS_UIPLUGIN_THANOS_URL:-https://rbac-query-proxy.open-cluster-management-observability.svc:8443}"

# --- Percentile profile E2E (JSON arrays; CPU and memory are independent) ---
export RS_PROFILE_CPU_TEST="${RS_PROFILE_CPU_TEST:-[\"P90\",\"P95\"]}"
export RS_PROFILE_MEMORY_TEST="${RS_PROFILE_MEMORY_TEST:-[\"Max OverAll\",\"P99\"]}"
export TIMEOUT_RS_PROFILE_PROPAGATION="${TIMEOUT_RS_PROFILE_PROPAGATION:-180}"

# --- Data-plane Workloads ---
export RS_NS_WORKLOAD_NS="${RS_NS_WORKLOAD_NS:-offline-workload}"
export RS_NS_OVERESTIMATED_NS="${RS_NS_OVERESTIMATED_NS:-rs-test-overestimated}"
export RS_NS_IDEAL_NS="${RS_NS_IDEAL_NS:-rs-test-ideal}"
export RS_VM_WORKLOAD_NS="${RS_VM_WORKLOAD_NS:-auto-vm-test}"
export RS_VM_SSH_PUBLIC_KEY="${RS_VM_SSH_PUBLIC_KEY:-}"
export TIMEOUT_METRICS_WAIT="${TIMEOUT_METRICS_WAIT:-1800}"
export TIMEOUT_VM_BOOT="${TIMEOUT_VM_BOOT:-600}"
export TIMEOUT_HUB_METRIC_PROPAGATION="${TIMEOUT_HUB_METRIC_PROPAGATION:-600}"
