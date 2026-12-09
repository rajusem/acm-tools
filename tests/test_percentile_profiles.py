"""Offline regression coverage for profile diagnostics and cluster-test control flow."""
import copy
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
DEFAULTS = ["Max OverAll", "P99", "P95"]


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


def fixture_state():
    """Create separate placements for each right-sizing ConfigMap plus an unrelated cluster."""
    cms = {}
    for kind in ("namespace", "virt", "workload", "pod"):
        config = {"recommendationPercentage": 137, "cpuAggregator": DEFAULTS[:], "memoryAggregator": DEFAULTS[:],
                  "namespaceFilterCriteria": {"exclusionCriteria": ["openshift.*"]}, "evaluationInterval": "10m"}
        name = f"rs-{kind}-config"
        placement = {"spec": {"predicates": [{"requiredClusterSelector": {"labelSelector": {"matchLabels": {"target": kind}}}}]}}
        cms[name] = {"kind": "ConfigMap", "metadata": {"name": name, "uid": "uid-" + kind}, "data": {
            "prometheusRuleConfig": json.dumps(config), "placementConfiguration": json.dumps(placement), "unrelated": "preserve me"}}
    return {"cms": cms, "original": copy.deepcopy(cms), "history": [], "mode": "normal"}


def fixture_works(state):
    """Render only the expected rule per spoke; optionally simulate stale rendering."""
    cms = state["original"] if state["mode"] == "stale_after_patch" else state["cms"]
    items = []
    for kind in ("namespace", "virt", "workload", "pod", "unrelated"):
        manifests = [] if kind == "unrelated" else [rule(kind, json.loads(cms[f"rs-{kind}-config"]["data"]["prometheusRuleConfig"]))]
        items.append({"metadata": {"name": "addon-multicluster-observability-addon-deploy-0", "namespace": kind + "-spoke"},
                      "spec": {"workload": {"manifests": manifests}}})
    return {"items": items}


def mock_cli():
    """Handle a synthetic oc invocation; never invoke a real cluster client."""
    path = Path(os.environ["PROFILE_TEST_STATE"])
    state = json.loads(path.read_text())
    args = [a for a in sys.argv[2:] if not a.startswith(("--context=", "--request-timeout="))]
    output = args[args.index("-o") + 1] if "-o" in args else ""

    def emit(value):
        """Write CLI fixture output using the requested serialization."""
        print(value if isinstance(value, str) else json.dumps(value))

    if args[:2] == ["config", "current-context"]:
        emit("original-context")
    elif args[:2] == ["config", "use-context"]:
        state["last_context"] = args[2]
        path.write_text(json.dumps(state))
    elif args[:1] == ["cluster-info"]:
        emit("Kubernetes control plane is running at https://fixture.invalid")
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
        if output == "json":
            emit({"items": [{"metadata": {"name": kind + "-spoke", "labels": {"vendor": "OpenShift", "target": kind}}}
                            for kind in ("namespace", "virt", "workload", "pod", "unrelated")]})
        else:
            emit("namespace-spoke virt-spoke workload-spoke pod-spoke unrelated-spoke")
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
        if state["mode"] == "reject_invalid_patch" and rejected:
            path.write_text(json.dumps(state))
            print("Forbidden: synthetic rejected patch", file=sys.stderr)
            sys.exit(1)
        state["cms"][cm]["data"]["prometheusRuleConfig"] = json.dumps(config) if rejected else blob
        path.write_text(json.dumps(state))
    elif args[:2] == ["get", "addondeploymentconfig"]:
        emit({"spec": {"customizedVariables": []}})
    elif output == "json":
        emit({"items": []})
    else:
        emit("")


class ProfileTests(unittest.TestCase):
    """Exercise parsing, rendering, placement, diagnostic and mutation failure paths."""

    def setUp(self):
        """Prepare independent synthetic state and a mock client for each test."""
        self.temp = tempfile.TemporaryDirectory(prefix="acm-profile-test-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.state_path = self.path / "state.json"
        self.initial = fixture_state()
        self.state_path.write_text(json.dumps(self.initial))
        client = self.path / "oc"
        client.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + " " + shlex.quote(str(Path(__file__).resolve())) + ' --mock "$@"\n')
        client.chmod(0o755)
        self.env = dict(os.environ, PATH=str(self.path) + os.pathsep + os.environ["PATH"],
                        PROFILE_TEST_STATE=str(self.state_path), CONTAINER_ENGINE="true",
                        TIMEOUT_RS_PROFILE_PROPAGATION="1", RS_PROFILE_CPU_TEST='["P90","P95"]',
                        RS_PROFILE_MEMORY_TEST='["Max OverAll","P99"]', HUB_CONTEXT="hub", RS_RELEASE="5.0")

    def bash(self, script, *args):
        """Run real Bash helpers with strict mode and synthetic external inputs."""
        return subprocess.run(["/bin/bash", "-c", 'set -euo pipefail\nsource "$1/lib/common.sh"\nshift\n' + script,
                               "profile-test", str(ROOT), *args], env=self.env, text=True, capture_output=True)

    def functions(self, path, names):
        """Extract selected real function definitions without script entry points."""
        source = (ROOT / path).read_text()
        return "\n".join(re.search(r"^" + name + r"\(\) \{\n.*?^\}", source, re.M | re.S).group() for name in names) + "\n"

    def test_profile_contract(self):
        """Check defaults, canonical aliases and invalid whole-list behavior."""
        cases = [({}, DEFAULTS, True), ({"cpuAggregator": []}, DEFAULTS, True),
                 ({"cpuAggregator": [" p90 ", "P90", "P01"]}, ["P90", "P1"], True)]
        for invalid in ("P0", "P100", "P999", "P99.5", "M80", "max overall", 95, None):
            cases.append(({"cpuAggregator": ["P95", invalid]}, None, False))
        cases.extend([({"cpuAggregator": "P95"}, None, False), ({"cpuAggregator": None}, DEFAULTS, True)])
        for config, expected, valid in cases:
            with self.subTest(config=config):
                result = self.bash('rs_profile_config_summary "$1"', json.dumps(config))
                self.assertEqual(result.returncode, 0, result.stderr)
                summary = json.loads(result.stdout)
                self.assertEqual(summary["cpu"]["effective"], expected)
                self.assertEqual(summary["cpu"]["valid"], valid)

    def test_yaml_and_missing_parser(self):
        """Accept equivalent YAML lists; keep unavailable parsing distinct from defaults."""
        for blob in ("cpuAggregator: ['Max OverAll', P90]\nmemoryAggregator: [P99]",
                     "cpuAggregator:\n  - Max OverAll\n  - P90\nmemoryAggregator:\n  - P99"):
            result = self.bash('rs_profile_config_summary "$1"', blob)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["cpu"]["effective"], ["Max OverAll", "P90"])
        for blob, status in (("cpuAggregator: [P90]", 1), ('{"cpuAggregator":["P90"]}', 0)):
            result = self.bash('yq() { return 127; }; rs_profile_config_summary "$1"', blob)
            self.assertEqual(result.returncode, status, result.stderr)
        for blob in ("[unclosed", "[1,2]", "{}\n{}", "null"):
            self.assertNotEqual(self.bash('rs_profile_config_summary "$1"', blob).returncode, 0)

    def test_rules_require_complete_correct_profiles(self):
        """Reject missing targets/groups/records, duplicates and wrong quantiles/headroom."""
        works = fixture_works(self.initial)
        source = {"items": [works["items"][0]]}
        script = 'rs_profile_rules_match "$1" acm-rs-namespace-prometheus-rules \'["Max OverAll","P99","P95"]\' \'["Max OverAll","P99","P95"]\' 137'
        self.assertEqual(self.bash(script, json.dumps(source)).returncode, 0)
        broken = [({"items": []}, "missing rule")]
        for change in ("missing_group", "missing_record", "duplicate", "quantile", "headroom"):
            candidate = copy.deepcopy(source)
            groups = candidate["items"][0]["spec"]["workload"]["manifests"][0]["spec"]["groups"]
            records = groups[1]["rules"]
            if change == "missing_group":
                groups.pop()
            elif change == "missing_record":
                records.pop()
            elif change == "duplicate":
                records.append(copy.deepcopy(records[0]))
            else:
                for record in records:
                    if change == "quantile" and record["labels"]["profile"] == "P99":
                        record["expr"] = record["expr"].replace("0.99", "0.95")
                    if change == "headroom":
                        record["expr"] = record["expr"].replace("137/100", "110/100")
            broken.append((candidate, change))
        for candidate, label in broken:
            with self.subTest(label=label):
                self.assertNotEqual(self.bash(script, json.dumps(candidate)).returncode, 0)
        works = fixture_works(self.initial)
        for kind in ("workload", "pod"):
            source = {"items": [item for item in works["items"] if item["metadata"]["namespace"] == kind + "-spoke"]}
            script = ('rs_profile_rules_match "$1" acm-rs-' + kind +
                      '-prometheus-rules \'["Max OverAll","P99","P95"]\' \'["Max OverAll","P99","P95"]\' 137')
            result = self.bash(script, json.dumps(source))
            self.assertEqual(result.returncode, 0, result.stderr)
            missing = copy.deepcopy(source)
            missing["items"][0]["spec"]["workload"]["manifests"][0]["spec"]["groups"][1]["rules"].pop()
            self.assertNotEqual(self.bash(script, json.dumps(missing)).returncode, 0)

    def test_placement_labels_claims_and_vendor(self):
        """Use expected placement predicates, including claim filters and vendor overrides."""
        clusters = {"items": [
            {"metadata": {"name": "ns", "labels": {"vendor": "OpenShift", "target": "namespace"}}, "status": {"clusterClaims": [{"name": "region", "value": "west"}]}},
            {"metadata": {"name": "vm", "labels": {"vendor": "OpenShift", "target": "virt"}}},
            {"metadata": {"name": "excluded", "labels": {"vendor": "OpenShift", "target": "namespace"}, "annotations": {"mcoa-override-vendor": "Other"}}}]}
        addons = {"items": [{"metadata": {"name": "multicluster-observability-addon", "namespace": name}} for name in ("ns", "vm", "excluded")]}
        placement = {"spec": {"predicates": [{"requiredClusterSelector": {
            "labelSelector": {"matchExpressions": [{"key": "target", "operator": "In", "values": ["namespace"]}]},
            "claimSelector": {"matchExpressions": [{"key": "region", "operator": "In", "values": ["west"]}]}}}]}}
        script = self.functions("bin/rs-e2e", ["e2e_profile_targets"]) + 'e2e_profile_targets "$1" "$2" "$3"'
        result = self.bash(script, json.dumps(placement), json.dumps(clusters), json.dumps(addons))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ns")

    def test_full_profile_phase_and_restoration(self):
        """Run the real CLI on split placements and verify exact original blobs afterward."""
        result = subprocess.run([str(ROOT / "bin/rs-e2e"), "--percentile-profiles"], env=self.env, text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Phase 10p: PASS", result.stdout)
        state = json.loads(self.state_path.read_text())
        self.assertEqual(state["cms"], self.initial["cms"])
        self.assertEqual(len(state["history"]), 7 * len(self.initial["cms"]))
        self.assertEqual(state["last_context"], "original-context")

    def test_failed_invalid_patch_is_failure(self):
        """A rejected API request cannot be mistaken for successful operator validation."""
        state = fixture_state()
        state["mode"] = "reject_invalid_patch"
        self.state_path.write_text(json.dumps(state))
        result = subprocess.run([str(ROOT / "bin/rs-e2e"), "--phases", "10p"], env=self.env, text=True, capture_output=True, timeout=60)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Could not submit profile case", result.stdout + result.stderr)
        self.assertEqual(json.loads(self.state_path.read_text())["cms"], self.initial["cms"])

    def test_sigterm_restores_pending_configuration(self):
        """Terminate during propagation and verify that signal-to-EXIT cleanup restores it."""
        state = fixture_state()
        state["mode"] = "stale_after_patch"
        self.state_path.write_text(json.dumps(state))
        process = subprocess.Popen([str(ROOT / "bin/rs-e2e"), "--percentile-profiles"], env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                try:
                    changed = bool(json.loads(self.state_path.read_text())["history"])
                except json.JSONDecodeError:
                    changed = False
                if changed or process.poll() is not None:
                    break
                time.sleep(0.05)
            self.assertTrue(changed, "phase did not reach its first mutation")
            process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=20)
            self.assertEqual(process.returncode, 143, stdout + stderr)
            self.assertEqual(json.loads(self.state_path.read_text())["cms"], self.initial["cms"])
        finally:
            if process.poll() is None:
                process.terminate()
                process.communicate(timeout=20)

    def test_parent_phase_does_not_opt_in(self):
        """Existing --phases 10 does not implicitly run the new mutation cases."""
        script = self.functions("bin/rs-e2e", ["phase_10p"])
        script += 'PERCENTILE_PROFILES=false; SELECTED_PHASES=10; DATA_PLANE=false\nif phase_10p; then exit 1; else [[ $? == 2 ]]; fi'
        self.assertEqual(self.bash(script).returncode, 0)

    def test_status_json_reports_both_resources(self):
        """The real JSON command exposes configured and per-cluster observed profiles."""
        result = subprocess.run([str(ROOT / "bin/rs-status"), "--json"], env=self.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        expected_groups = {"rs-namespace-config": 2, "rs-virt-config": 2, "rs-workload-config": 1, "rs-pod-config": 1}
        for cm in self.initial["cms"]:
            report = data["profiles"][cm]
            self.assertEqual(report["cpu"]["effective"], DEFAULTS)
            self.assertEqual(len(report["rendered"]), expected_groups[cm])
            self.assertTrue(all(group["matches_config"] for group in report["rendered"]))

    def test_status_auto_detection_keeps_json_clean(self):
        """Release-detection messages must not corrupt the JSON profile report."""
        env = dict(self.env, RS_RELEASE="")
        result = subprocess.run([str(ROOT / "bin/rs-status"), "--json"], env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("profiles", json.loads(result.stdout))

    def test_profile_collector_separates_stderr_and_failure_status(self):
        """Machine-readable snapshots remain valid when a command emits warnings."""
        source = (ROOT / "bin/rs-collect-must-gather").read_text()
        helper = re.search(r"^    collect_json\(\) \{\n.*?^    \}", source, re.M | re.S).group()
        script = helper + '\noutput_dir="$1"\n'
        script += '''
        fixture() { printf '{"items":[]}\\n'; printf 'fixture warning\\n' >&2; }
        collect_json result.json fixture
        jq -e '.items == []' "$output_dir/result.json" >/dev/null
        [[ "$(cat "$output_dir/result.json.stderr")" == 'fixture warning' ]]
        fixture() { return 17; }
        if collect_json failed.json fixture; then exit 1; else [[ $? == 17 ]]; fi
        '''
        result = self.bash(script, str(self.path))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cleanup_keeps_failed_restores_pending(self):
        """One failed restoration must not prevent the other ConfigMap cleanup."""
        script = self.functions("bin/rs-e2e", ["e2e_profile_restore"])
        script += '''
        E2E_PROFILE_NS_PENDING=true; E2E_PROFILE_VIRT_PENDING=true
        E2E_PROFILE_NS_SNAPSHOT='{"data":{"prometheusRuleConfig":"namespace"}}'
        E2E_PROFILE_VIRT_SNAPSHOT='{"data":{"prometheusRuleConfig":"virtualization"}}'
        e2e_profile_patch() { [[ "$2" != namespace ]]; }
        if e2e_profile_restore; then exit 1; fi
        [[ "$E2E_PROFILE_NS_PENDING" == true && "$E2E_PROFILE_VIRT_PENDING" == false ]]
        e2e_profile_patch() { return 0; }
        e2e_profile_restore
        [[ "$E2E_PROFILE_NS_PENDING" == false ]]
        '''
        result = self.bash(script)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_replacement_configmap_is_not_overwritten(self):
        """A changed UID prevents writing the captured configuration to a replacement."""
        state = fixture_state()
        state["cms"]["rs-namespace-config"]["metadata"]["uid"] = "replacement-uid"
        self.state_path.write_text(json.dumps(state))
        script = self.functions("bin/rs-e2e", ["e2e_profile_patch"])
        script += 'KUBE_CLI=oc\ne2e_profile_patch "$1" "$2"'
        original = self.initial["cms"]["rs-namespace-config"]
        result = self.bash(script, json.dumps(original), original["data"]["prometheusRuleConfig"])
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(self.state_path.read_text())["cms"], state["cms"])

    def test_rendered_snapshots_contain_only_rs_rules(self):
        """Profile collection excludes unrelated manifests and unnecessary work fields."""
        works = fixture_works(self.initial)
        works["items"][0]["spec"]["workload"]["manifests"].append({"kind": "ConfigMap", "metadata": {"name": "unrelated"}})
        path = self.path / "works.json"
        path.write_text(json.dumps(works))
        self.env["PROFILE_TEST_WORKS"] = str(path)
        result = self.bash('fixture() { cat "$PROFILE_TEST_WORKS"; }; KUBE_CLI=fixture; rs_profile_manifestworks_json')
        self.assertEqual(result.returncode, 0, result.stderr)
        manifests = [m for w in json.loads(result.stdout)["items"] for m in w["spec"]["workload"]["manifests"]]
        self.assertEqual(len(manifests), 4)
        self.assertTrue(all(m["kind"] == "PrometheusRule" for m in manifests))

    def test_offline_analysis_reaches_profile_findings_and_summary(self):
        """Missing unrelated resources cannot abort before profile drift is reported."""
        resources = self.path / "bundle/hub/resources"
        resources.mkdir(parents=True)
        (resources / "mco-cr.yaml").write_text("kind: MultiClusterObservability\nspec: {}\n")
        cms = copy.deepcopy(self.initial["cms"])
        config = json.loads(cms["rs-namespace-config"]["data"]["prometheusRuleConfig"])
        config["cpuAggregator"] = ["P90"]
        cms["rs-namespace-config"]["data"]["prometheusRuleConfig"] = json.dumps(config)
        for cm, obj in cms.items():
            (resources / f"configmap-{cm}.json").write_text(json.dumps(obj))
        (resources / "rs-profile-manifestworks.json").write_text(json.dumps(fixture_works(self.initial)))
        result = subprocess.run([str(ROOT / "bin/rs-collect-must-gather"), "analyze", "--release", "5.0", str(self.path / "bundle")],
                                env=self.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("rendered profiles differ", result.stdout)
        self.assertIn("Analysis complete", result.stdout + result.stderr)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--mock":
        mock_cli()
    else:
        unittest.main()
