# Percentile profiles in acm-tools

Namespace, virtualization, workload, and pod right-sizing configure CPU and memory
independently through `cpuAggregator` and `memoryAggregator` inside the
`prometheusRuleConfig` string in `rs-namespace-config`, `rs-virt-config`,
`rs-workload-config`, and `rs-pod-config`.

```yaml
data:
  prometheusRuleConfig: |
    recommendationPercentage: 110
    cpuAggregator: [P90, P95]
    memoryAggregator: [Max OverAll, P99]
```

Keep existing namespace/label filters and other configuration fields when editing
these lists. JSON and YAML representations are supported. YAML reads require
yq v4; an unavailable or incompatible parser is reported as an error,
not as absent configuration. JSON-only reads do not require yq.

The supported names follow the MCOA implementation:

| Input | Rendered behavior |
| --- | --- |
| `Max OverAll` | `max_over_time` over daily input samples |
| `P1` through `P99` | `quantile_over_time` with the corresponding fraction |
| `p90`, `P01`, surrounding whitespace | Canonical labels `P90`, `P1`; whitespace trimmed |
| Duplicate names, including canonical aliases | One rendered profile per canonical name |
| Missing, null, or empty list | Defaults: `Max OverAll`, `P99`, `P95` |
| `P0`, `P100`, `P99.5`, `P999`, `M80` | Invalid list; do not silently retain just its valid entries |

For an invalid profile name, a capable MCOA restores the last valid list for that
ConfigMap and resource, or its defaults when that cache is empty. A wrong field
type, such as a scalar instead of a list, can fail decoding before that validation
path; fix the field type explicitly. Diagnostics cannot reconstruct an operator's
in-memory cache and therefore report invalid configuration with unknown effective
profiles.

These lists add labeled entries to the existing daily groups; they do not add
PrometheusRule resources. Recommendations retain `recommendationPercentage`
headroom. CPU and memory have separate profile selections in compatible dashboards.
This tool change validates generated rules; it does not change dashboard code or
assert that a full day of metric samples has already been collected.

The contract was checked against MCOA's
[profile parser and resolver](https://github.com/stolostron/multicluster-observability-addon/blob/f2a6783e7ba648c7126c49f71da506569e74c449/internal/analytics/rightsizing/rulebuilder.go)
and [validation/write-back handler](https://github.com/stolostron/multicluster-observability-addon/blob/f2a6783e7ba648c7126c49f71da506569e74c449/internal/analytics/rightsizing/handlers/handler.go).
An older deployed image can ignore these fields. Release overrides do not prove
support: phase `10p` checks actual ManifestWork content and fails if the expected
profiles never appear.

## E2E validation

```bash
bin/rs-status --hub-only
bin/rs-e2e --percentile-profiles

RS_PROFILE_CPU_TEST='["P75","P90"]' \
RS_PROFILE_MEMORY_TEST='["Max OverAll","P99"]' \
TIMEOUT_RS_PROFILE_PROPAGATION=240 \
bin/rs-e2e --phases 10p
```

ACM 2.16 and 2.17 render only `Max OverAll`. Status and must-gather report that
fixed set and do not call the 5.x default list drift. Phase `10p` skips on those
releases. When testing current MCO/MCOA images on an ACM 2.17 hub, pass
`--release 5.0` to `rs-status` and `rs-e2e` to select MCOA-only behavior.
Automatic release detection reads the installed MCH version, not the custom
operator image. This flag does not update the cluster's API schema or dependent
images.

The phase operates on enabled namespace, virtualization, workload, and pod features
in an existing MCOA deployment. Disabled features are reported and skipped. No
enabled feature produces SKIP; an enabled feature with no eligible placement target
produces FAIL. Expected targets are OpenShift ManagedClusters with the observability
addon and matching label/claim predicates. Each ConfigMap may select different
clusters, and a rule missing from an expected target fails the check.

Namespace checks cover namespace-level and cluster-level daily groups, including
request, usage, recommendation, and namespace quota (`request_hard`) records.
Virtualization checks cover those two groups with request, usage and recommendation.
Workload and pod checks cover one daily group each (`acm-right-sizing-workload-1d.rules`
and `acm-right-sizing-pod-1d.rules`) with request, limit, usage, and recommendation
records. The checks verify the exact profile sets, quantile fractions, recommendation
headroom, and unchanged rolling groups. CPU and memory failures are tested separately
after warming the operator's valid configuration. Every mutation must succeed before
its effects are checked. The phase also checks absent/empty lists, canonicalization
and duplicates, and removes previously configured profiles to verify they disappear.

Before mutation, the phase captures each original ConfigMap blob and UID. It
patches only `prometheusRuleConfig`, checks unrelated fields and placement for
preservation, then restores the original blob and waits for its original profiles.
EXIT cleanup retries pending restoration; INT/TERM handlers also reach cleanup.
The UID check prevents overwriting a replacement ConfigMap. Cleanup reports API
failures and cannot run after SIGKILL. An operator may backfill absent aggregator
keys after restoration; effective original profiles must still match.

Use a development cluster where no concurrent editor or GitOps process is changing
these ConfigMaps during the test. The default phase sets and `--phases 10` do not
enable `10p`. Run profile mutations separately from `--data-plane` checks.

## Status and offline analysis

```bash
bin/rs-status --hub-only
bin/rs-status --json
bin/rs-collect-must-gather --skip-spoke --analyze
bin/rs-collect-must-gather analyze --release 5.0 ./must-gather-example
```

In MCOA mode, status includes configured/effective CPU and memory lists and observed
daily-group profiles per cluster. JSON exposes them under
`profiles["rs-namespace-config"]`, `profiles["rs-virt-config"]`,
`profiles["rs-workload-config"]`, and `profiles["rs-pod-config"]`; `profiles` is
null in MCO mode. Invalid configuration and failed reads remain explicit.

Observed groups are compared independently with the configured/default sets.
This view reports observed drift; it is not a complete placement assertion. No
observed group is shown as unavailable, rather than as healthy. Use phase `10p`
for complete assertions on the expected placement targets.

New bundles add these machine-readable snapshots:

- `hub/resources/configmap-rs-namespace-config.json`
- `hub/resources/configmap-rs-virt-config.json`
- `hub/resources/configmap-rs-workload-config.json`
- `hub/resources/configmap-rs-pod-config.json`
- `hub/resources/rs-profile-manifestworks.json`

Collection stderr goes to adjacent `.stderr` files. Existing human-readable
captures remain available. Missing snapshots in older bundles are reported;
recollect to obtain the profile diagnostics. Profile analysis is offline and does
not query a cluster.
