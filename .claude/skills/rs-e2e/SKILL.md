# Right-Sizing E2E Validation

Run end-to-end validation of right-sizing resource lifecycle on the current cluster using `bin/rs-e2e`.

## Arguments (optional)

- `--release 2.16|2.17|5.0|5.1` — ACM release (required when testing 5.0 custom images on a 2.17 cluster; auto-detected from MCH otherwise)
- `--skip-uninstall` — Skip destructive phases (13-16); runs core validation only
- `--mode-switch` — Also test MCO-to-MCOA mode switching (adds phases 5-12, 15-16)
- `--build mco|mcoa|both` — Build, push, and apply custom image(s) before running tests
- `--image-override` — Apply existing `image-override.json` without building
- `--phases 0-3,5,9a` — Run specific phases (comma-separated, ranges OK)
- `--percentile-profiles` — Run opt-in profile phase 10p only (unless `--phases` is also set). Cannot be combined with `--data-plane`
- `--data-plane` — Include data-plane validation phases 17-22, including workload (20w) and pod (20p) metrics when the CRD has those fields
- `--skip-vm` — Skip VM workload phases (18, 21, 21a, 21b)
- `--no-metrics-wait` — Skip the 30-minute metrics collection wait (phase 19)
- `--skip-perses-check` — Skip COO/Perses dashboard verification (also skips the 21b Perses stat-panel check; the monitoring UIPlugin ACM block, ACM-48605, is still checked)
- `--yes` / `-y` — Auto-confirm destructive phases (13, 14, 15)
- `mco` or `mcoa` — Force testing a specific mode (default: auto-detect)

## Workflow

Run `bin/rs-e2e` with the appropriate flags. The script is fully automated and handles all phases.

### Map user request to flags

| User wants | Command |
|------------|---------|
| Quick validation | `bin/rs-e2e --skip-uninstall` |
| Core tests (phases 0-4a, 13-14) | `bin/rs-e2e` |
| Full run with mode switching | `bin/rs-e2e --mode-switch` |
| Full run, no prompts | `bin/rs-e2e --mode-switch --yes` |
| Build MCO image then test | `bin/rs-e2e --build mco` |
| Build both images then test | `bin/rs-e2e --build both --mode-switch` |
| Deploy existing override then test | `bin/rs-e2e --image-override` |
| Specific phases | `bin/rs-e2e --phases 0-3,5,9a` |
| Evaluation interval checks | `bin/rs-e2e --phases 10b,10c,10d` |
| Percentile profile checks | `bin/rs-e2e --percentile-profiles` |
| Force MCOA mode | `bin/rs-e2e mcoa` |
| Test 5.0 images on 2.17 cluster | `bin/rs-e2e --release 5.0 --skip-uninstall` |
| Test 5.0 with data-plane + VMs | `bin/rs-e2e --release 5.0 --data-plane --yes` |
| Test 2.16 behavior | `bin/rs-e2e --release 2.16 --skip-uninstall` |
| Full run + data-plane (no VMs) | `bin/rs-e2e --mode-switch --data-plane --skip-vm --yes` |
| Data-plane only | `bin/rs-e2e --phases 17-22` |
| Data-plane, skip metrics wait | `bin/rs-e2e --data-plane --no-metrics-wait` |

### Execution

Run the script and stream its output to the user:

```bash
bin/rs-e2e [flags]
```

The script prints phase-by-phase results with PASS/FAIL status and a summary table at the end.

### Retry policy

If phases fail, diagnose using the troubleshooting tables below and attempt a fix. Then re-run only the failed phases with `--phases`, together with the phases they build on: 1 for phases 3, 4, 4a, 11, 12, 16 and 17 when right-sizing was off before the run (the flags go back when a run ends), and 17 (18 for VMs) and 19 for phases 20-21b.

- **Maximum 2 retry attempts** per failed phase (3 total runs including the original)
- After 2 retries, **stop** and report: which phases failed, the `PHASE_FAIL_REASON`, what was tried, and the likely root cause
- **Fix infrastructure issues** before retrying — these fixes count toward the retry limit:
  - Spoke `Available: Unknown` → `add-managed-cluster add <spoke> --force-import --sync-pull-secret`
  - MCO not installed → `setup-observability install`
  - Stuck ManifestWorks on local-cluster → `setup-observability install --force-cleanup-mw`
  - MCO operator at 0 replicas → `oc scale deploy multicluster-observability-operator -n open-cluster-management --replicas=1`
  - Stale operator state → restart the relevant operator pod
- **Stop immediately** on unrecoverable failures: cluster API unreachable (powered off/wrong kubeconfig context), no credentials, no `oc`/`kubectl` in PATH
- Do NOT retry the same fix twice — if the first fix didn't work, try a different approach or stop

### Phases reference

| Phase | Test | Requires | Releases |
|-------|------|----------|----------|
| 0 | Pre-flight (cluster state detection) | — | 2.16, 2.17, 5.0 |
| 0a | Auto-migration (legacy Policy cleanup) | — | **5.0 only** |
| 1 | Baseline resource verification | — | 2.16, 2.17, 5.0 |
| 2a | Disable namespace RS (MCO) | — | 2.16, 2.17 |
| 2b | Swap features (ns on, virt off) (MCO) | — | 2.16, 2.17 |
| 2c | Disable all RS features (MCO) | — | 2.16, 2.17 |
| 2d | Re-enable all RS features (MCO) | — | 2.16, 2.17 |
| 2e | NamespaceBinding change (MCO) | — | 2.16, 2.17 |
| 3 | Spoke PrometheusRule validation (MCO) | — | 2.16, 2.17 |
| 4 | ConfigMap propagation (MCO) | yq v4 | 2.16, 2.17 |
| 4a | ConfigMap coexistence (MCO+MCOA) | — | **2.17 only** |
| 5 | MCO → MCOA switch + Perses dashboards | `--mode-switch` | **2.17 only** |
| 6 | SpecHash freshness after ADC change | `--mode-switch` | 2.17, 5.0 |
| 7 | ConfigMap predicate side-effect | `--mode-switch` | 2.17, 5.0 |
| 8 | Placement filter (cluster selection) | `--mode-switch` | 2.17, 5.0 |
| 9a | Disable namespace RS (MCOA) | `--mode-switch` | 2.17, 5.0 |
| 9b | Swap features (MCOA) | `--mode-switch` | 2.17, 5.0 |
| 9c | Disable all RS features (MCOA) | `--mode-switch` | 2.17, 5.0 |
| 9d | Re-enable all RS features (MCOA) | `--mode-switch` | 2.17, 5.0 |
| 9e | NamespaceBinding change (MCOA) | `--mode-switch` | 2.17, 5.0 |
| 9f | Non-OpenShift vendor (MCOA) | — (in the 5.0 default set) | **5.0+** |
| 9g | Workload/pod toggle (MCOA) | CRD has the fields | **5.1+** |
| 10a | ConfigMap propagation (MCOA) | `--mode-switch`, yq v4 | 2.17, 5.0 |
| 10b | Evaluation interval propagation (MCOA) | `--release 5.1`, yq v4 | **5.1 only** |
| 10c | Evaluation interval validation/write-back (MCOA) | `--release 5.1`, yq v4 | **5.1 only** |
| 10d | Evaluation interval defaults/no-backfill (MCOA) | `--release 5.1`, yq v4 | **5.1 only** |
| 10p | Percentile profiles (MCOA, opt-in) | `--percentile-profiles` or `--phases 10p`, yq v4, existing MCOA | **5.0+** |
| 11 | MCOA → MCO switch | `--mode-switch` | **2.17 only** |
| 12 | Version mismatch (any annotation value) | `--mode-switch` | **2.17 only** |
| 13 | Uninstall cleanup — MCO mode | Destructive (prompts) | 2.16, 2.17 |
| 14 | Uninstall cleanup — MCOA mode + Perses | Destructive (prompts) | **2.17 only** |
| 15 | MCOA uninstall + reinstall | `--mode-switch`, destructive | **2.17 only** |
| 16 | Mode switch after reinstall + Perses | `--mode-switch` | **2.17 only** |
| 17 | Deploy namespace workloads to spoke | `--data-plane` | 2.16, 2.17, 5.0 |
| 18 | Deploy VM workloads to spoke | `--data-plane` | 2.16, 2.17, 5.0 |
| 19 | Metrics collection wait (~30 min) | `--data-plane` | 2.16, 2.17, 5.0 |
| 20 | Namespace metrics validation (Thanos) | `--data-plane` | 2.16, 2.17, 5.0 |
| 20w | Workload metrics validation (Thanos) | `--data-plane`, workload CRD field, yq v4 for a YAML blob | **5.1+** |
| 20p | Pod metrics validation (Thanos) | `--data-plane`, pod CRD field, yq v4 for a YAML blob | **5.1+** |
| 21 | VM metrics validation (Thanos) | `--data-plane` | 2.16, 2.17, 5.0 |
| 21a | VM dashboard stat/table consistency (Thanos) | `--data-plane` | 2.16, 2.17, 5.0 |
| 21b | Stopped VM exclusion + Perses stat check (ACM-41141, MCOA #620/#621/#623; Perses part MCOA mode only) | `--data-plane` | 2.16, 2.17, 5.0 |
| 22 | Data-plane cleanup | `--data-plane` | 2.16, 2.17, 5.0 |

## Troubleshooting failures

If the script fails or a phase reports FAIL:

1. **Pre-flight (phase 0) failures**: The script auto-detects and fixes most stale state. If it can't fix it, check `bin/rs-status` output and the error message.

2. **Image override not taking effect**: MCH in Pending state won't reconcile image overrides. The script handles this by:
   - Patching `mch-image-manifest-*` ConfigMap for MCOA image (MCO reads MCOA image from this CM, not from `image-override`)
   - Patching MCO deployment directly if image doesn't match
   - Waiting 120s for MCO pod to run the expected image

3. **Phase 8 (placement filter)**:
   - Use `placementConfiguration` key (not `placementFilter`) with YAML content
   - Use yaml.v2 lowercased field names for OCM types: `requiredclusterselector`, `labelselector`, `matchlabels`
   - Validate filtering via ManifestWork PrometheusRule distribution, not PlacementDecisions

4. **Phases 10b-10d (evaluation intervals)**: Require detected ACM >= 5.1, or explicit `--release 5.1` opt-in; older releases skip even with a custom MCOA image. The explicit override selects only 10b-10d by default. They need `yq` v4 to edit the YAML `prometheusRuleConfig` and fail without it. The capability probe sets sentinel percentage `125` with intervals `10m`/`30m` and polls until every expected namespace target (MCOA ManifestWork + OpenShift vendor + placement match) renders all three; an unsupported MCOA or a dead pipeline fails the probe. Case 1 in 10c removes the interval keys and restarts MCOA, so the new pod has no cached last-valid value and the cold-cache fallback to the defaults is deterministic. If the phases skip, check the release gate or `--data-plane` reason.

5. **IsMCOTerminating stale state**: After MCO deletion, the operator caches a terminating flag in memory. The script detects this in phase 0 and restarts the operator pod.

6. **Phase 3 (spoke validation) failures**: Common causes:
   - Spoke cluster `Available: Unknown` — registration agent stopped updating lease. Fix with `bin/add-managed-cluster add <spoke> --force-import`.
   - Policy `rs-prom-rules-policy` shows `unknown` compliance — spoke is unreachable or `KlusterletAddonConfig` is missing (required for `config-policy-controller` addon).
   - Unreachable spoke contexts are skipped with an info message, not a hard failure.

7. **Phase 4a (ConfigMap coexistence) failures**: Tests that RS ConfigMaps survive when MCOA is deployed alongside MCO. Failure means MCOA is deleting ConfigMaps it shouldn't own. Check ADC `rightSizingDelegated` value — must be `"false"` in MCO mode.

8. **Stuck ManifestWorks blocking phases 5/14**: The script calls `cleanup_stuck_mcoa_mw()` at phase 5 entry and passes `--force-cleanup-mw` to `setup-observability install` in reinstall phases. If ManifestWorks are stuck in Deleting on `local-cluster`, the script handles it automatically.

9. **Stock ACM image limitations**: Stock ACM 2.16.0 image does NOT clean up RS resources on MCO deletion and does NOT support MCOA mode. Use custom images (via `--build` or `--image-override`) for full test coverage.

10. **Phase 21b failures** (details: `docs/TROUBLESHOOTING.md`, section "Phase 21b: Perses Stat-Panel Check"):
   - `Thanos query path returns no data (token/RBAC?)` — rbac-query-proxy answered with no data. Check `oc whoami` on the hub and the user's cluster access. Nothing was stopped.
   - `hub does not count running fedora-vm-2 after …s` — the VM was (re)started less than one metrics push (300 s) ago, or its metrics are not collected. Rerunning is safe; the phase waits up to `TIMEOUT_HUB_METRIC_PROPAGATION`.
   - `'Total … Overestimation' is not pinned with @ end()` / `… keeps counting it (MCOA #620/#621/#623 missing?)` — the deployed MCOA image lacks the fix (e.g. 2.17 before #623). A product finding, not an infra problem — do not retry.
   - `… (lag)` — the hub still counted the VM as running at the range end after retries; rerun once.
   - `@ end() not honored` / `1-week @ end() path check …` — the hub query path (query-frontend / query engine) does not evaluate `@ end()` as Perses needs. Report it; do not retry.
   - `control: the pre-fix query shows no data …` — the range did not cover the VM's running period, so the check proved nothing. Check hub metrics for `fedora-vm-2` before the stop.

11. **Phase 9f (non-OpenShift vendor)**:
   - `MCOA metrics collection is on …` (warning) — the ACM-48483 rendering checks only catch a regression while MCOA platform and user-workload metrics collection are off; turn both off to cover it. The phase still runs, and its PASS line in the summary carries a `not covered: …` note (also listing any other check the run could not cover).
   - Skips name the reason: no qualifying spoke (set `RS_VENDOR_SPOKE`; a hub-only lab skips by default, see `RS_VENDOR_ALLOW_LOCAL_CLUSTER`), a `mcoa-override-vendor` annotation rs-e2e did not set, the hub with the platform metrics UI on, or a spoke that MCOA ships COO resources to — the monitoring UIPlugin, and the COO install itself when MCOA made it (`RS_VENDOR_ALLOW_COO_CHURN=true` allows it).
   - `Could not read the MCOA ManagedClusterAddOn on: …` (failure) — an API or RBAC error while picking the spoke; it is not treated as an unhealthy addon.
   - `0 can mean the right-sizing placements do not select …` — the spoke gets no RS rules, so there is no baseline; name a spoke the placements select in `RS_VENDOR_SPOKE`.
   - `Skipping every later phase: phase 9f could not lift the vendor override from …` (error) — the lift failed 3 times 10 s apart; every later phase is recorded as SKIP `not run: …`, and `e2e_on_exit` tries the lift again. If that also fails, lift it by hand (next bullet).
   - A killed run (SIGKILL) leaves the override on its spoke; the next 9f run lifts every override labelled `rs-e2e-vendor-trigger` first, then waits up to `TIMEOUT_MCA_RECOVERY` for those addons to recover. To lift one by hand, remove the annotation and the label in one `oc patch managedcluster <name> --type=merge`.

## Environment variables

Timeouts (set in `bin/rs-e2e` or `config.sh`):

- `TIMEOUT_E2E_RECONCILE` — Seconds to wait after MCO spec patches (default: 90)
- `TIMEOUT_E2E_MODE_SWITCH` — Seconds to wait after annotation changes (default: 60)
- `TIMEOUT_RS_INTERVAL_PROPAGATION` — Seconds to wait for interval propagation, probing, and write-back (default: 180)
- `RS_EVAL_INTERVAL_TEST` — Rolling interval used by phase 10b (default: `10m`)
- `RS_EVAL_INTERVAL_1D_TEST` — Daily interval used by phase 10b (default: `30m`)
- `TIMEOUT_RS_PROFILE_PROPAGATION` — Seconds to wait for profile write-back (default: `180`)
- `RS_PROFILE_CPU_TEST` — JSON CPU profile list used by phase 10p (default: `["P90","P95"]`)
- `RS_PROFILE_MEMORY_TEST` — JSON memory profile list used by phase 10p (default: `["Max OverAll","P99"]`)
- `TIMEOUT_PERSES_DASHBOARD` — Seconds to wait for Perses dashboard convergence (default: 300)
- `TIMEOUT_UIPLUGIN_ACM` — Seconds to wait for the monitoring UIPlugin `acm` block to converge on ACM 5.0+; older hubs wait at most 10 s (default: 60, in `config.sh`)
- `TIMEOUT_VENDOR_RERENDER` — Seconds to wait for MCOA to re-render after phase 9f sets or lifts the vendor override (default: 120, in `config.sh`)
- `TIMEOUT_MCA_AVAILABLE` — Seconds phase 9f waits for the work agent to apply the current ManifestWorks (baseline and override) and, under the override, for the addon to turn available (default: 120, in `config.sh`)
- `TIMEOUT_MCA_STABLE` — Seconds the addon must stay available to count as available in phase 9f; the baseline RS PrometheusRule count must hold as long (default: 30, in `config.sh`)
- `TIMEOUT_MCA_RECOVERY` — Seconds to wait for the addon to recover after phase 9f lifts the override, to be available for the baseline, and to recover on a cluster whose leftover override was just lifted (default: 300, in `config.sh`)
- `TIMEOUT_COO_INSTALL` — Seconds to wait for COO installation before checking Perses (default: 120, in `config.sh`)
- `TIMEOUT_MW_STUCK` — Seconds before a deleting ManifestWork is considered stuck (default: 120, in `config.sh`)
- `TIMEOUT_MCO_READY` — Seconds to wait for MCO readiness in pre-flight (default: 300, in `config.sh`)
- `TIMEOUT_ROLLOUT` — Seconds to wait for deployment rollouts (default: 120, in `config.sh`)
- `TIMEOUT_RS_CLEANUP` — Seconds to wait for RS resource cleanup verification (default: 60, in `config.sh`)
- `TIMEOUT_METRICS_WAIT` — Seconds to wait for Thanos metrics ingestion in phase 19 (default: 1800, in `config.sh`)
- `TIMEOUT_VM_BOOT` — Seconds to wait for VM workload boot in data-plane phases (default: 600, in `config.sh`)

Phase 9f and the UIPlugin check (set in `config.sh`):

- `RS_VENDOR_OVERRIDE_VALUE` — Vendor written to `mcoa-override-vendor`; must not be empty or `OpenShift` (default: `AKS`)
- `RS_VENDOR_SPOKE` — ManagedCluster to override (a ManagedCluster name, not a kube context). Empty picks the first available OpenShift spoke whose MCOA addon is available (default: empty)
- `RS_VENDOR_ALLOW_LOCAL_CLUSTER` — Let phase 9f override the hub (the ManagedCluster labelled `local-cluster=true`) when it is named in `RS_VENDOR_SPOKE` or no spoke qualifies; on 5.0 this also withdraws the hub's UIPlugin, Perses dashboards and MCOA-installed COO while the override holds. A hub-only lab (no spoke) skips 9f unless this is `true` (default: `false`)
- `RS_VENDOR_ALLOW_COO_CHURN` — Let phase 9f override a spoke that MCOA ships COO resources to (the monitoring UIPlugin, and the COO install itself when MCOA made it); the override removes them and the lift recreates them (default: `false`)
- `RS_UIPLUGIN_NAME`, `RS_UIPLUGIN_ALERTMANAGER_URL`, `RS_UIPLUGIN_THANOS_URL` — UIPlugin name and the expected `acm` endpoints; MCOA writes them as literals, so change them only to test a build that changes them

Data-plane workload namespaces (set in `config.sh`):

- `RS_NS_WORKLOAD_NS` — Namespace for namespace workloads on spoke (default: `offline-workload`)
- `RS_VM_WORKLOAD_NS` — Namespace for VM workloads on spoke (default: `auto-vm-test`)

Spoke cluster contexts (set in `config.sh`):

- `NAMESPACE_SPOKE_CONTEXT` — kubectl context for namespace spoke cluster (default: `namespace-spoke`)
- `VM_SPOKE_CONTEXT` — kubectl context for virtualization spoke cluster (default: `vm-spoke`)

## Debugging failed phases

When a phase fails, use the `PHASE_FAIL_REASON` in the output to guide diagnosis. Common patterns:

### Cluster/infrastructure issues

| Fail reason | Root cause | Diagnosis |
|-------------|-----------|-----------|
| `Cluster unreachable` | Kubeconfig context wrong or cluster down | `oc --context=hub cluster-info` |
| `ACM not installed` | No MCH on the cluster | `bin/install-custom-acm` |
| `MCO not Ready after Xs` | MCO stuck installing — check conditions | `oc get mco observability -o jsonpath='{.status.conditions}'` |
| `MCO not Ready after Xs` | MCO operator not running (0 replicas) | `oc get deploy multicluster-observability-operator -n open-cluster-management` — scale back to 1 if needed |
| `MCO not installed or not ready` | The `[ERROR]` lines above it say which: the hub did not answer for a minute, the MCO CR is not Ready or could not be read, or its installation failed | `oc --context=hub get --raw /version`; when that answers, see the `MCO not Ready after Xs` rows above |
| `local-cluster not available` | Registration agent stale after hub change | `bin/add-managed-cluster add hub --force-import` |
| `No managed clusters found` | ManagedCluster resources missing | `oc get managedcluster` |
| `MCO image override not applied` | MCH in Pending state blocks reconciliation | Check `bin/image-override apply`, patch deployment directly |

### ConfigMap lifecycle issues

| Fail reason | Root cause | Diagnosis |
|-------------|-----------|-----------|
| `RS resource verification failed` | Resources missing — operator may not be running | Check operator replicas: `oc get deploy multicluster-observability-operator -n open-cluster-management`. If 0, scale to 1 and retry |
| `RS resource verification failed` | MCOA create-delete loop — delegation signal broken | Check ADC `rightSizingDelegated` value and MCOA logs |
| `Feature toggle verification failed` | Resources missing after feature toggle — operator not reconciling | Check operator pod status and logs. If operator is down or crashlooping, fix it first |
| `Baseline RS ConfigMaps missing` | MCO hasn't created ConfigMaps yet | Wait for MCO reconciliation or check MCO Ready status |

### Mode switch issues

| Fail reason | Root cause | Diagnosis |
|-------------|-----------|-----------|
| `Failed to switch to MCO/MCOA mode` | The annotation on the MCO CR could not be read or changed | Read the API error above it. A switch that does not settle in time fails later, in the checks of the phase: then check the operator logs |
| `N assertion(s) failed after the MCOA->MCO switch` (phase 11), `N assertion(s) failed during the switch to MCOA mode and back` (phase 16) | The `[ERROR]` lines above it name the failed checks. When the ADC is not `disabled`: the Analytics controller hasn't reconciled | Check MCO operator pod logs for `rs - syncing` |
| `Empty specHash values` | Addon framework hasn't computed specHash for MCA | Restart MCOA: `oc rollout restart deploy/multicluster-observability-addon-manager -n open-cluster-management-observability` |

### Policy/ManifestWork issues

| Fail reason | Root cause | Diagnosis |
|-------------|-----------|-----------|
| `Policy already exists, or could not be read` | Stale Policy from previous test run, or a failed API read | When the Policy is there, delete it manually in `open-cluster-management-global-set` (or the `namespaceBinding` of its feature) |
| `N assertion(s) failed for the ConfigMap change in MCO mode` | Phase 4 — the `[ERROR]` lines above it name the failed checks. A Policy without `(120/100)`: MCO didn't regenerate it after the ConfigMap update | Read ConfigMap data directly (`oc get cm rs-namespace-config -n open-cluster-management-observability -o yaml`) — if data is corrupted/invalid, fix the ConfigMap first. Otherwise check MCO operator logs, restart if needed |
| `N assertion(s) failed for the ConfigMap change in MCOA mode` | Phase 10a — the `[ERROR]` lines above it name the failed checks. A rule without the new percentage: MCOA didn't regenerate the ManifestWork | Check MCOA logs and MCA specHash |
| `N assertion(s) failed in MCO mode with incident detection on` | Phase 4a — the `[ERROR]` lines above it name the failed checks. RS PrometheusRules or dashboards that exist: MCOA created them although `rightSizingDelegated=false` | Then it is a code bug — delegation guard not working |

### General diagnosis commands

```bash
# Check rs-status for full dashboard
bin/rs-status

# Check MCO operator deployment status (first thing to check for any failure)
oc get deploy multicluster-observability-operator -n open-cluster-management

# Check MCO operator logs
oc logs deploy/multicluster-observability-operator -n open-cluster-management --tail=50

# Check MCOA logs
oc logs deploy/multicluster-observability-addon-manager -n open-cluster-management-observability --tail=50

# Check ADC state
oc get addondeploymentconfig multicluster-observability-addon \
  -n open-cluster-management-observability \
  -o jsonpath='{.spec.customizedVariables}' | python3 -m json.tool

# Check ManifestWorks for a cluster
oc get manifestwork -n local-cluster --no-headers
```

## Important notes

- `--build` requires `podman`/`docker` and registry access. Always builds with `--platform linux/amd64` and `--no-cache`.
- Destructive phases (13, 14, 15) prompt for confirmation unless `--yes` is passed.
- If any phase fails, the script continues with remaining phases and reports all results in the summary.
- The script works with a current context of its own (a temporary kubeconfig file) and does not change yours.
- On exit, also after Ctrl-C, the script restores the right-sizing settings it changed (flags, `namespaceBinding`, `incidentDetection`, `prometheusRuleConfig`, `placementConfiguration`), and removes the test objects of an interrupted phase from the hub. The mode stays as the last phase left it, and the workloads of phases 17 and 18 stay on the spokes until phase 22. What it cannot put back or remove it prints, and it then exits non-zero; a run that ends without an MCO CR (phases 13 and 14 delete it) prints the flags and the ConfigMaps it had, but keeps the exit status of the tests.
