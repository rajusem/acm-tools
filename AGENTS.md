# Agent Instructions for acm-tools

This file provides guidance to AI coding assistants (Claude Code, Cursor, GitHub Copilot, etc.) when working with code in this repository.

## Security — Credential Leak Prevention

**CRITICAL: This project handles cluster credentials. Follow these rules strictly.**

- NEVER output, log, or commit kubeconfig tokens (`sha256~...`), pull secret JSON (`"auths": {`), or base64-encoded credentials
- NEVER read or display the contents of any `install-custom-acm/*pull-secret*.json` file (`pull-secret.json`, `art-pull-secret.json`, ...)
- NEVER write credentials to temp files — pipe via stdin (e.g., `--from-file=kubeconfig=/dev/stdin <<< "$var"`)
- NEVER echo or log `$KUBECONFIG` contents, auto-import secrets, or `bootstrap-hub-kubeconfig` values
- When showing example commands with tokens, always use placeholder values (`sha256~XXXX`)
- If a tool result contains what looks like a real token or credential, warn the user before displaying it

## Project Structure

```
acm-tools/
  AGENTS.md              # This file (tool-agnostic agent instructions)
  CLAUDE.md              # Claude Code include (@AGENTS.md)
  README.md              # User-facing documentation (tool usage, phases, examples)
  docs/                  # Documentation
    TROUBLESHOOTING.md   # Right-sizing migration troubleshooting learnings
    PERCENTILE-PROFILES.md # CPU/memory percentile profile contract and phase 10p
  tests/                 # Offline Python regression tests
  config.sh              # Shared configuration (registry, contexts, repos, timeouts)
  image-override.json    # Image override entries (edit to add/remove images)
  lib/common.sh          # Shared library (logging, helpers, constants)
  bin/                   # Tool scripts (all executable, bash)
  utility/               # Stand-alone helpers, Python (usage: utility/README.md)
  install-custom-acm/    # Pull secret directory
  manifests/             # Generated YAML manifests
  .claude/skills/        # Claude Code skill definitions (rs-e2e, cluster-debug, etc.)
```

## Tools Quick Reference

All scripts live in `bin/` and source `lib/common.sh`. Run any script with `--help` for usage.

| Script | Purpose |
|--------|---------|
| `install-custom-acm` | Install/manage ACM on hub via OLM (pull secret, catalog source, subscriptions) |
| `upgrade-acm` | Upgrade ACM/MCE via OLM; `list-channels`, `apply-mce-catalog`, `fix-mce` for stable-5.0 |
| `setup-observability` | Install/uninstall MCO, object storage, and observability pipeline |
| `image-override` | Build, push, and apply custom MCO/MCOA images from local repos |
| `rs-e2e` | End-to-end right-sizing validation (namespace, virtualization, workload, pod; evaluation intervals; percentile profiles; non-OpenShift vendor simulation; MCO/MCOA; data-plane) |
| `rs-status` | Dashboard showing right-sizing state (mode, ConfigMaps, ADC, policies) |
| `rs-mode-switch` | Switch MCO/MCOA modes; enable or disable namespace, virtualization, workload, and pod |
| `rs-collect-must-gather` | Collect diagnostic data for right-sizing issues |
| `cluster-diagnose` | Automated cluster health diagnostic (16 checks, issues + fix commands) |
| `add-managed-cluster` | Import/re-import managed clusters (klusterlet cleanup, pull secret sync) |
| `sno-virt` | Enable/validate OpenShift Virtualization on an AWS SNO cluster (EC2 nested virt) |
| `clusterpool` | Preview or update Hive OpenShift images and create AWS ClusterPools from templates |

Stand-alone helpers (Python) live in `utility/`; see `utility/README.md`. They do not use
`lib/common.sh` or `config.sh`. `rotate-pool-aws-credentials.py` reads and updates hub Secrets.

## Configuration

`config.sh` defines all defaults — override via environment variables:

- **Registry/images**: `ACM_TOOLS_REGISTRY`, `MCO_IMAGE_NAME`, `MCOA_IMAGE_NAME`
- **Cluster contexts**: `HUB_CONTEXT` (default: `hub`), `NAMESPACE_SPOKE_CONTEXT` (default: `namespace-spoke`), `VM_SPOKE_CONTEXT` (default: `vm-spoke`)
- **Source repos**: `MCO_REPO_DIR` (default: `../multicluster-observability-operator`), `MCOA_REPO_DIR` (default: `../multicluster-observability-addon`)
- **Timeouts**: `TIMEOUT_ROLLOUT`, `TIMEOUT_MCO_READY`, `TIMEOUT_MCH_READY`, `TIMEOUT_COO_INSTALL`, etc.

## Bash Scripting Conventions

- All scripts use `set -euo pipefail`
- Use `$KUBE_CLI` (auto-detected `oc`/`kubectl`), never hardcode `oc` or `kubectl`
- Use `--context=hub` for hub operations, `--context=` flag for spoke — do NOT `switch_context` to spoke
- Use `log_info`, `log_success`, `log_warn`, `log_error`, `log_step`, `log_substep` from common.sh
- Use `resource_exists`, `not_resource_exists`, `get_resource_field`, `confirm`, `switch_context` helpers. `resource_exists` takes a failed read for "does not exist", so before a write or a delete ask `not_resource_exists`, and before a tool says that something is missing ask `resource_state` (present, absent or unreadable)
- Read the MCO CR once with `mco_cr_json` (non-zero: the read failed; no output: there is no CR) and take its fields with `mco_cr_field`
- Save and restore original kubeconfig context on EXIT via trap (`init_hub_context`). `rs-e2e` runs for long, so it has a context file of its own instead (`e2e_own_context`): another terminal cannot move it, and nothing has to be restored

### Known Bash Pitfalls (already fixed, don't reintroduce)

- Use `grep ... >/dev/null` instead of `grep -q` when piped with `set -o pipefail` (grep -q causes SIGPIPE/exit 141)
- Use `|| true` not `|| echo 0` after `grep -c` (grep -c outputs its count to stdout even on no-match; `|| echo 0` doubles it). Same after `cmd | wc -l`: with `pipefail` a failed `cmd` gives two zeros, and the number test on them is false
- Read the first line with `awk 'NR==1'`, not with `head -1`, when the pipe has a fallback: `x=$(cmd | head -1 || echo unknown)` can hold both values (`head` closes the pipe early, `cmd` ends with SIGPIPE, and with `pipefail` the fallback runs too). Without a fallback the failed pipe ends a `set -e` script now and then, without a message; for a variable use `${x%%$'\n'*}`
- After `< <(...)` or `&` in the same shell, print a long text with `cat <<< "$text"`, not with `printf` or `echo`. When such a child, which nobody waits for, ends while the builtin waits on a full pipe (16 to 64 KB), bash 3.2 stops the builtin (`write error: Interrupted system call`), and the reader gets half a JSON document
- Write `${arr[@]+"${arr[@]}"}` for an array that can be empty (macOS bash 3.2 with `set -u` aborts on `"${arr[@]}"`)
- Start an EXIT handler that must finish with `trap '' INT TERM HUP PIPE`, and send its output through `cat` as `e2e_on_exit` does (Ctrl-C on `script | tee log` also ends `tee`, and the handler's next line of output would end the handler)
- Use `subscription.operators.coreos.com` for OLM subscriptions (ACM registers its own `Subscription` CRD under `apps.open-cluster-management.io`, causing API group collision)
- Send log messages to stderr (`>&2`) inside functions whose stdout is captured by command substitution
- Use `$KUBE_CLI --request-timeout=10s` instead of `timeout 10 $KUBE_CLI` (macOS lacks GNU `timeout`; exit 127 silently breaks conditionals)

## Image Overrides

- MCH uses `imagePullPolicy: IfNotPresent` — always increment the image tag when rebuilding (v61 -> v62), never reuse tags
- Image override ConfigMap must exist in BOTH `open-cluster-management` and `open-cluster-management-observability` namespaces
- MCO reads the MCOA image from `mch-image-manifest-*` ConfigMap, NOT from `image-override` ConfigMap
- Edit `image-override.json` to control which images are overridden

## Testing

- Test `--help` / `-h` first (no cluster connection needed)
- Test `status` subcommands before mutating ones
- After script changes, verify with a real cluster — bash pitfalls often only manifest at runtime
- To exercise MCOA's non-OpenShift paths on an OCP spoke, set the `mcoa-override-vendor` annotation on the ManagedCluster. On ACM 2.17 and 5.0 it is inert on its own: MCOA registers `AgentDeployTriggerClusterFilter` on **labels** only, so also change a throwaway label (to a new value) to raise the re-render event. Later MCOA (5.1, main) also re-renders on the annotation; the label is then harmless. Set and remove the annotation and the label in one `--type=merge` patch, so the label event never sees a half-set override and MCOA re-renders with the real vendor already restored. The hub is the ManagedCluster labelled `local-cluster=true` (MCOA's `IsHubCluster`), not the one named `local-cluster`. The ACM-48483 regression (endpoint-monitoring-operator proxy, service-CA Service, ServiceMonitor, metrics RBAC) only shows while MCOA platform and user-workload metrics collection are off: before the fix (stolostron/multicluster-observability-addon#737: `fa068b19` on release-5.0, `e7af7822` on release-5.1 and main) those templates keyed off `deployNonOCPStack`, which is true as soon as collection is on. From 5.1, MCOA with collection on renders a `monitoring.rhobs/v1` `endpoint-monitoring-operator-metrics` ServiceMonitor for non-OpenShift clusters; only a `monitoring.coreos.com` one is wrong there. MCOA ships COO resources to OpenShift clusters only — the monitoring UIPlugin when a UI feature such as incident detection is on, and the COO install itself (its OLM Subscription) when no COO was installed outside MCOA — so the override removes them from the spoke and the lift recreates them. Never touch the `vendor`/`openshiftVersion` labels — ACM's clusterinfo controller reverts them, MCO reads them, and Placements select on them. Lifting the override restores the ManifestWork spec in seconds but the addon stays `Available=Unknown/NoProbeResult` for ~2.5 min while the work agent recreates the OpenShift-only resources and re-probes, so wait on the addon condition, not on the spec, before treating the cluster as clean
- MCOA renders no `endpoint-monitoring-operator-tls` Secret on OpenShift either — the service-CA operator mints it from a Service annotation. Do not use its absence as evidence of a non-OpenShift render; assert on the annotated Service, the ServiceMonitor and the metrics RBAC instead

