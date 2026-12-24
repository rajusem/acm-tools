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
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))
from percentile_profiles_oc import DEFAULTS, MEMORY, fixture_state, fixture_works  # noqa: E402

USER_CONFIG = {"current-context": "original-context", "contexts": ["original-context", "hub", "my hub", "spoke"]}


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
        fixture = ROOT / "tests" / "fixtures" / "percentile_profiles_oc.py"
        client.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + " " + shlex.quote(str(fixture)) + ' "$@"\n')
        client.chmod(0o755)
        self.kubeconfig = self.path / ".kube/config"
        self.kubeconfig.parent.mkdir()
        self.kubeconfig.write_text(json.dumps(USER_CONFIG))
        (self.path / "tmp").mkdir()
        self.env = dict(os.environ, PATH=str(self.path) + os.pathsep + os.environ["PATH"],
                        PROFILE_TEST_STATE=str(self.state_path), CONTAINER_ENGINE="true",
                        KUBECONFIG=str(self.kubeconfig), TMPDIR=str(self.path / "tmp"), TIMEOUT_RS_PROFILE_PROPAGATION="1",
                        RS_PROFILE_CPU_TEST='["P90","P95"]', RS_PROFILE_MEMORY_TEST='["Max OverAll","P99"]',
                        HUB_CONTEXT="hub", RS_RELEASE="5.0")

    def bash(self, script, *args):
        """Run real Bash helpers with strict mode and synthetic external inputs."""
        return subprocess.run(["/bin/bash", "-c", 'set -euo pipefail\nsource "$1/lib/common.sh"\nshift\n' + script,
                               "profile-test", str(ROOT), *args], env=self.env, text=True, capture_output=True)

    def assert_own_context(self, users="original-context"):
        """The run left the user's kubeconfig alone, and removed its own."""
        self.assertEqual(json.loads(self.kubeconfig.read_text()), dict(USER_CONFIG, **{"current-context": users}))
        self.assertEqual(list((self.path / "tmp").glob("rs-e2e-context.*")), [])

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
        blank = self.bash('rs_profile_config_summary "$1"', "# defaults\n")
        self.assertEqual(blank.returncode, 0, blank.stderr)
        self.assertEqual(json.loads(blank.stdout)["cpu"]["source"], "default")

    def test_rules_require_complete_correct_profiles(self):
        """Reject missing targets/groups/records, duplicates and wrong quantiles/headroom."""
        works = fixture_works(self.initial)
        source = {"items": [works["items"][0]]}
        script = ('rs_profile_rules_match "$1" acm-rs-namespace-prometheus-rules '
                  '\'["Max OverAll","P99","P95"]\' \'["Max OverAll","P99"]\' 137')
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
                      '-prometheus-rules \'["Max OverAll","P99","P95"]\' \'["Max OverAll","P99"]\' 137')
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
            {"metadata": {"name": "excluded", "labels": {"vendor": "OpenShift", "target": "namespace"}, "annotations": {"mcoa-override-vendor": "Other"}},
             "status": {"clusterClaims": [{"name": "region", "value": "west"}]}},
            {"metadata": {"name": "east", "labels": {"vendor": "OpenShift", "target": "namespace"}}, "status": {"clusterClaims": [{"name": "region", "value": "east"}]}},
            {"metadata": {"name": "noaddon", "labels": {"vendor": "OpenShift", "target": "namespace"}}, "status": {"clusterClaims": [{"name": "region", "value": "west"}]}}]}
        addons = {"items": [{"metadata": {"name": "multicluster-observability-addon", "namespace": name}} for name in ("ns", "vm", "excluded", "east")]}
        placement = {"spec": {"predicates": [{"requiredClusterSelector": {
            "labelSelector": {"matchExpressions": [{"key": "target", "operator": "In", "values": ["namespace"]}]},
            "claimSelector": {"matchExpressions": [{"key": "region", "operator": "In", "values": ["west"]}]}}}]}}
        source = (ROOT / "bin/rs-e2e").read_text()
        # The assignment may start with a double-quoted variable reference
        # ("$MCOA_VENDOR_JQ") before the single-quoted body, or with the body
        # alone; the regex accepts both. MCOA_VENDOR_JQ itself comes from
        # lib/common.sh, which self.bash sources first.
        assignment = re.search(r'^MCOA_RS_TARGETS_JQ=(?:"\$\w+")?\'.*?^\'\n', source, re.M | re.S).group()
        script = (assignment + self.functions("bin/rs-e2e", ["e2e_profile_targets"]) +
                  'e2e_profile_targets "$1" "$2" "$3"')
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
        self.assert_own_context()

    def test_a_moved_context_does_not_move_the_run(self):
        """Another terminal switches the current context to a spoke. The rest of the run and its restore stay
        on the hub, and the other terminal stays on the spoke."""
        state = fixture_state()
        state["mode"] = "context_moves"
        self.state_path.write_text(json.dumps(state))
        result = subprocess.run([str(ROOT / "bin/rs-e2e"), "--percentile-profiles"], env=self.env, text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Phase 10p: PASS", result.stdout)
        self.assertEqual(json.loads(self.state_path.read_text())["cms"], self.initial["cms"])
        self.assert_own_context(users="spoke")

    def test_the_context_of_a_run(self):
        """Any name works, also with the default kubeconfig, and while the user's own context is a cluster that
        does not answer. A context that does not exist stops the run."""
        default = {key: value for key, value in dict(self.env, HOME=str(self.path)).items() if key != "KUBECONFIG"}
        for env, users, status, text in (
                (dict(self.env, HUB_CONTEXT="my hub"), "original-context", 0, "Phase 10p: PASS"),
                (default, "dead-spoke", 0, "Phase 10p: PASS"),
                (dict(self.env, HUB_CONTEXT="gone"), "original-context", 1, "Failed to switch to context: gone")):
            with self.subTest(hub=env["HUB_CONTEXT"], users=users):
                self.kubeconfig.write_text(json.dumps(dict(USER_CONFIG, **{"current-context": users})))
                result = subprocess.run([str(ROOT / "bin/rs-e2e"), "--percentile-profiles"], env=env,
                                        text=True, capture_output=True, timeout=90)
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertIn(text, result.stdout + result.stderr)
                self.assertEqual(json.loads(self.state_path.read_text())["cms"], self.initial["cms"])
                self.assert_own_context(users)

    def test_no_run_without_a_release(self):
        """The phases and what they expect depend on it, so a hub that does not say it is left alone."""
        state = fixture_state()
        state["mode"] = "mch_fails"
        self.state_path.write_text(json.dumps(state))
        result = subprocess.run([str(ROOT / "bin/rs-e2e"), "--percentile-profiles"], env=dict(self.env, RS_RELEASE=""),
                                text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Could not read the MultiClusterHub, so the ACM release is not known", result.stderr)
        self.assertNotIn("Phase 10p", result.stdout)
        self.assertEqual(json.loads(self.state_path.read_text())["history"], [])
        self.assert_own_context()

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
            process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=20)
            self.assertTrue(changed, "phase did not reach its first mutation\n" + stdout + stderr)
            self.assertEqual(process.returncode, 143, stdout + stderr)
            self.assertEqual(json.loads(self.state_path.read_text())["cms"], self.initial["cms"])
            self.assert_own_context()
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
            self.assertEqual(report["memory"]["effective"], MEMORY)
            self.assertNotEqual(report["cpu"]["effective"], report["memory"]["effective"])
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

    def test_older_release_does_not_call_fixed_profiles_drift(self):
        """ACM 2.17 renders only Max OverAll, so a 5.x default list is not drift."""
        cm = copy.deepcopy(self.initial["cms"]["rs-namespace-config"])
        works = fixture_works(self.initial)
        result = self.bash('RS_RELEASE=2.17; rs_profile_report "$1" "$2"', json.dumps(cm), json.dumps(works))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["cpu"]["effective"], ["Max OverAll"])
        self.assertTrue(all(group["matches_config"] is None for group in report["rendered"]))

    def test_profile_phase_rejects_side_effects(self):
        """Rolling, unrelated data and filter changes fail the phase with a reason."""
        expectations = {
            "mutate_rolling": "rolling groups changed",
            "drop_data_key": "unrelated ConfigMap data differs",
            "change_filter": "non-aggregator configuration differs",
        }
        for mode, reason in expectations.items():
            with self.subTest(mode=mode):
                state = fixture_state()
                state["mode"] = mode
                self.state_path.write_text(json.dumps(state))
                result = subprocess.run([str(ROOT / "bin/rs-e2e"), "--percentile-profiles"],
                                        env=self.env, text=True, capture_output=True, timeout=60)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(reason, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
