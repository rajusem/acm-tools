"""Offline coverage for the ACM 5.x gate and vendor awareness of the RS status tools.

The lib/common.sh vendor helpers run as real Bash. rs-status, rs-mode-switch
and rs-collect-must-gather run as real commands against a synthetic oc
(tests/fixtures/rs_tools_vendor_oc.py); cluster-diagnose's RS check runs as
its real function. MCOA renders right-sizing PrometheusRules for OpenShift
clusters only, so 0 rules on a non-OpenShift cluster must not be reported as a
problem, and a vendor override must be visible.
"""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))
from rs_tools_vendor_oc import MW_NAME, RS_RULES, cluster, manifestwork, mco  # noqa: E402

RED = "\x1b[0;31m"
GREEN = "\x1b[0;32m"
YELLOW = "\x1b[1;33m"
ANSI = re.compile(r"\x1b\[[0-9;]*m")
OVERRIDE = "mcoa-override-vendor"
TRIGGER = "rs-e2e-vendor-trigger"
# The dashboards of namespace, virtualization (3), workload (2) and pod (2) right-sizing.
DASHBOARDS = ["acm-rs-namespace-overview", "acm-rightsizing-openshift-virtualization", "acm-rightsizing-vm-overestimation",
              "acm-rightsizing-vm-underestimation", "acm-rs-workload-overview", "acm-rs-workload-detail",
              "acm-rs-pod-overview", "acm-rs-pod-detail"]
NOTE = f"The {TRIGGER} label comes from rs-e2e phase 9f"
# Seen on a real hub: a few reads in a hundred stall like this, and the next one works.
TIMEOUT = {"error": "net/http: request canceled (Client.Timeout or context cancellation while reading body)"}
DEADLINE = {"error": "Unable to connect to the server: context deadline exceeded"}   # oc's other text for it
REFUSED = {"error": "The connection to the server hub:6443 was refused - did you specify the right host or port?"}
FAILURE = {"error": "Error from server: synthetic failure"}
NO_TYPE = {"error": "error: the server doesn't have a resource type \"fixture\""}
COO = "cluster-observability-operator.v1.2.3   Cluster Observability Operator   1.2.3   Succeeded"
COO_NAMESPACES = ("openshift-cluster-observability-operator", "openshift-operators")
GLOBAL_SET = "open-cluster-management-global-set"   # where MCO puts the Policies without a namespaceBinding


def fleet():
    """An OpenShift spoke with rules, an AKS spoke and an OpenShift spoke under a
    leftover rs-e2e override; MCOA renders no rules for the last two."""
    return [
        cluster("ocp-spoke", {"vendor": "OpenShift", "openshiftVersion": "4.20.0"}),
        cluster("aks-spoke", {"vendor": "AKS"}),
        cluster("overridden", {"vendor": "OpenShift", TRIGGER: "1766400000"}, {OVERRIDE: "AKS"}),
    ]


def state(mcs=None, mws=None, release="5.1.0", annotation="", fail=(), raw=None, enabled=True):
    mcs = fleet() if mcs is None else mcs
    if mws is None:
        mws = {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])],
               "aks-spoke": [manifestwork("aks-spoke", [])],
               "overridden": [manifestwork("overridden", [])]}
    return {"mch_version": release, "mco": mco(annotation, enabled), "mcs": mcs, "mws": mws, "fail": list(fail),
            "raw": raw or {}}


def bound(data, **bindings):
    """The state with a namespaceBinding for a feature (virtualization="my-ns"): MCO puts its Policy there."""
    for feature, namespace in bindings.items():
        data["mco"]["spec"]["capabilities"]["platform"]["analytics"][f"{feature}RightSizingRecommendation"]["namespaceBinding"] = namespace
    return data


def line(text, needle):
    """The output line that contains needle (raw, colors kept)."""
    for row in text.splitlines():
        if needle in ANSI.sub("", row):
            return row
    raise AssertionError(f"no line with {needle!r} in:\n{ANSI.sub('', text)}")


class Base(unittest.TestCase):
    """A fake oc on PATH and the state file it reads."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="acm-rs-tools-test-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.state_path = self.path / "state.json"
        client = self.path / "oc"
        fixture = ROOT / "tests" / "fixtures" / "rs_tools_vendor_oc.py"
        client.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + " " + shlex.quote(str(fixture)) + ' "$@"\n')
        client.chmod(0o755)
        (self.path / "sleep").symlink_to("/usr/bin/true")   # no waiting between retries
        # Knobs exported in the developer's shell must not change the results.
        env = {k: v for k, v in os.environ.items() if not k.startswith(("RS_", "TIMEOUT_"))}
        env.update(PATH=str(self.path) + os.pathsep + os.environ["PATH"], RS_TOOLS_TEST_STATE=str(self.state_path),
                   KUBECONFIG=os.devnull, HUB_CONTEXT="hub", CONTAINER_ENGINE="true")
        self.env = env
        self.write(state())

    def write(self, data):
        self.state_path.write_text(json.dumps(data))

    def run_tool(self, *args, **env):
        return subprocess.run([str(ROOT / args[0]), *args[1:]], env=dict(self.env, **env),
                              text=True, capture_output=True, timeout=120)

    def bash(self, script, *args, **env):
        """Run a script after lib/common.sh, under the repo's strict mode, with KUBE_CLI=oc."""
        return subprocess.run(
            ["/bin/bash", "-c", 'set -euo pipefail\nsource "$1/lib/common.sh"\nshift\nKUBE_CLI=oc\n' + script,
             "rs-tools-test", str(ROOT), *args],
            env=self.env, text=True, capture_output=True, timeout=60)

    def out(self, script, *args):
        result = self.bash(script, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout


class LibTests(Base):
    """The shared vendor helpers in lib/common.sh."""

    def test_every_expected_dashboard_must_be_there(self):
        """What rs-status and rs-mode-switch ask. A leftover dashboard does not stand in for a missing one."""
        for answer, present in (("\n".join(DASHBOARDS[:4]), "yes"), ("\n".join(DASHBOARDS[1:5]), "no"),
                                ({"error": "Error from server: synthetic failure"}, "no")):
            with self.subTest(answer=answer):
                self.write(state(raw={"get persesdashboard -n observability-analytics": answer}))
                self.assertEqual(self.out("rs_expected_dashboards_present true true false false && echo yes || echo no\n"), present + "\n")

    def test_the_cluster_url_is_one_line(self):
        """The real oc writes more after the URL, and fails when the reader has gone."""
        slow = 'slow() { echo "running at https://hub.invalid:6443"; /bin/sleep 0.3; echo more; }\n'
        self.assertEqual(self.out(slow + "KUBE_CLI=slow; cluster_api_url; KUBE_CLI=false; cluster_api_url\n"),
                         "https://hub.invalid:6443\nunknown\n")

    def test_vendor_json_follows_mcoa(self):
        """The override decides when set; otherwise labels and the claim do."""
        mcs = fleet() + [
            cluster("by-claim", {}, {}, [{"name": "id.openshift.io", "value": "x"}]),
            cluster("by-version-label", {"openshiftVersion": "4.20.0"}),
            cluster("forced-ocp", {"vendor": "AKS"}, {OVERRIDE: "OpenShift"}),
            cluster("empty-override", {"vendor": "OpenShift"}, {OVERRIDE: ""}),
        ]
        self.write(state(mcs=mcs))
        rows = {r["name"]: r for r in json.loads(self.out("mc_vendor_json"))}
        self.assertEqual({n: r["openshift"] for n, r in rows.items()}, {
            "ocp-spoke": True, "aks-spoke": False, "overridden": False, "by-claim": True,
            "by-version-label": True, "forced-ocp": True, "empty-override": True})
        self.assertEqual(rows["overridden"]["override"], "AKS")
        self.assertEqual(rows["overridden"]["trigger"], "1766400000")
        self.assertIsNone(rows["ocp-spoke"]["override"])
        self.assertIsNone(rows["ocp-spoke"]["trigger"])
        self.assertIsNone(rows["empty-override"]["override"])   # MCOA ignores an empty one

    def test_clusters_being_deleted_are_named_and_left_out(self):
        self.write(state(mcs=fleet()[:1] + [cluster(name, deleting=True) for name in ("going", "gone-soon")]))
        self.assertEqual(self.out("""v=$(mc_vendor_json)
            mc_deleting_names "$v"; mc_not_deleting "$v" | jq -r '.[].name'
            mc_deleting_names ""; mc_not_deleting ""; mc_deleting_names "[]"
            """), "going, gone-soon\nocp-spoke\n\n")

    def test_vendor_json_read_failure_is_not_an_empty_fleet(self):
        self.write(state(fail=["mc_json"]))
        result = self.bash("mc_vendor_json")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")

    def test_vendor_of(self):
        script = '''
        v=$(mc_vendor_json)
        echo "$(mc_vendor_of "$v" ocp-spoke) $(mc_vendor_of "$v" aks-spoke) $(mc_vendor_of "$v" missing) $(mc_vendor_of "" ocp-spoke)"
        '''
        self.assertEqual(self.out(script).split(), ["openshift", "non-openshift", "unknown", "unknown"])

    def test_vendor_helpers_read_the_hub(self):
        """rs-status moves the current context to a spoke, so the helpers name the hub."""
        self.out("oc config use-context ocp-spoke; mc_vendor_json; mcoa_rs_rule_names ocp-spoke")
        calls = json.loads(self.state_path.read_text())["calls"][1:]
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertTrue(call.startswith("--context=hub get "), call)

    def test_kube_retry_prints_the_last_try_only(self):
        """A failed list read has already printed an empty list; two answers are not one JSON document."""
        for bad, calls, code, items in ((1, 2, 0, 3), (9, 4, 1, 0)):
            with self.subTest(bad_tries=bad):
                self.write(state(raw={"get managedcluster -o json": [TIMEOUT] * bad}))
                result = self.bash("kube_retry oc get managedcluster -o json")   # a plain command under set -e
                self.assertEqual(result.returncode, code)
                self.assertEqual(len(json.loads(result.stdout)["items"]), items)
                self.assertEqual(len(json.loads(self.state_path.read_text())["calls"]), calls)
                self.assertEqual("Client.Timeout" in result.stderr, code == 1)
        good = self.bash('noisy() { echo good; echo "connection refused" >&2; }; kube_retry noisy')
        self.assertEqual((good.stdout, good.stderr), ("good\n", "connection refused\n"))   # not tried again

    def test_kube_retry_gives_every_try_the_same_stdin(self):
        """The first try uses it up, and a second one without it would apply nothing."""
        script = """flaky() { cat; [[ ! -e "$1" ]] || return 0; touch "$1"; echo "connection refused" >&2; return 1; }
            printf 'a: 1\\nb: 2\\n' | kube_retry flaky "$1" apply -f -
            """
        self.assertEqual(self.out(script, str(self.path / "tried")), "a: 1\nb: 2\n")

    def test_a_long_manifestwork_list_is_not_cut(self):
        """bash 3.2 stops a printf that waits on a full pipe when a child nobody waits for ends."""
        rule = {"kind": "PrometheusRule", "metadata": {"name": "acm-rs-namespace-prometheus-rules"}, "spec": "x" * 300_000}
        self.write(state(raw={"get manifestwork -A": json.dumps({"items": [
            {"metadata": {"name": "addon-multicluster-observability-addon-deploy-0"}, "spec": {"workload": {"manifests": [rule]}}}]})}))
        # The pipe is full long before the reader starts, and a child ends every 0.1 s until then.
        out = self.out("""writer() { local i; for i in 1 2 3 4 5 6 7 8 9; do /bin/sleep 0.$i & done; rs_profile_manifestworks_json; }
            writer | { /bin/sleep 1; cat; }
            """)
        self.assertEqual(json.loads(out)["items"][0]["spec"]["workload"]["manifests"], [rule])

    def test_resource_state_has_an_answer_for_a_failed_read(self):
        for answer, state_of, absent in (("policy/one", "present", 1), ("", "absent", 0), (NO_TYPE, "absent", 0),
                                         ([TIMEOUT, "policy/one"], "present", 1), (FAILURE, "unreadable", 1)):
            with self.subTest(answer=answer):
                self.write(state(raw={"get policy one -n here": answer}))
                self.assertEqual(self.out("resource_state policy one here"), state_of + "\n")
                self.write(state(raw={"get policy one -n here": answer}))
                self.assertEqual(self.bash("not_resource_exists policy one here").returncode, absent)

    def test_one_read_answers_every_question_about_the_mco_cr(self):
        """Not there (also without its CRD) and not readable are two answers. A flag that is off is not one that is unset."""
        data = state(release="2.17.0", annotation="true")
        analytics = data["mco"]["spec"]["capabilities"]["platform"]["analytics"]
        analytics["virtualizationRightSizingRecommendation"] = {"enabled": False, "namespaceBinding": "my-ns"}
        self.write(data)
        path = ".spec.capabilities.platform.analytics.virtualizationRightSizingRecommendation"
        self.assertEqual(self.out(f"""RS_RELEASE=2.17
            cr=$(mco_cr_json)
            mco_rs_flags "$cr"; get_current_mode "$cr"
            mco_cr_field "$cr" {path}.enabled; mco_cr_field "$cr" {path}.namespaceBinding; mco_cr_field "$cr" {path}.other
            """), "true|false|unset|unset\nmcoa\nfalse\nmy-ns\n")
        self.assertEqual(len(json.loads(self.state_path.read_text())["calls"]), 1)
        for missing in ({"mco": None}, {"raw": {"get mco observability": NO_TYPE}}):
            self.write({**state(), **missing})
            self.assertEqual(self.out("""RS_RELEASE=2.17
                cr=$(mco_cr_json)
                echo "[$cr]"; mco_rs_flags "$cr"; get_current_mode "$cr"; mco_cr_field "$cr" .metadata.name
                """), "[]\nunset|unset|unset|unset\nmco\n")
        self.write(state(raw={"get mco observability": FAILURE}))
        result = self.bash("mco_cr_json")
        self.assertEqual((result.returncode, result.stdout), (1, ""))

    def test_coo_is_found_in_either_namespace(self):
        """Not found (1, also without OLM on the cluster) and not known because a namespace could not be read (2)."""
        first, second = (f"get csv -n {ns}" for ns in COO_NAMESPACES)
        others = "observability-operator.v1.0.0   Observability Operator   1.0.0   Succeeded\nmy-" + COO
        found = (0, "cluster-observability-operator.v1.2.3 Succeeded\n")
        for raw, expected in (({first: f"{others}\n{COO}"}, found), ({second: f"{others}\n{COO}"}, found),
                              ({first: FAILURE, second: COO}, found), ({first: [TIMEOUT, COO]}, found),
                              ({}, (1, "")), ({first: others, second: others}, (1, "")), ({"get csv": NO_TYPE}, (1, "")),
                              ({first: FAILURE}, (2, "")), ({second: FAILURE}, (2, "")), ({"get csv": [TIMEOUT] * 9}, (2, ""))):
            with self.subTest(raw=raw):
                self.write(state(raw=raw))
                result = self.bash("coo_csv")
                self.assertEqual((result.returncode, result.stdout), expected)
                self.write(state(raw=raw))
                self.assertEqual(self.bash("check_coo_installed").returncode, expected[0])

    def test_the_release_of_a_hub_that_does_not_answer_is_not_guessed(self):
        """By the rules of 2.17 an ACM 5.x hub looks like one in MCO mode. No MultiClusterHub is an answer, but one
        that is not in the default namespace is still there. The scripts that a tool starts get the release, too."""
        for answer, expected in (("5.0.2", "0 [5.0] [5.0.2]"), ("2.16.4", "0 [2.16] [2.16.4]"), ("5.0.2\n2.17.1", "0 [5.0] [5.0.2]"),
                                 ([TIMEOUT], "0 [5.0] [5.1.0]"), ("", "0 [2.17] []"), (NO_TYPE, "0 [2.17] []"), (FAILURE, "1 [] []")):
            with self.subTest(answer=answer):
                self.write(state(raw={"get mch -A": answer, "get mch multiclusterhub": ""}))
                result = self.bash("""rc=0; detect_release || rc=$?
                    /bin/bash -c 'echo "$0 [$RS_RELEASE] [$RS_MCH_VERSION]"' $rc""")
                self.assertEqual(result.stdout.splitlines()[-1], expected, result.stderr)
                self.assertEqual("Could not read the MultiClusterHub" in result.stderr, answer is FAILURE, result.stderr)
                self.assertEqual("MCH version '<not found>' not recognized — defaulting to 2.17" in result.stdout,
                                 answer in ("", NO_TYPE), result.stdout)

    def test_the_tools_stop_without_a_release(self):
        """They report nothing by the rules of a guessed release, and they change nothing."""
        for args in (("bin/rs-status",), ("bin/rs-status", "--json"), ("bin/rs-mode-switch", "status"),
                     ("bin/rs-mode-switch", "disable"), ("bin/cluster-diagnose",), ("bin/setup-observability", "status")):
            with self.subTest(args=args):
                self.write(state(raw={"get mch": FAILURE}))
                result = self.run_tool(*args)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Could not read the MultiClusterHub, so the ACM release is not known", result.stderr)
                self.assertNotIn("Release: ", result.stdout + result.stderr)
                calls = json.loads(self.state_path.read_text())["calls"]
                self.assertEqual([c for c in calls if not re.match(r"(--\S+ )*(get (mch|crd)|config|cluster-info)\b", c)], [])

    def test_the_namespace_of_the_multiclusterhub(self):
        for answer, expected in (("ocm", "ocm"), ([TIMEOUT, "ocm"], "ocm"), ("ocm\nother", "ocm"),
                                 ("", "open-cluster-management"), (FAILURE, "open-cluster-management")):
            with self.subTest(answer=answer):
                self.write(state(raw={"get mch -A": answer}))
                result = self.bash('detect_acm_namespace; echo "$ACM_NAMESPACE"')
                self.assertEqual((result.returncode, result.stdout), (0, expected + "\n"), result.stderr)
                self.assertEqual("Multiple MCH CRs found (2); using the one in the namespace ocm\n" in result.stderr,
                                 answer == "ocm\nother", result.stderr)

    def test_the_perses_pod_is_found_in_either_namespace(self):
        """Its operator is another pod. Not found is not the same as not known, because a namespace could not be read."""
        first, second = (f"get pods -n {ns}" for ns in COO_NAMESPACES)
        pod, operator = "perses-0   1/1   Running   0   1d", "perses-operator-0   1/1   Running   0   1d"
        found = (0, pod + "\n")
        for raw, expected in (({first: f"{operator}\n{pod}"}, found), ({second: f"{operator}\n{pod}"}, found),
                              ({first: FAILURE, second: pod}, found), ({first: [TIMEOUT, pod]}, found),
                              ({}, (0, "")), ({first: operator, second: operator}, (0, "")),
                              ({first: FAILURE}, (1, "")), ({first: operator, second: FAILURE}, (1, ""))):
            with self.subTest(raw=raw):
                self.write(state(raw=raw))
                result = self.bash("perses_pod")
                self.assertEqual((result.returncode, result.stdout), expected)

    def test_the_namespace_of_the_policies(self):
        """The namespaceBinding of the feature, else the global set; also without an MCO CR."""
        self.write(bound(state(), virtualization="my-ns"))
        self.assertEqual(self.out("""cr=$(mco_cr_json)
            for cm in rs-namespace-config rs-virt-config; do rs_policy_namespace "$cr" $cm; rs_policy_namespace "" $cm; done
            """), f"{GLOBAL_SET}\n{GLOBAL_SET}\nmy-ns\n{GLOBAL_SET}\n")

    def test_a_passed_deadline_and_a_refused_connection_are_transient(self):
        for error in (DEADLINE, REFUSED):
            with self.subTest(error=error):
                self.write(state(raw={"get managedcluster -o json": [error]}))
                self.assertIn("ocp-spoke", self.out("kube_retry oc get managedcluster -o json"))

    def test_vendor_helpers_retry_a_transient_error(self):
        self.write(state(raw={"get managedcluster -o json": [TIMEOUT], "get manifestwork -n ocp-spoke": [TIMEOUT]}))
        out = self.out('mc_vendor_of "$(mc_vendor_json)" ocp-spoke; mcoa_rs_rule_names ocp-spoke')
        self.assertEqual(out.split(), ["openshift", *RS_RULES[:2]])
        self.assertEqual(len(json.loads(self.state_path.read_text())["calls"]), 4)

    def test_override_lines_and_lift_hint(self):
        out = self.out('mc_vendor_override_lines "$(mc_vendor_json)"; mc_vendor_override_lines ""; '
                       'mc_vendor_lift_hint overridden')
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], f"overridden: {OVERRIDE}=AKS {TRIGGER}=1766400000")
        self.assertEqual(len(lines), 2)
        hint = shlex.split(lines[1])
        self.assertEqual(hint[:5], ["oc", "--context=hub", "patch", "managedcluster", "overridden"])
        patch = json.loads(hint[hint.index("-p") + 1])
        self.assertEqual(patch, {"metadata": {"annotations": {OVERRIDE: None}, "labels": {TRIGGER: None}}})
        hint = shlex.split(self.out("HUB_CONTEXT='my (hub) & $x'; mc_vendor_lift_hint overridden"))
        self.assertEqual(hint[1], "--context=my (hub) & $x")
        # An empty context: a command for another hub (must-gather analyze).
        hint = shlex.split(self.out("mc_vendor_lift_hint overridden ''"))
        self.assertEqual(hint[:4], ["oc", "patch", "managedcluster", "overridden"])
        self.assertEqual(json.loads(hint[hint.index("-p") + 1]), patch)

    def test_override_value_cannot_forge_output(self):
        """The spoke's agent can write the annotation; the tools print it next to a command to copy."""
        for value in ("AKS\nlocal-cluster: x", "AKS\\nlocal-cluster: x", "AKS; rm -rf x", "$(id)", "`id`", "\x1b[2J", "\\033[2J"):
            self.write(state(mcs=[cluster("aks-spoke", {"vendor": "AKS"}, {OVERRIDE: value})]))
            text = self.out('echo -e "$(mc_vendor_override_lines "$(mc_vendor_json)")"')
            self.assertRegex(text, rf"\Aaks-spoke: {OVERRIDE}=[A-Za-z0-9 ._:=/?-]+\n\Z", repr(value))

    def test_rule_names_read_workload_manifests_only(self):
        """manifestConfigs names every rule of the release; only rendered rules count."""
        mws = {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2]),
                             manifestwork("ocp-spoke", RS_RULES, name="unrelated-work")],
               "aks-spoke": [manifestwork("aks-spoke", [])]}
        self.write(state(mws=mws, fail=["mw_list:overridden"]))
        self.assertEqual(self.out("mcoa_rs_rule_names ocp-spoke").split(), list(RS_RULES[:2]))
        self.assertEqual(self.out("mcoa_rs_rule_names aks-spoke"), "")
        self.assertEqual(self.out("mcoa_rs_rule_names empty-ns"), "")
        self.assertEqual(self.bash("mcoa_rs_rule_names overridden").returncode, 1)

    def test_trigger_label_alone_is_listed(self):
        """A half-lifted override: the annotation is gone, the label is not."""
        self.write(state(mcs=[cluster("half", {"vendor": "OpenShift", TRIGGER: "1"})], mws={}))
        self.assertEqual(self.out('mc_vendor_override_lines "$(mc_vendor_json)"'), f"half: {TRIGGER}=1\n")
        data = json.loads(self.run_tool("bin/rs-status", "--json", "--release", "5.1").stdout)
        self.assertEqual([o["name"] for o in data["vendor_overrides"]], ["half"])

    def setup_observability(self, script, *functions, raw=None):
        """Run a script after the named functions of bin/setup-observability. Returns its output and its writes."""
        self.write(state(raw=raw))
        source = (ROOT / "bin/setup-observability").read_text()
        code = [re.search(r"^" + name + r"\(\) \{\n.*?^\}\n", source, re.M | re.S).group() for name in functions]
        out = self.out("".join(code) + "MANIFESTS_DIR=/m\nRS_RELEASE=5.1\n" + script)
        return ANSI.sub("", out), [c for c in json.loads(self.state_path.read_text())["calls"] if re.match("(apply|delete) ", c)]

    def test_uninstall_on_51_checks_the_mcoa_cleanup(self):
        """Also when the MCO CR could not be read: only a read that worked can say that there is none."""
        delete = ["delete mco observability --wait=true --timeout=120s"]
        for answer, text, writes in (("multiclusterobservability/observability", "CLEANUP mcoa", delete),
                                     ({"error": "Error from server: synthetic failure"}, "CLEANUP mcoa", delete),
                                     ("", "MCO CR not found, nothing to delete", [])):
            with self.subTest(answer=answer):
                out, done = self.setup_observability('confirm() { :; }\nverify_rs_cleanup() { echo "CLEANUP $1"; }\ndo_uninstall\n',
                                                     "do_uninstall", raw={"get mco": answer})
                self.assertIn(text, out)
                self.assertEqual(done, writes)

    def test_install_does_not_replace_a_storage_secret_it_could_not_read(self):
        """It holds the credentials of the user's object storage, and the template points at an empty one."""
        script = """create_manifests_if_missing() { :; }
            detect_stuck_manifestworks() { :; }
            do_install
            """
        storage = [f"apply -f /m/{name}.yaml" for name in
                   ("seaweedfs-deployment", "seaweedfs-service", "thanos-object-storage-secret")]
        for answer, writes in (("", storage), ([TIMEOUT], storage), ("secret/thanos-object-storage", []),
                               ([TIMEOUT] * 9, []), ({"error": "Error from server: synthetic failure"}, [])):
            with self.subTest(answer=answer):
                _, done = self.setup_observability(script, "existing_storage_endpoint", "do_install",
                                                   raw={"get secret thanos-object-storage": answer, "get mco": "True"})
                self.assertEqual(done, ["apply -f /m/namespace.yaml", *writes, "apply -f /m/mco-cr.yaml"])

    def test_only_rs_e2e_keeps_the_50_only_gate(self):
        """The tools treat every 5.x as MCOA-only; rs-e2e keeps 5.0-only phase defaults and phase 0a."""
        hits = subprocess.run(["git", "grep", "-n", "release_is_50", "--", "bin", "lib"], cwd=ROOT,
                              text=True, capture_output=True).stdout.splitlines()
        files = sorted({h.split(":", 1)[0] for h in hits})
        self.assertEqual(files, ["bin/rs-e2e", "lib/common.sh"], hits)


class RsStatusTests(Base):

    def test_51_is_mcoa_and_non_openshift_zero_is_not_red(self):
        result = self.run_tool("bin/rs-status", "--hub-only", "--release", "5.1")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn("MCOA (ManifestWork-based)", ANSI.sub("", out))
        self.assertIn("ocp-spoke: 2 PrometheusRule(s)", ANSI.sub("", out))
        aks = line(out, "aks-spoke: 0 PrometheusRules")
        self.assertIn("(non-OpenShift: MCOA renders none)", aks)
        self.assertNotIn(RED, aks)
        overridden = line(out, "overridden: 0 PrometheusRules")
        self.assertNotIn(RED, overridden)
        self.assertIn("MCOA vendor overrides:", ANSI.sub("", out))
        self.assertIn(f"overridden: {OVERRIDE}=AKS {TRIGGER}=1766400000", ANSI.sub("", out))
        self.assertIn("lift: oc --context=hub patch managedcluster overridden --type=merge", out)
        self.assertIn(NOTE, out)

    def test_openshift_zero_stays_red(self):
        mws = {"ocp-spoke": [manifestwork("ocp-spoke", [])]}
        self.write(state(mcs=fleet()[:1], mws=mws))
        result = self.run_tool("bin/rs-status", "--hub-only", "--release", "5.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(RED, line(result.stdout, "ocp-spoke: 0 PrometheusRules"))
        self.assertNotIn("MCOA vendor overrides", ANSI.sub("", result.stdout))

    def test_unreadable_manifestworks_are_loud(self):
        self.write(state(fail=["mw_list:aks-spoke"]))
        result = self.run_tool("bin/rs-status", "--hub-only", "--release", "5.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(RED, line(result.stdout, "aks-spoke: could not read ManifestWorks"))
        self.assertNotIn("aks-spoke: 0 PrometheusRules", ANSI.sub("", result.stdout))

    def test_unreadable_managedclusters_are_loud(self):
        """The report goes on after the failed read, and shows no cluster as having 0 rules."""
        self.write(state(fail=["mc_list"]))
        result = self.run_tool("bin/rs-status", "--release", "5.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [row for row in result.stdout.splitlines() if "Could not read the ManagedClusters" in row]
        self.assertEqual(len(rows), 2, result.stdout)   # the ManifestWork list and the spoke list
        for row in rows:
            self.assertIn(RED, row)
        out = ANSI.sub("", result.stdout)
        self.assertNotIn("0 PrometheusRules", out)
        self.assertIn("Operator Pods:", out)

    def test_spoke_list_follows_the_vendor(self):
        rule = "acm-rs-namespace-prometheus-rules 1d"
        log = "I1223 12:00:00.000000 1 request.go:697] Waited for 1.1s, request: GET:https://api.rs-hub.example.com/apis"
        read = "get prometheusrule -n openshift-monitoring"
        mcs = fleet()[:2] + [cluster(n, {"vendor": "AKS"}) for n in ("aks-stale", "aks-no-crd", "aks-dead")]
        self.write(state(mcs=mcs, raw={
            f"ocp-spoke: {read}": f"{log}\n{rule}", f"aks-stale: {read}": rule, f"aks-spoke: {read}": log,
            f"aks-no-crd: {read}": {"error": "error: the server doesn't have a resource type \"prometheusrule\""},
            f"aks-dead: {read}": {"error": "Unable to connect to the server: dial tcp: no such host"}}))
        result = self.run_tool("bin/rs-status", "--release", "5.1")
        self.assertEqual(result.returncode, 0, result.stderr)
        spokes = result.stdout.split("Spoke PrometheusRules:")[1].split("Operator Pods:")[0]
        self.assertIn(GREEN, line(spokes, "ocp-spoke (ocp-spoke):"))
        self.assertIn(YELLOW, line(spokes, "aks-stale (aks-stale): (non-OpenShift: MCOA should render none)"))
        for name in ("aks-spoke", "aks-no-crd"):
            row = line(spokes, f"{name} ({name}): no right-sizing PrometheusRules (non-OpenShift: MCOA renders none)")
            self.assertNotIn(RED, row)
        self.assertIn(RED, line(spokes, "aks-dead (aks-dead): could not read the PrometheusRules"))
        self.assertNotIn("I1223", spokes)

    def test_names_the_detected_release(self):
        """Every 5.x is handled as 5.0; the text names the real version."""
        out = ANSI.sub("", self.run_tool("bin/rs-status", "--hub-only").stdout)
        self.assertIn("Release: ACM 5.1.0", out)
        result = self.run_tool("bin/rs-mode-switch", "mco")
        self.assertIn("ACM 5.1.0 does not support MCO (Policy-based) mode", ANSI.sub("", result.stdout + result.stderr))

    def test_rules_on_a_non_openshift_cluster_are_flagged(self):
        mws = {"aks-spoke": [manifestwork("aks-spoke", RS_RULES[:1])]}
        self.write(state(mcs=fleet()[1:2], mws=mws))
        result = self.run_tool("bin/rs-status", "--hub-only", "--release", "5.0")
        self.assertIn("(non-OpenShift: MCOA should render none)", line(result.stdout, "aks-spoke: 1 PrometheusRule(s)"))

    def test_json_vendor_overrides(self):
        result = self.run_tool("bin/rs-status", "--json", "--release", "5.1")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["mode"], "mcoa")
        self.assertEqual(data["vendor_overrides"], [
            {"name": "overridden", "openshift": False, "override": "AKS", "trigger": "1766400000"}])

        self.write(state(fail=["mc_json"]))
        data = json.loads(self.run_tool("bin/rs-status", "--json", "--release", "5.1").stdout)
        self.assertIsNone(data["vendor_overrides"])

        self.write(state(release="2.17.0"))
        data = json.loads(self.run_tool("bin/rs-status", "--json", "--release", "2.17").stdout)
        self.assertEqual(data["mode"], "mco")
        self.assertIsNone(data["vendor_overrides"])

    def test_status_tools_only_read(self):
        for args in (("bin/rs-status",), ("bin/rs-status", "--json"), ("bin/rs-mode-switch", "status")):
            self.write(state())
            self.run_tool(*args)
            calls = json.loads(self.state_path.read_text())["calls"]
            self.assertTrue(calls, args)
            self.assertEqual([c for c in calls if not re.match(r"(--\S+ )*(get|config|cluster-info|explain)\b", c)], [], args)

    def test_release_flag_rejects_unknown(self):
        result = self.run_tool("bin/rs-status", "--release", "5.2")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("2.16, 2.17, 5.0, or 5.1", result.stdout + result.stderr)

    def test_unreadable_adc_is_not_unset(self):
        """A failed read of the AddOnDeploymentConfig must not pass as "not set (auto-enables)"."""
        for tool in (("bin/rs-status", "--release", "5.1"), ("bin/rs-mode-switch", "--release", "5.1", "status")):
            for raw, expected in (({}, ["not set (auto-enables)"] * 2 + ["not set"] * 2),
                                  ({"get addondeploymentconfig": [TIMEOUT] * 9}, ["unknown (could not be read)"] * 4)):
                with self.subTest(tool=tool[0], raw=raw):
                    self.write(state(raw=raw))
                    out = ANSI.sub("", self.run_tool(*tool).stdout)
                    self.assertEqual(re.findall(r"platform(?:Namespace|Virtualization|Workload|Pod)RightSizing: +(.+)", out), expected)
        unset = dict.fromkeys(("namespace", "virtualization", "workload", "pod"))
        for raw, expected in (({}, unset), ({"get addondeploymentconfig": [TIMEOUT] * 9}, None)):
            with self.subTest(tool="bin/rs-status --json", raw=raw):
                self.write(state(raw=raw))
                data = json.loads(self.run_tool("bin/rs-status", "--json", "--release", "5.1").stdout)
                self.assertEqual(data["adc"], expected)


    def test_an_unreadable_mco_cr_is_an_error(self):
        """Not "not found", and no mode, no flags and no JSON made up from it."""
        for release in ("2.17", "5.1"):
            for args in ((), ("--json",)):
                with self.subTest(release=release, args=args):
                    self.write(state(raw={"get mco": FAILURE}))
                    result = self.run_tool("bin/rs-status", "--release", release, *args)
                    self.assertEqual((result.returncode, result.stdout), (1, ""))
                    self.assertIn("Could not read the MCO CR 'observability'", result.stderr)
        self.write(state(raw={"get mco": [TIMEOUT]}))   # a stalled read is tried again
        self.assertEqual(json.loads(self.run_tool("bin/rs-status", "--json").stdout)["mco_cr"]["namespace_enabled"], True)

    def test_without_an_mco_cr(self):
        self.write({**state(), "mco": None})
        result = self.run_tool("bin/rs-status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("MCO CR 'observability' not found. Set up observability first:", result.stdout)
        result = self.run_tool("bin/rs-status", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(json.loads(result.stdout)["mco_cr"])

    def test_json_flags_and_versions(self):
        """release is the behavior the tools use, mch_version what the hub reports. A flag that is not set is null, not false."""
        data = state(release="5.0.2")
        data["mco"]["spec"]["capabilities"]["platform"]["analytics"].update(
            virtualizationRightSizingRecommendation={"enabled": False}, podRightSizingRecommendation={"enabled": True})
        self.write(data)
        for args, release, version in (((), "5.0", "5.0.2"), (("--release", "5.1"), "5.1", None)):
            out = json.loads(self.run_tool("bin/rs-status", "--json", *args).stdout)
            self.assertEqual((out["release"], out["mch_version"]), (release, version))
            self.assertEqual(out["mco_cr"], {"namespace_enabled": True, "virtualization_enabled": False,
                                             "workload_enabled": None, "pod_enabled": True})

    def test_a_cluster_being_deleted_is_named_not_checked(self):
        """Its add-ons go before its ManagedCluster does: a missing rule there is no fault."""
        mcs = fleet()[:1] + [cluster("going", {"vendor": "OpenShift"}, deleting=True)]
        self.write(state(mcs=mcs))
        out = ANSI.sub("", self.run_tool("bin/rs-status", "--release", "5.1").stdout)
        self.assertIn("Not checked, being deleted: going", out)
        self.assertEqual(len(re.findall(r"\bgoing\b", out)), 1, out)
        self.assertIn("ocp-spoke: 2 PrometheusRule(s)", out)
        self.assertIn("ocp-spoke (ocp-spoke):", out)

    def test_the_operator_for_the_dashboards_is_found_in_either_namespace(self):
        for tool in (("bin/rs-status",), ("bin/rs-mode-switch", "status")):
            for namespace in (*COO_NAMESPACES, "elsewhere"):
                with self.subTest(tool=tool[0], namespace=namespace):
                    self.write(state(raw={f"get csv -n {namespace}": COO}))
                    result = self.run_tool(*tool)
                    out = ANSI.sub("", result.stdout + result.stderr)
                    self.assertIn("COO: not installed" if namespace == "elsewhere" else "COO: installed (Succeeded)", out)

    def test_what_could_not_be_read_is_not_missing(self):
        """Nor is it "disabled", "not installed" or "not running"."""
        raw = {"get csv": FAILURE, "get pods": FAILURE,
               "get configmap rs-namespace-config": FAILURE, "get configmap rs-workload-config": FAILURE}
        for tool, names in ((("bin/rs-status",), ("rs-namespace-config", "rs-workload-config", "MCO", "MCOA", "COO", "Perses pod")),
                            (("bin/rs-mode-switch", "status"), ("rs-namespace-config", "rs-workload-config", "COO", "Perses pod"))):
            with self.subTest(tool=tool[0]):
                self.write(state(raw=raw))
                result = self.run_tool(*tool)
                out = ANSI.sub("", result.stdout + result.stderr)
                self.assertEqual(result.returncode, 0, out)
                for name in names:
                    self.assertRegex(out, rf"(?m)  {name}: +could not be read$")
                    self.assertNotRegex(out, rf"  {name}: +(not (found|installed|running|in ACM)|disabled)")

    def test_a_configmap_that_is_not_there(self):
        """Only an enabled feature needs it. A CR without the field: this ACM does not have the feature."""
        data = state(release="5.0.2")
        analytics = data["mco"]["spec"]["capabilities"]["platform"]["analytics"]
        analytics["workloadRightSizingRecommendation"] = {"enabled": False}
        for pod, text in (({}, "not in ACM 5.0.2"), ({"enabled": False}, "disabled"), ({"enabled": True}, "not found")):
            with self.subTest(pod=pod):
                analytics.pop("podRightSizingRecommendation", None)
                if pod:
                    analytics["podRightSizingRecommendation"] = pod
                self.write(data)
                out = ANSI.sub("", self.run_tool("bin/rs-status", "--hub-only").stdout)
                self.assertIn(f"    rs-virt-config: not found\n    rs-workload-config: disabled\n    rs-pod-config: {text}\n", out)

    def test_the_policies_are_looked_up_in_the_namespace_of_their_feature(self):
        """In MCO mode, by their full type: Kyverno has a Policy, too."""
        policy, placement, binding = (f"get {kind}.open-cluster-management.io" for kind in (
            "policy.policy", "placement.cluster", "placementbinding.policy"))
        for virt, text in (("policy/fixture", "exists"), ("", "not found"), (FAILURE, "could not be read")):
            with self.subTest(text=text):
                self.write(bound(state(release="2.17.0", raw={
                    f"{policy} rs-prom-rules-policy -n {GLOBAL_SET}": "policy/fixture",
                    f"{policy} rs-virt-prom-rules-policy -n my-ns": virt,
                    f"{placement} rs-placement -n {GLOBAL_SET}": "placement/fixture",
                    f"{placement} rs-virt-placement -n my-ns": virt,
                    f"{binding} rs-policyset-binding -n {GLOBAL_SET}": "placementbinding/fixture",
                    f"{binding} rs-virt-policyset-binding -n my-ns": virt}), virtualization="my-ns"))
                out = ANSI.sub("", self.run_tool("bin/rs-status", "--hub-only").stdout)
                self.assertIn("  MCO Policy Resources:\n" + "".join(
                    f"    {kind}/rs-{name} ({GLOBAL_SET}): exists\n    {kind}/rs-virt-{name} (my-ns): {text}\n" for kind, name in (
                        ("policy", "prom-rules-policy"), ("placement", "placement"), ("placementbinding", "policyset-binding"))), out)
                result = self.run_tool("bin/rs-mode-switch", "status")
                out = ANSI.sub("", result.stdout + result.stderr)
                self.assertIn("  Policy (namespace): exists\n", out)
                self.assertIn(f"  Policy (virtualization): {text}\n", out)

    def test_a_spoke_context_without_a_managedcluster(self):
        out = ANSI.sub("", self.run_tool("bin/rs-status", "--spoke", "nowhere").stdout)
        self.assertIn("No managed cluster to check for spoke context 'nowhere'", out)

    def test_watch_goes_on_after_a_failed_read(self):
        """The error is on the screen, and the next refresh can work."""
        self.write(state(raw={"get mco observability": [FAILURE]}))
        (self.path / "clear").symlink_to("/usr/bin/true")
        (self.path / "sleep").unlink()
        (self.path / "sleep").write_text('#!/bin/sh\necho x >> "$0.calls"\n[ "$(wc -l < "$0.calls")" -lt 2 ] || kill "$PPID"\n')
        (self.path / "sleep").chmod(0o755)
        result = self.run_tool("bin/rs-status", "--hub-only", "--watch")
        self.assertEqual(result.returncode, -15, result.stderr)
        self.assertEqual(result.stderr.count("Could not read the MCO CR 'observability'"), 1, result.stderr)
        out = ANSI.sub("", result.stdout)
        self.assertEqual((out.count("Refreshing every 10s"), out.count("MCOA (ManifestWork-based)")), (2, 1), out)


class RsModeSwitchTests(Base):

    OLD_CRD = {"explain mco.spec": {"error": 'error: field "workloadRightSizingRecommendation" does not exist'}}

    def switch(self, *args, raw=None):
        """Run rs-mode-switch. Returns its exit code, its output and the flags it patched into the MCO CR."""
        self.write(state(raw=raw))
        result = self.run_tool("bin/rs-mode-switch", *args)
        patches = [c for c in json.loads(self.state_path.read_text())["calls"] if " patch " in f" {c}"]
        flags = {}
        for patch in patches:
            self.assertRegex(patch, r"^(--\S+ )*patch mco observability --type=merge -p \{")
            analytics = json.loads(patch[patch.index("{"):])["spec"]["capabilities"]["platform"]["analytics"]
            flags.update({key.replace("RightSizingRecommendation", ""): value for key, value in analytics.items()})
        return result.returncode, ANSI.sub("", result.stdout + result.stderr), flags

    def test_enable_and_disable_change_the_chosen_feature_only(self):
        every = ("namespace", "virtualization", "workload", "pod")
        for verb, on in (("enable", True), ("disable", False)):
            for options, keys in (((), every), (("--ns-only",), every[:1]), (("--virt-only",), every[1:2]),
                                  (("--workload-only",), every[2:3]), (("--pod-only",), every[3:])):
                with self.subTest(verb=verb, options=options):
                    code, out, flags = self.switch(verb, *options)
                    self.assertEqual((code, flags), (0, {key: {"enabled": on} for key in keys}), out)
                    self.assertIn(f"Right-sizing {verb}d in MCO CR", out)

    def test_enable_and_disable_follow_the_crd(self):
        """An MCO CRD without the workload and pod fields drops them silently; an unreadable one is neither old nor new."""
        unreadable = {"explain mco.spec": {"error": "Error from server: synthetic failure"}}
        for verb, on in (("enable", True), ("disable", False)):
            code, out, flags = self.switch(verb, raw=self.OLD_CRD)
            self.assertEqual((code, flags), (0, {key: {"enabled": on} for key in ("namespace", "virtualization")}), out)
            for args, raw, text in (((verb, "--workload-only"), self.OLD_CRD, "This MCO CRD does not have workload right-sizing"),
                                    ((verb, "--pod-only"), self.OLD_CRD, "This MCO CRD does not have pod right-sizing"),
                                    ((verb,), unreadable, "Could not tell whether this MCO CRD has workload and pod right-sizing"),
                                    ((verb, "--ns-only"), unreadable, "Could not tell whether this MCO CRD has workload"),
                                    ((verb, "--workload"), None, "Unknown option: --workload")):
                with self.subTest(args=args):
                    code, out, flags = self.switch(*args, raw=raw)
                    self.assertEqual((code, flags), (1, {}), out)
                    self.assertIn(text, out)
                    self.assertNotIn(f"{verb}d in MCO CR", out)

    def test_a_refused_patch_is_not_a_success(self):
        for verb in ("enable", "disable"):
            code, out, _ = self.switch(verb, raw={"patch mco": {"error": "Error from server (Forbidden): synthetic failure"}})
            self.assertNotEqual(code, 0, out)
            self.assertNotIn(f"{verb}d in MCO CR", out)

    def test_a_refused_mode_switch_is_not_a_success(self):
        """The MCO CR keeps the annotation it had, so the mode is the old one."""
        for mode, annotation in (("mcoa", ""), ("mco", "true")):
            for refused in (True, False):
                with self.subTest(mode=mode, refused=refused):
                    raw = {"annotate mco": {"error": "Error from server (Forbidden): synthetic failure"}} if refused else None
                    self.write(state(release="2.17.0", annotation=annotation, raw=raw))
                    result = self.run_tool("bin/rs-mode-switch", "--release", "2.17", mode, "--no-wait")
                    out = result.stdout + result.stderr
                    self.assertEqual(result.returncode != 0, refused, out)
                    self.assertEqual("Forbidden" in out, refused, out)
                    self.assertEqual(f"Switched to {mode.upper()} mode" in out, not refused, out)

    def test_an_unreadable_mode_is_an_error(self):
        """Nothing is known about the mode then, so it is not "Already in MCO mode" and not "MCO CR not found"."""
        for args, text in ((("mco", "--no-wait"), "Could not read the right-sizing mode"),
                           (("mcoa", "--no-wait"), "Could not read the right-sizing mode"),
                           (("status",), "Could not read the MCO CR 'observability'")):
            with self.subTest(args=args):
                self.write(state(release="2.17.0", annotation="true",
                                 raw={"get mco": {"error": "Error from server (Forbidden): synthetic failure"}}))
                result = self.run_tool("bin/rs-mode-switch", "--release", "2.17", *args)
                out = ANSI.sub("", result.stdout + result.stderr)
                self.assertEqual(result.returncode, 1, out)
                self.assertIn(text, out)
                self.assertNotRegex(out, "Already in|Switch|Mode: |not found")

    def test_a_switch_without_an_mco_cr(self):
        """That is another answer than a CR that could not be read."""
        for mode in ("mcoa", "mco"):
            with self.subTest(mode=mode):
                self.write({**state(release="2.17.0"), "mco": None})
                result = self.run_tool("bin/rs-mode-switch", "--release", "2.17", mode, "--no-wait")
                out = ANSI.sub("", result.stdout + result.stderr)
                self.assertEqual(result.returncode, 1, out)
                self.assertIn("MCO CR 'observability' not found. Set up observability first: bin/setup-observability\n", out)
                self.assertNotRegex(out, "Could not read|Switch")

    def test_status_without_an_mco_cr(self):
        self.write({**state(), "mco": None})
        result = self.run_tool("bin/rs-mode-switch", "status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("MCO CR not found. Set up observability first:", result.stdout)

    def test_status_names_a_cluster_being_deleted(self):
        """It is not checked: its add-ons go before its ManagedCluster does."""
        self.write(state(mcs=fleet()[:1] + [cluster("going", {"vendor": "OpenShift"}, deleting=True)]))
        result = self.run_tool("bin/rs-mode-switch", "--release", "5.1", "status")
        out = ANSI.sub("", result.stdout + result.stderr)
        self.assertIn("[WARN]   Not checked here or under ManifestWork PrometheusRules, being deleted: going", out)
        self.assertEqual(len(re.findall(r"\bgoing\b", out)), 1, out)
        self.assertIn("ocp-spoke: 2 PrometheusRule(s)", out)

    def test_51_has_no_mco_mode(self):
        result = self.run_tool("bin/rs-mode-switch", "--release", "5.1", "mco")
        self.assertEqual(result.returncode, 1)
        self.assertIn("ACM 5.1 does not support MCO (Policy-based) mode", ANSI.sub("", result.stdout + result.stderr))
        result = self.run_tool("bin/rs-mode-switch", "--release", "5.1", "mcoa")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ACM 5.1: Always MCOA", ANSI.sub("", result.stdout + result.stderr))

    def test_status_is_vendor_aware(self):
        result = self.run_tool("bin/rs-mode-switch", "--release", "5.1", "status")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        out = ANSI.sub("", result.stdout + result.stderr)
        self.assertIn("aks-spoke: 0 PrometheusRules (non-OpenShift: MCOA renders none)", out)
        self.assertNotIn("[ERROR]     aks-spoke", out)
        self.assertNotIn("Total: 0", out)
        self.assertIn(f"overridden: {OVERRIDE}=AKS {TRIGGER}=1766400000", out)
        self.assertIn(NOTE, out)

    def test_status_flags_rules_on_a_non_openshift_cluster(self):
        self.write(state(mcs=fleet()[1:2], mws={"aks-spoke": [manifestwork("aks-spoke", RS_RULES[:1])]}))
        result = self.run_tool("bin/rs-mode-switch", "--release", "5.0", "status")
        self.assertRegex(ANSI.sub("", result.stdout + result.stderr),
                         r"WARN.*aks-spoke: 1 PrometheusRule\(s\) \(non-OpenShift: MCOA should render none\)")

    def test_status_with_no_openshift_cluster(self):
        mcs = fleet()[1:2]
        self.write(state(mcs=mcs, mws={"aks-spoke": [manifestwork("aks-spoke", [])]}))
        result = self.run_tool("bin/rs-mode-switch", "--release", "5.0", "status")
        out = ANSI.sub("", result.stdout + result.stderr)
        self.assertIn("Total: 0 PrometheusRules (no OpenShift ManagedCluster)", out)
        self.assertNotIn("Total: 0 PrometheusRules across all spokes", out)

    def test_status_openshift_zero_is_an_error(self):
        self.write(state(mcs=fleet()[:1], mws={"ocp-spoke": [manifestwork("ocp-spoke", [])]}))
        result = self.run_tool("bin/rs-mode-switch", "--release", "5.0", "status")
        out = ANSI.sub("", result.stdout + result.stderr)
        self.assertRegex(out, r"ERROR.*ocp-spoke: 0 PrometheusRules")
        self.assertIn("Total: 0 PrometheusRules across all spokes", out)

    def test_status_total_is_unknown_after_a_failed_read(self):
        self.write(state(mcs=fleet()[1:2], mws={}, fail=["mw_list:aks-spoke"]))
        result = self.run_tool("bin/rs-mode-switch", "--release", "5.0", "status")
        out = ANSI.sub("", result.stdout + result.stderr)
        self.assertRegex(out, r"ERROR.*aks-spoke: could not read ManifestWorks")
        self.assertIn("Total: unknown (could not read the ManifestWorks of 1 cluster(s))", out)
        self.assertNotIn("Total: 0", out)

    def test_status_has_no_total_without_the_managedclusters(self):
        """One failed read is said once, where the ManagedClusters are first needed; no cluster is listed."""
        for knob in ("mc_list", "mc_json"):
            with self.subTest(fail=knob):
                self.write(state(fail=[knob]))
                result = subprocess.run([str(ROOT / "bin/rs-mode-switch"), "--release", "5.0", "status"], env=self.env,
                                        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
                out = ANSI.sub("", result.stdout)   # stderr (the errors) in its place
                self.assertEqual(result.returncode, 0, out)
                self.assertEqual(len(re.findall("Could not read the ManagedClusters", out)), 1, out)
                spec_hash = out.split("ManagedClusterAddon specHash:")[1].split("Hub Resources:")[0]
                self.assertRegex(spec_hash, r"ERROR.*Could not read the ManagedClusters")
                for name in ("ocp-spoke", "aks-spoke", "overridden"):
                    self.assertNotIn(name, out)
                self.assertNotIn("Total:", out)

    def test_status_reads_the_managedclusters_once(self):
        """The specHash and ManifestWork checks share one read."""
        self.write(state(raw={"get managedclusteraddon": "fixture-spec-hash"}))
        result = self.run_tool("bin/rs-mode-switch", "--release", "5.1", "status")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = json.loads(self.state_path.read_text())["calls"]
        reads = [c for c in calls if re.search(r"\bget managedcluster\b", c)]
        self.assertEqual(len(reads), 1, reads)
        out = ANSI.sub("", result.stdout + result.stderr)
        for name in ("ocp-spoke", "aks-spoke", "overridden"):
            self.assertIn(f"{name}: fixture-spec-hash", out)
        self.assertIn("ocp-spoke: 2 PrometheusRule(s)", out)

    def test_status_with_rs_off_lists_the_override(self):
        """An override left while RS is off still changes what MCOA renders once RS is on."""
        self.write(state(mcs=fleet()[:1] + fleet()[2:], mws={"ocp-spoke": [manifestwork("ocp-spoke", [])]}, enabled=False))
        result = self.run_tool("bin/rs-mode-switch", "--release", "5.1", "status")
        out = ANSI.sub("", result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("[INFO]", line(out, "ocp-spoke: 0 PrometheusRules"))
        self.assertNotRegex(out, r"ERROR.*0 PrometheusRules")
        self.assertIn(f"overridden: {OVERRIDE}=AKS {TRIGGER}=1766400000", out)
        self.assertIn("lift: oc --context=hub patch managedcluster overridden --type=merge", out)

    def test_a_mode_switch_waits_for_the_policies_in_their_namespace(self):
        """A Policy that could not be read is not cleaned up, and not created."""
        prom, virt = ("get policy.policy.open-cluster-management.io " + name for name in (
            "rs-prom-rules-policy -n team-a", "rs-virt-prom-rules-policy -n my-ns"))
        there, left = "policy/fixture", "still exists (or could not be read)"
        gone = {"error": 'Error from server (NotFound): policies.policy.open-cluster-management.io "fixture" not found'}
        dashboards = {"get csv -n openshift-operators": COO, "get pods -n openshift-operators": "perses-0 1/1 Running 0 1d",
                      "get persesdashboard -n observability-analytics": "\n".join(DASHBOARDS[:4])}
        for mode, raw, texts, fallback in (
                ("mcoa", {}, ["MCO Policy resources cleaned up"], False),
                ("mcoa", {prom: [there]}, ["MCO Policy resources cleaned up"], False),
                ("mcoa", {prom: there}, [f"MCO Policy rs-prom-rules-policy {left}"], False),
                ("mcoa", {virt: there}, [f"MCO Policy rs-virt-prom-rules-policy {left}"], False),
                ("mcoa", {prom: FAILURE, virt: FAILURE}, [f"MCO Policy rs-prom-rules-policy {left}",
                                                          f"MCO Policy rs-virt-prom-rules-policy {left}"], False),
                ("mco", {prom: there}, ["MCO auto-created Policies"], False),
                ("mco", {prom: gone}, ["MCO did not auto-create Policies"], True),
                ("mco", {prom: FAILURE}, ["MCO did not auto-create Policies"], True)):
            with self.subTest(mode=mode, raw=raw):
                self.write(bound(state(release="2.17.0", annotation="" if mode == "mcoa" else "true", raw={**dashboards, **raw}),
                                 namespace="team-a", virtualization="my-ns"))
                result = self.run_tool("bin/rs-mode-switch", mode, TIMEOUT_COO_INSTALL="10", TIMEOUT_PERSES_READY="10")
                out = ANSI.sub("", result.stdout + result.stderr)
                self.assertEqual(result.returncode, 0, out)
                self.assertIn(f"Switched to {mode.upper()} mode", out)
                said = re.findall(r"MCO Policy rs-\S+ still exists \(or could not be read\)|MCO Policy resources cleaned up|"
                                  r"MCO auto-created Policies|MCO did not auto-create Policies", out)
                self.assertEqual(said, texts, out)
                calls = json.loads(self.state_path.read_text())["calls"]
                self.assertEqual(any("patch configmap" in c for c in calls), fallback)


class ClusterListTests(Base):
    """The status commands of the setup tools, each with its own list of ManagedClusters."""

    def test_a_joined_cluster_is_not_an_available_one(self):
        mcs = [cluster(name) for name in ("up", "down", "new")]
        for mc, available in zip(mcs, ("True", "Unknown", None)):
            conditions = {"ManagedClusterJoined": "True", "ManagedClusterConditionAvailable": available}
            mc["status"]["conditions"] = [{"type": k, "status": v} for k, v in conditions.items() if v]
        self.write(state(mcs=mcs, raw={"api-resources": "managedclusters"}))
        for tool, expected in (
                ("setup-observability", ("[OK] up: Available", "[WARN] down: Available=Unknown", "[WARN] new: Available=<none>")),
                ("install-custom-acm", ("[OK] up (hub=true, available=True)", "[WARN] down (hub=true, available=Unknown)",
                                        "[WARN] new (hub=true, available=<none>)")),
                ("add-managed-cluster", ("up true True True <none>", "down true Unknown True <none>", "new true <none> True <none>",
                                         "[INFO] Total: 3 cluster(s), 1 available"))):
            with self.subTest(tool=tool):
                result = self.run_tool("bin/" + tool, "status")
                self.assertEqual(result.returncode, 0, result.stderr)
                rows = [" ".join(ANSI.sub("", row).split()) for row in result.stdout.splitlines()]
                for row in expected:
                    self.assertIn(row, rows)

    def test_an_unreadable_list_is_an_error(self):
        """Not "no clusters" and not a silent end. One slow answer is tried again."""
        listing = "get managedcluster --no-headers"
        slow = "net/http: request canceled (Client.Timeout exceeded while awaiting headers)"
        no_crd = 'error: the server doesn\'t have a resource type "managedcluster"'
        for title, mcs, answer, code, count in (
                ("failed read", [cluster("one")], {"error": "Error from server: synthetic failure"}, 1, None),
                ("one timeout", [cluster("one")], [{"error": slow}], 0, 1),
                ("no cluster", [], [], 0, 0),
                ("ACM still installing", [], {"error": no_crd}, 0, 0)):
            for tool in ("setup-observability", "install-custom-acm", "add-managed-cluster"):
                with self.subTest(title, tool=tool):
                    self.write(state(mcs=mcs, raw={"api-resources": "managedclusters", listing: answer}))
                    result = self.run_tool("bin/" + tool, "status")
                    self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                    self.assertEqual("Could not read the ManagedClusters: Error from server" in result.stderr, code == 1)
                    self.assertEqual("No managed clusters found" in result.stdout, count == 0 and tool == "add-managed-cluster")
                    self.assertEqual(len(re.findall(r"\bone\b", ANSI.sub("", result.stdout))), count or 0)
                    if not count:
                        self.assertNotRegex(result.stdout, "(?i)available=")
                    if tool == "install-custom-acm" and count is not None:
                        self.assertIn(f"ManagedClusters: {count}\n", result.stdout)


    def test_an_unreadable_mco_cr_is_an_error(self):
        """Not "not found". The rest of the report is still printed."""
        for change, code, text in (({"raw": {"get mco observability": FAILURE}}, 1, "[ERROR] MCO CR: could not be read"),
                                   ({"mco": None}, 0, "[WARN] MCO CR: not found"),
                                   ({}, 0, "[WARN] MCO CR: Not Ready (fixture message)"),
                                   ({"ready": True}, 0, "[OK] MCO CR: Ready")):
            with self.subTest(change=change):
                data = state(mcs=[cluster("one")])
                data["mco"]["status"] = {"conditions": [{"type": "Ready", "status": str(change.pop("ready", False)),
                                                         "message": "fixture message"}]}
                self.write({**data, **change})
                result = self.run_tool("bin/setup-observability", "status")
                out = " ".join(ANSI.sub("", result.stdout + result.stderr).split())
                self.assertEqual(result.returncode, code, out)
                self.assertIn(text, out)
                self.assertIn("one: Available=", out)


class ClusterDiagnoseTests(Base):
    """The RS checks of cluster-diagnose, with recording stubs for its report functions."""

    def check(self, release="5.1", name="check_rs_resources", mco_ready=True, then=""):
        source = (ROOT / "bin/cluster-diagnose").read_text()
        funcs = [re.search(rf"^{f}\(\) \{{\n.*?^\}}", source, re.M | re.S).group() for f in (name, "rs_enabled_configmaps")]
        script = ("\n".join(funcs) + '\nadd_issue() { echo "ISSUE $1 $2 FIX $3 NOTE ${4:-}"; }\nrecord_pass() { echo "PASS $1"; }\n'
                  f'record_skip() {{ echo "SKIP $1"; }}\nMCO_READY={str(mco_ready).lower()}\nRS_RELEASE=' + release + f'\n{name}\n{then}\n')
        return self.out(script)

    def test_no_openshift_cluster_is_not_a_warning(self):
        self.write(state(mcs=fleet()[1:2], mws={"aks-spoke": [manifestwork("aks-spoke", [])]}))
        out = self.check()
        self.assertIn("PASS RS resources (MCOA mode): ConfigMaps present, 0 ManifestWork PrometheusRule(s) (no OpenShift", out)
        self.assertNotIn("ISSUE", out)

    def test_override_is_an_issue(self):
        """A leftover override on the only OpenShift cluster must not end as "no OpenShift cluster, all fine"."""
        self.write(state(mcs=fleet()[2:]))
        out = self.check()
        self.assertIn(f"ISSUE WARN MCOA vendor override on ManagedCluster overridden: {OVERRIDE}=AKS {TRIGGER}=1766400000", out)
        self.assertIn("oc --context=hub patch managedcluster overridden --type=merge", out)
        self.assertIn("NOTE " + NOTE, out)
        self.assertNotIn("PASS", out)

    def test_rules_on_a_non_openshift_cluster_are_an_issue(self):
        mcs = fleet()[:2] + [cluster("eks-spoke", {"vendor": "EKS"})]
        self.write(state(mcs=mcs, mws={mc["metadata"]["name"]: [manifestwork(mc["metadata"]["name"], RS_RULES[:2])] for mc in mcs}))
        out = self.check()
        self.assertIn("ISSUE WARN RS resources (MCOA mode): PrometheusRules rendered for non-OpenShift clusters: "
                      "aks-spoke eks-spoke FIX", out)
        self.assertNotIn("PASS", out)

    def test_openshift_cluster_without_rules_is_named(self):
        """The rules of one cluster must not hide another one that has none."""
        mcs = fleet()[:2] + [cluster(n, {"vendor": "OpenShift"}) for n in ("ocp-2", "ocp-3")]
        self.write(state(mcs=mcs))
        out = self.check()
        self.assertIn("ISSUE WARN RS resources (MCOA mode): 0 ConfigMap(s) missing, "
                      "OpenShift clusters without PrometheusRules: ocp-2 ocp-3 FIX", out)
        self.assertNotIn("PASS", out)

    def test_missing_configmap_warns(self):
        self.write(state(mcs=fleet()[:1], raw={"get configmap rs-virt-config": ""}))
        self.assertIn("ISSUE WARN RS resources (MCOA mode): 1 ConfigMap(s) missing, "
                      "OpenShift clusters without PrometheusRules: none FIX", self.check())

    def test_an_unreadable_configmap_is_not_a_missing_one(self):
        policies = {"get policy.policy.open-cluster-management.io": "policy/fixture"}
        for release, mode in (("5.1", "MCOA"), ("2.17", "MCO")):
            self.write(state(mcs=fleet()[:1], raw={**policies, "get configmap rs-virt-config": FAILURE}))
            out = self.check(release)
            self.assertTrue(out.startswith(f"ISSUE WARN RS resources ({mode} mode): could not read the ConfigMap rs-virt-config"), out)
            self.assertNotRegex(out, "PASS|missing")
            self.assertEqual(out.count("ISSUE"), 1, out)
            self.write(state(mcs=fleet()[:1], raw={**policies, "get configmap rs-virt-config": [TIMEOUT]}))   # tried again
            self.assertIn(f"PASS RS resources ({mode} mode): ConfigMaps present", self.check(release))

    def test_mco_mode_needs_the_policy_of_every_enabled_feature(self):
        """It lives in the namespaceBinding of its feature. The fix must not turn a feature off and on: that
        deletes its ConfigMap with the user's settings, while an operator restart keeps it."""
        read = "get policy.policy.open-cluster-management.io "
        ns = {read + "rs-prom-rules-policy -n open-cluster-management-global-set": "policy/ns"}
        virt = {read + "rs-virt-prom-rules-policy -n my-ns": "policy/virt"}
        warn = "ISSUE WARN RS resources (MCO mode): "
        for raw, off, expected in (
                ({**ns, **virt}, "", "PASS RS resources (MCO mode): ConfigMaps present, 2 Policy(s)\n"),
                (ns, "", warn + "0 ConfigMap(s) missing, Policies missing: my-ns/rs-virt-prom-rules-policy FIX Restart"),
                (ns, "virtualization", "PASS RS resources (MCO mode): ConfigMaps present, 1 Policy(s)\n"),
                (virt, "", warn + "0 ConfigMap(s) missing, Policies missing: "
                 "open-cluster-management-global-set/rs-prom-rules-policy FIX Restart"),
                ({**ns, **virt, "get configmap rs-namespace-config": ""}, "",
                 warn + "1 ConfigMap(s) missing, Policies missing: none FIX Restart"),
                ({read: NO_TYPE}, "virtualization", warn + "0 ConfigMap(s) missing, Policies missing: "
                 "open-cluster-management-global-set/rs-prom-rules-policy FIX Restart"),
                ({**virt, read + "rs-prom-rules-policy": FAILURE}, "",
                 warn + "could not read the Policy rs-prom-rules-policy FIX Check the hub API")):
            with self.subTest(expected=expected):
                data = state(release="2.17.0", raw=raw)
                analytics = data["mco"]["spec"]["capabilities"]["platform"]["analytics"]
                analytics["virtualizationRightSizingRecommendation"]["namespaceBinding"] = "my-ns"
                if off:
                    analytics[off + "RightSizingRecommendation"]["enabled"] = False
                self.write(data)
                out = self.check("2.17")
                self.assertTrue(out.startswith(expected), out)
                self.assertEqual(out.count("ISSUE ") + out.count("PASS "), 1, out)
                self.assertEqual("oc rollout restart deployment/multicluster-observability-operator -n open-cluster-management\n" in out,
                                 "FIX Restart" in expected, out)
                self.assertNotIn("oc patch", out)

    def test_a_cluster_being_deleted_is_named_not_checked(self):
        """No rules and an override on it are no issue: its add-ons go before its ManagedCluster does."""
        self.write(state(mcs=fleet()[:1] + [cluster("going", {"vendor": "OpenShift"}, {OVERRIDE: "AKS"}, deleting=True)]))
        self.assertEqual(self.check(), "SKIP RS resources (MCOA mode): not checked, being deleted: going\n"
                                       "PASS RS resources (MCOA mode): ConfigMaps present, 2 ManifestWork PrometheusRule(s)\n")

    def test_reads_no_more_after_a_failed_configmap_or_policy(self):
        """On a sick hub each read can take a minute."""
        policy = "get policy.policy.open-cluster-management.io"
        for release, raw, expected in (
                ("5.1", {"get configmap rs-namespace-config": FAILURE}, {"get configmap": 1}),
                ("2.17", {"get configmap rs-namespace-config": FAILURE}, {"get configmap": 1}),
                ("2.17", {policy + " rs-prom-rules-policy": FAILURE}, {"get configmap": 2, policy: 2})):   # resource_state asks twice
            with self.subTest(release=release, raw=raw):
                self.write(state(mcs=fleet()[:1], raw=raw))
                out = self.check(release)
                self.assertIn(f"mode): could not read the {'ConfigMap' if 'configmap' in str(raw) else 'Policy'} rs-", out)
                calls = json.loads(self.state_path.read_text())["calls"]
                reads = {kind: sum(kind in c for c in calls) for kind in ("get configmap", policy, "get manifestwork")}
                self.assertEqual({kind: n for kind, n in reads.items() if n}, expected, calls)

    def test_the_health_of_the_managedclusters(self):
        """One that is being deleted is named; "import it again" would be wrong for it."""
        def mc(name, available=None, **options):
            item = cluster(name, **options)
            if available:
                item["status"]["conditions"] = [{"type": "HubAcceptedManagedCluster", "status": "True"},
                                                {"type": "ManagedClusterConditionAvailable", "status": available}]
            return item
        fine, going = mc("one", "True"), mc("going", "Unknown", deleting=True)
        named = "ISSUE WARN ManagedClusters not checked, being deleted: going FIX Wait until they are gone."
        again = "ISSUE WARN ManagedCluster {0}: Available={1} FIX bin/add-managed-cluster add {0} --force-import"
        for mcs, raw, expected in (
                ([fine, mc("two", "True")], {}, ["PASS ManagedClusters: 2 cluster(s), all Available"]),
                ([fine, going], {}, [named, "PASS ManagedClusters: 1 cluster(s), all Available"]),
                ([going], {}, [named]),
                ([], {}, ["PASS ManagedClusters: none found"]),
                ([fine, mc("two", "False"), mc("three")], {}, [again.format("two", "False"), again.format("three", "Unknown")]),
                ([fine], {"get managedcluster -o json": [TIMEOUT]}, ["PASS ManagedClusters: 1 cluster(s), all Available"]),
                ([fine], {"get managedcluster -o json": FAILURE},
                 ["ISSUE WARN ManagedClusters: could not be read FIX Check: oc get managedcluster"])):
            with self.subTest(expected=expected):
                self.write(state(mcs=mcs, raw=raw))
                out = self.check(name="check_managedcluster_health").splitlines()
                self.assertEqual(len(out), len(expected), out)
                for row, start in zip(out, expected):
                    self.assertTrue(row.startswith(start), row)

    def test_the_health_of_the_acm_operator(self):
        """ACM is not missing because its CSV could not be read."""
        read, other = "get csv -n open-cluster-management ", "other.v1   Other   1.0.0   Succeeded\n"
        acm = other + "advanced-cluster-management.v5.0.2   Advanced Cluster Management   5.0.2   "
        for answer, expected in (
                (acm + "Succeeded", "PASS ACM operator: advanced-cluster-management.v5.0.2 (Succeeded)\n"),
                ([TIMEOUT, acm + "Succeeded"], "PASS ACM operator: advanced-cluster-management.v5.0.2 (Succeeded)\n"),
                (acm + "Installing", "ISSUE WARN ACM operator CSV: Installing FIX  NOTE \n"),
                (acm + "Replacing\n" + acm.replace("5.0.2", "5.0.3") + "Installing", "ISSUE WARN ACM operator CSV: Replacing FIX  NOTE \n"),
                (other, "ISSUE FAIL ACM operator CSV not found FIX Install ACM: bin/install-custom-acm NOTE \n"),
                (FAILURE, "ISSUE WARN ACM operator CSV: could not be read FIX Check: oc get csv -n open-cluster-management NOTE \n")):
            with self.subTest(expected=expected):
                self.write(state(raw={read: answer}))
                self.assertEqual(self.check(name="check_operator_health"), expected)

    def test_the_manifestworks_of_a_cluster_being_deleted_are_not_stuck(self):
        """The advice for a stuck one applies the default MCO CR, so it must not come up while a cluster is detached."""
        going, deleting = "going 2026-12-24T00:00:00Z", "work-0 \nwork-1 2026-12-24T00:00:00Z"
        stuck = "ISSUE WARN Stuck ManifestWorks: %s across managed clusters FIX bin/setup-observability install --force-cleanup-mw NOTE \n"
        for clusters, expected in (
                ("one \n" + going, "PASS ManifestWorks: no stuck resources\n"),
                (going, "SKIP Stuck ManifestWorks: no managed clusters\n"),
                ("one \ntwo \n" + going, stuck % 1),
                ("two \nthree \none \n" + going, stuck % 3)):
            with self.subTest(clusters=clusters):
                self.write(state(raw={"get managedcluster -o jsonpath": clusters, "get manifestwork -n one": "work-0 ",
                                      "get manifestwork -n two": deleting, "get manifestwork -n going": deleting,
                                      "get manifestwork -n three": deleting + "\nwork-2 2026-12-24T00:00:00Z"}))
                self.assertEqual(self.check(name="check_stuck_manifestworks"), expected)

    def test_manifestworks_that_could_not_be_read_are_not_fine(self):
        """The stuck ones found before the failed read are still reported, and the clusters after it are named."""
        clusters = {"get managedcluster -o jsonpath": "one \ntwo "}
        stuck = {f"get manifestwork -n {name}": "work-0 2026-12-24T00:00:00Z" for name in ("one", "three")}
        for raw, expected in (
                ({"get managedcluster": FAILURE}, "ISSUE WARN Stuck ManifestWorks: could not read the ManagedClusters FIX "
                                                  "Check: oc get managedcluster NOTE \n"),
                ({**clusters, "get manifestwork -n one": "work-0 ", "get manifestwork -n two": FAILURE},
                 "ISSUE WARN Stuck ManifestWorks: could not read those of two FIX Check: oc get manifestwork -n two NOTE \n"),
                ({**stuck, "get managedcluster -o jsonpath": "one \ntwo \nthree \nfour ", "get manifestwork -n two": FAILURE},
                 "ISSUE WARN Stuck ManifestWorks: 1 across managed clusters FIX bin/setup-observability install --force-cleanup-mw NOTE \n"
                 "ISSUE WARN Stuck ManifestWorks: could not read those of two (not read after that: three, four) FIX "
                 "Check: oc get manifestwork -n two NOTE \n"),
                ({"get managedcluster -o jsonpath": [TIMEOUT, "one \ntwo "]}, "PASS ManifestWorks: no stuck resources\n"),
                ({**clusters, "get manifestwork -n two": [TIMEOUT]}, "PASS ManifestWorks: no stuck resources\n")):
            with self.subTest(expected=expected):
                self.write(state(raw=raw))
                self.assertEqual(self.check(name="check_stuck_manifestworks"), expected)

    def test_the_mco_check_has_an_answer_for_a_failed_read(self):
        """Only a CR that is Ready lets the right-sizing checks run."""
        def conditions(*rows):
            data = state()["mco"]
            data["status"] = {"conditions": [dict(zip(("type", "status", "reason", "message"), row)) for row in rows]}
            return {"mco": data}
        failed = ("Failed", "True", "ObjectStorageConfInvalid", "fixture message")
        for change, expected, ready in (
                ({"raw": {"get mco": FAILURE}}, "ISSUE FAIL MCO: could not read the MCO CR FIX Check the hub API", "false"),
                ({"mco": None}, "ISSUE FAIL MCO CR not found FIX Install observability", "false"),
                (conditions(("Ready", "True")), "PASS MCO: Ready\n", "true"),
                (conditions(("Ready", "False"), failed), "ISSUE FAIL MCO: ObjectStorageConfInvalid — fixture message FIX", "false"),
                (conditions(("Installing", "True")), "ISSUE FAIL MCO: not Ready — ", "false"),
                ({}, "ISSUE FAIL MCO: not Ready — ", "false")):
            with self.subTest(expected=expected):
                self.write({**state(), **change})
                out = self.check(name="check_mco_conditions", then='echo "MCO_READY=$MCO_READY"')
                self.assertTrue(out.startswith(expected), out)
                self.assertTrue(out.endswith(f"\nMCO_READY={ready}\n"), out)

    def test_openshift_cluster_without_rules_warns(self):
        self.write(state(mcs=fleet()[:1], mws={"ocp-spoke": [manifestwork("ocp-spoke", [])]}))
        self.assertIn("ISSUE WARN RS resources (MCOA mode)", self.check())

    def test_counts_the_rules_of_every_cluster(self):
        mcs = fleet()[:1] + [cluster("ocp-2", {"vendor": "OpenShift"})]
        self.write(state(mcs=mcs, mws={"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])],
                                       "ocp-2": [manifestwork("ocp-2", RS_RULES[:2])]}))
        self.assertIn("PASS RS resources (MCOA mode): ConfigMaps present, 4 ManifestWork PrometheusRule(s)\n", self.check())

    def test_every_enabled_feature_needs_its_rule(self):
        """Some rules on a cluster must not hide the missing rule of another enabled feature."""
        mcs = fleet()[:2] + [cluster("ocp-2", {"vendor": "OpenShift"})]
        data = state(mcs=mcs, mws={"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES)], "ocp-2": [manifestwork("ocp-2", RS_RULES[:3])]})
        data["mco"]["spec"]["capabilities"]["platform"]["analytics"].update(
            workloadRightSizingRecommendation={"enabled": True}, podRightSizingRecommendation={"enabled": True})
        self.write(data)
        out = self.check()
        self.assertIn("ISSUE WARN RS resources (MCOA mode): 0 ConfigMap(s) missing, OpenShift clusters without "
                      f"PrometheusRules: none, rules missing: ocp-2/{RS_RULES[3]} FIX", out)
        self.assertNotIn("PASS", out)
        # A feature that is off needs no rule.
        data["mco"]["spec"]["capabilities"]["platform"]["analytics"]["podRightSizingRecommendation"]["enabled"] = False
        self.write(data)
        self.assertIn("PASS RS resources (MCOA mode): ConfigMaps present, 7 ManifestWork PrometheusRule(s)\n", self.check())

    def test_a_cluster_left_out_by_the_placement_is_not_an_issue(self):
        """MCOA applies the placement of each ConfigMap to its own rule only."""
        placement = {"data": {"placementConfiguration": "spec:\n  predicates:\n  - requiredClusterSelector:\n"
                                                        "      labelSelector:\n        matchLabels: {name: ocp-spoke}\n"}}
        mcs = fleet()[:1] + [cluster("ocp-2", {"vendor": "OpenShift"})]
        mws = {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])], "ocp-2": [manifestwork("ocp-2", RS_RULES[:1])]}
        virt = {"get configmap rs-virt-config": json.dumps(placement)}
        self.write(state(mcs=mcs, mws=mws, raw=virt))
        out = self.check()
        self.assertIn("PASS RS resources (MCOA mode): ConfigMaps present, 3 ManifestWork PrometheusRule(s); not compared "
                      f"per cluster (their placementConfiguration selects clusters): {RS_RULES[1]}\n", out)
        self.assertNotIn("ISSUE", out)
        # The other feature is still compared.
        self.write(state(mcs=mcs, mws=dict(mws, **{"ocp-2": [manifestwork("ocp-2", [])]}), raw=virt))
        out = self.check()
        self.assertIn("OpenShift clusters without PrometheusRules: ocp-2 FIX", out)
        self.assertIn(f"NOTE not compared per cluster (their placementConfiguration selects clusters): {RS_RULES[1]}", out)

    def test_unreadable_mco_is_not_disabled(self):
        """A failed read of the MCO CR must not pass as "right-sizing is off"."""
        self.write(state(raw={"get mco observability": {"error": "Error from server: synthetic failure"}}))
        out = self.check()
        self.assertIn("ISSUE WARN RS resources: could not read the MCO CR", out)
        self.assertNotIn("PASS", out)
        self.write(state(enabled=False, raw={"get mco observability": [TIMEOUT]}))   # a stalled read is tried again
        self.assertIn("PASS RS: all features disabled", self.check())

    def test_the_dashboard_check_follows_the_mode(self):
        """ACM 5.x is always MCOA and has no annotation. The operator can be in one of two namespaces."""
        csv = "cluster-observability-operator.v1.0.0   Cluster Observability Operator   1.0.0   Succeeded"
        first = {"get csv -n openshift-cluster-observability-operator": csv}
        second = {"get csv -n openshift-operators": "other.v1   Other   1.0.0   Succeeded\n" + csv}
        listed = "get persesdashboard -n observability-analytics"
        # The operator has dashboards of its own; right-sizing needs one for namespaces and three for VMs.
        no_boards = {listed: "", "get persesdashboard -A": "openshift-operators   one\nopenshift-operators   two"}
        boards = {**no_boards, listed: "\n".join(DASHBOARDS[:4])}
        failure = {"error": "Error from server: synthetic failure"}
        unreadable = {"get mco observability": failure}
        lost = "ISSUE WARN COO installed but right-sizing Perses dashboards are missing: "
        for release, options, expected in (
                ("5.1", {"raw": {**first, **boards}}, "PASS COO/Perses: all 4 right-sizing dashboard(s) found\n"),
                ("5.0", {"raw": {**second, **boards}}, "PASS COO/Perses: all 4 right-sizing dashboard(s) found\n"),
                ("2.17", {"annotation": "v1", "raw": {**second, **boards}}, "PASS COO/Perses: all 4 right-sizing dashboard(s) found\n"),
                ("2.17", {"raw": boards}, "SKIP COO/Perses: MCO mode (not applicable)\n"),
                ("5.1", {"raw": {**first, **no_boards}}, lost + " ".join(DASHBOARDS[:4]) + " FIX"),
                ("5.1", {"raw": {**first, listed: "\n".join(["my-acm-rs-namespace-overview-2"] + DASHBOARDS[1:4])}},
                 lost + "acm-rs-namespace-overview FIX"),
                ("5.1", {"raw": {**first, listed: failure}}, "ISSUE WARN COO/Perses: could not read the dashboards FIX"),
                ("5.1", {"raw": {**first, listed: [TIMEOUT, "\n".join(DASHBOARDS)]}},   # a stalled read is tried again
                 "PASS COO/Perses: all 4 right-sizing dashboard(s) found\n"),
                ("5.1", {"raw": boards}, "ISSUE WARN COO not installed (required for Perses dashboards in MCOA mode) FIX"),
                ("5.1", {"raw": {**boards, "get csv": failure}},
                 "ISSUE WARN COO/Perses: could not read the ClusterServiceVersions FIX Check: oc get csv -A"),
                ("5.1", {"enabled": False}, "SKIP COO/Perses: right-sizing is off (not applicable)\n"),
                ("5.1", {"raw": unreadable}, "SKIP COO/Perses: could not read the MCO CR\n")):
            with self.subTest(release=release, options=options):
                self.write(state(**options))
                out = self.check(release=release, name="check_coo_perses")
                self.assertTrue(out.startswith(expected), out)
                self.assertEqual(out.count("ISSUE ") + out.count("PASS ") + out.count("SKIP "), 1, out)

    def test_every_enabled_feature_needs_its_dashboards(self):
        csv = "cluster-observability-operator.v1.0.0   Cluster Observability Operator   1.0.0   Succeeded"
        for features, boards, expected in (
                (("workload", "pod"), DASHBOARDS, "PASS COO/Perses: all 8 right-sizing dashboard(s) found\n"),
                (("workload", "pod"), DASHBOARDS[:4], "ISSUE WARN COO installed but right-sizing Perses dashboards are missing: "
                 + " ".join(DASHBOARDS[4:]) + " FIX"),
                (("workload",), DASHBOARDS[:6], "PASS COO/Perses: all 6 right-sizing dashboard(s) found\n"),
                (("pod",), DASHBOARDS[:6], "ISSUE WARN COO installed but right-sizing Perses dashboards are missing: "
                 "acm-rs-pod-overview acm-rs-pod-detail FIX")):
            with self.subTest(features=features, boards=len(boards)):
                data = state(raw={"get csv -n openshift-cluster-observability-operator": csv,
                                  "get persesdashboard -n observability-analytics": "\n".join(boards)})
                for name in features:
                    data["mco"]["spec"]["capabilities"]["platform"]["analytics"][name + "RightSizingRecommendation"] = {"enabled": True}
                self.write(data)
                out = self.check(name="check_coo_perses")
                self.assertTrue(out.startswith(expected), out)

    def test_every_spoke_needs_a_klusterletaddonconfig(self):
        """Spokes do not have the local-cluster label at all. A failed read is not "missing" and not a pass.
        A cluster that is being deleted loses its own first, so it is left out."""
        mcs = [cluster("the-hub", {"local-cluster": "true"}), cluster("one", {"vendor": "OpenShift"}), cluster("two"),
               cluster("going", deleting=True)]
        listed = "get klusterletaddonconfig -A"
        unread = "ISSUE WARN KlusterletAddonConfig: could not read the ManagedClusters or their KlusterletAddonConfigs FIX"
        missing = "ISSUE WARN two: KlusterletAddonConfig missing (Policy addons won't deploy) FIX"
        for options, expected in (
                ({"mcs": mcs, "raw": {listed: "one\ntwo"}}, "PASS KlusterletAddonConfig: present on all spokes\n"),
                ({"mcs": mcs, "raw": {listed: [TIMEOUT, "one\ntwo"], "get managedcluster -l": [TIMEOUT]}},
                 "PASS KlusterletAddonConfig: present on all spokes\n"),
                ({"mcs": mcs, "raw": {listed: "one\ntwo-b"}}, missing),
                ({"mcs": mcs, "raw": {listed: {"error": "Error from server: synthetic failure"}}}, unread),
                ({"mcs": mcs, "raw": {listed: "one\ntwo"}, "fail": ["mc_list"]}, unread),
                ({"mcs": mcs[:1]}, "PASS KlusterletAddonConfig: no non-hub clusters\n"),
                ({"mcs": mcs[::3]}, "PASS KlusterletAddonConfig: no non-hub clusters\n")):
            with self.subTest(options=options):
                self.write(state(**options))
                out = self.check(name="check_klusterletaddonconfig")
                self.assertTrue(out.startswith(expected), out)
                self.assertEqual(len(out.splitlines()), 1, out)

    def test_thanos_query_reaches_the_last_rule_run(self):
        """The daily rules run every 15m: a plain instant query finds nothing between two runs."""
        curl = self.path / "curl"
        body = '{"status":"success","data":{"result":[%s]}}'
        curl.write_text("#!/bin/sh\ncase \"$FAKE_THANOS $*\" in\n  down*) exit 7 ;;\n  denied*) echo Forbidden ;;\n"
                        "  error*) echo '{\"status\":\"error\"}' ;;\n"
                        "  empty* | *'query=count(acm_rs:'*) echo '" + body % "" + "' ;;\n"
                        "  no-pod*acm_rs:pod:*) echo '" + body % "" + "' ;;\n"
                        "  late*acm_rs:workload:*) exit 7 ;;\n"
                        "  *) echo '" + body % '{"value":[0,"33"]}' + "' ;;\nesac\n")
        curl.chmod(0o755)
        route = {"get route rbac-query-proxy": "thanos.example.com", "whoami": "token"}
        failed = "ISSUE WARN RS data in Thanos: the namespace query failed FIX Check rbac-query-proxy"
        levels = "33 namespace series, 33 workload series, "
        data = state(raw=route)
        analytics = data["mco"]["spec"]["capabilities"]["platform"]["analytics"]
        for features, answer, expected in (
                (("workload", "pod"), "ok", f"PASS RS data in Thanos: {levels}33 pod series"),
                (("workload", "pod"), "no-pod", f"ISSUE WARN RS data in Thanos: {levels}0 pod series"),
                (("workload",), "no-pod", "PASS RS data in Thanos: 33 namespace series, 33 workload series"),
                ((), "empty", "ISSUE WARN RS data in Thanos: 0 namespace series"),
                (("workload", "pod"), "late", failed.replace("the namespace", "33 namespace series, the workload")),
                ((), "down", failed), ((), "denied", failed), ((), "error", failed)):
            for name in ("workload", "pod"):
                analytics[name + "RightSizingRecommendation"] = {"enabled": name in features}
            self.write(data)
            self.env["FAKE_THANOS"] = answer
            out = self.check(name="check_rs_thanos_data")
            self.assertTrue(out.startswith(expected), (features, answer, out))
        self.write(state(raw=route, enabled=False))
        self.assertIn("SKIP RS data in Thanos: namespace, workload and pod right-sizing are off", self.check(name="check_rs_thanos_data"))
        self.write(state(raw={**route, "get mco": FAILURE}))
        self.assertEqual("SKIP RS data in Thanos: could not read the MCO CR (skipped)\n", self.check(name="check_rs_thanos_data"))

    def test_unreadable_manifestworks_are_not_zero_rules(self):
        """A failed read must not pass as "no OpenShift cluster" or hide behind another cluster's rules."""
        ocp = {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])]}
        for mcs, mws in ((fleet()[1:2], {}), (fleet()[:2], ocp)):
            self.write(state(mcs=mcs, mws=mws, fail=["mw_list:aks-spoke"]))
            out = self.check()
            self.assertIn("ISSUE WARN RS resources (MCOA mode): could not read the ManifestWorks of aks-spoke", out)
            self.assertNotIn("PASS", out)

    def test_unreadable_managedclusters_are_an_issue(self):
        self.write(state(mcs=fleet()[1:], mws={}, fail=["mc_list"]))
        out = self.check()
        self.assertIn("ISSUE WARN RS resources (MCOA mode): could not read the ManagedClusters", out)
        self.assertNotIn("PASS", out)

    def test_override_and_rules_elsewhere_pass_with_the_override(self):
        """Rules on one cluster are a pass; an override on another is an issue beside it."""
        out = self.check()
        self.assertIn("PASS RS resources (MCOA mode): ConfigMaps present, 2 ManifestWork PrometheusRule(s)\n", out)
        self.assertIn(f"ISSUE WARN MCOA vendor override on ManagedCluster overridden: {OVERRIDE}=AKS", out)

    def test_override_is_listed_when_rs_is_off_or_mco_is_not_ready(self):
        """A leftover override changes what MCOA renders once RS is on, so it is listed anyway."""
        override = f"ISSUE WARN MCOA vendor override on ManagedCluster overridden: {OVERRIDE}=AKS {TRIGGER}=1766400000"
        self.write(state(enabled=False))
        out = self.check()
        self.assertIn("PASS RS: all features disabled", out)
        self.assertIn(override, out)
        self.assertIn("oc --context=hub patch managedcluster overridden --type=merge", out)
        self.assertEqual(out.count("ISSUE"), 1, out)
        out = self.check(mco_ready=False)
        self.assertIn("SKIP RS resources: MCO not Ready (skipped)", out)
        self.assertIn(override, out)
        # 2.17: MCOA mode only with the right-sizing-capable annotation.
        self.write(state(release="2.17.0", annotation="true", enabled=False))
        self.assertIn(override, self.check(release="2.17"))
        self.write(state(release="2.17.0", enabled=False))
        out = self.check(release="2.17")
        self.assertNotIn("ISSUE", out)
        self.assertFalse([c for c in json.loads(self.state_path.read_text())["calls"] if "managedcluster" in c])
        # A failed read is said, not taken as "no override".
        self.write(state(enabled=False, fail=["mc_list"]))
        self.assertIn("ISSUE WARN MCOA vendor overrides: could not read the ManagedClusters", self.check())

    def test_reads_no_more_after_a_failed_read(self):
        """On a sick hub each read can take ~94 s: the clusters after a failed one are named, not read."""
        mcs = fleet()[:1] + [cluster("ocp-2", {"vendor": "OpenShift"}), cluster("ocp-3", {"vendor": "OpenShift"})]
        self.write(state(mcs=mcs, fail=["mw_list:ocp-spoke"]))
        out = self.check()
        self.assertIn("ISSUE WARN RS resources (MCOA mode): could not read the ManifestWorks of ocp-spoke "
                      "(not read after that: ocp-2, ocp-3) FIX", out)
        self.assertNotIn("PASS", out)
        calls = json.loads(self.state_path.read_text())["calls"]
        self.assertEqual([c for c in calls if "get manifestwork" in c], ["--context=hub get manifestwork -n ocp-spoke "
                                                                         "-o json --request-timeout=20s"])


class MustGatherTests(Base):
    """rs-collect-must-gather: the ManagedCluster snapshot and the offline analysis."""

    @staticmethod
    def mco_yaml(annotation="", workload_pod=False):
        """The MCO CR of a bundle, with the namespace and VM features on, or all four."""
        lines = ["kind: MultiClusterObservability", "metadata:", "  name: observability"]
        if annotation:
            lines += ["  annotations:", f"    observability.open-cluster-management.io/right-sizing-capable: {annotation}"]
        lines += ["spec:", "  capabilities:", "    platform:", "      analytics:",
                  "        namespaceRightSizingRecommendation:", "          enabled: true",
                  "        virtualizationRightSizingRecommendation:", "          enabled: true"]
        if workload_pod:
            lines += ["        workloadRightSizingRecommendation:", "          enabled: true",
                      "        podRightSizingRecommendation:", "          enabled: true"]
        return "\n".join(lines) + "\n"

    def bundle(self, mcs, mws, annotation="", managedclusters=True):
        root = self.path / "bundle"
        resources = root / "hub/resources"
        manifests = root / "hub/manifests"
        resources.mkdir(parents=True)
        manifests.mkdir(parents=True)
        (resources / "mco-cr.yaml").write_text(self.mco_yaml(annotation))
        if managedclusters:
            (resources / "managedclusters.json").write_text(json.dumps({"items": mcs}))
        for ns, works in mws.items():
            for work in works:
                (manifests / f"{ns}_{work['metadata']['name']}.json").write_text(json.dumps(work))
        return root

    def collect(self, *args):
        """A bundle collected from the fake hub, with the MCO CR the fake cannot print as YAML."""
        root = self.path / "collected"
        result = self.run_tool("bin/rs-collect-must-gather", "--skip-spoke", "--release", "5.1",
                               "--output-dir", str(root), *args)
        out = ANSI.sub("", result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0, out)
        (root / "hub/resources/mco-cr.yaml").write_text(self.mco_yaml())
        return root, out

    def analyze(self, root, release=None, **env):
        flag = ["--release", release] if release else []
        result = self.run_tool("bin/rs-collect-must-gather", "analyze", *flag, str(root), **env)
        out = ANSI.sub("", result.stdout + result.stderr)
        self.assertIn("Analysis complete", out)
        return out

    def test_analyze_takes_the_release_of_the_bundle(self):
        """By the rules of 2.17 a bundle from 5.0 looked like MCO mode with everything missing. A bundle from before
        the release was in it still names its mode. Without that, the checks for one mode only are left out."""
        root = self.bundle(fleet()[:1], {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])]})
        for summary, release, env, mode, said in (
                ("ACM release: 5.0 (MCH 5.0.2)", None, {}, "MCOA (", "[INFO] ACM release 5.0, from SUMMARY.txt of the bundle"),
                ("ACM release: 2.17", None, {}, "MCO (", "[INFO] ACM release 2.17, from SUMMARY.txt of the bundle"),
                ("ACM release: 5.0 (MCH 5.0.2)", "2.17", {}, "MCO (", ""),
                ("ACM release: 5.0 (MCH 5.0.2)", None, {"RS_RELEASE": "2.17"}, "MCO (", ""),
                *((text, None, {}, mode, "[WARN] The bundle does not name its ACM release — set it with --release") for text, mode in (
                    ("ACM release: unknown\nRight-sizing mode: UNKNOWN (MCO CR annotation: )", "not known"),
                    ("ACM release: 9.9", "not known"), ("ACM release: ", "not known"), (None, "not known"),
                    ("Right-sizing mode: MCOA (MCO CR annotation: )", "MCOA ("), ("Right-sizing mode: MCO (MCO CR annotation: )", "MCO (")))):
            with self.subTest(summary=summary, release=release, env=env):
                (root / "SUMMARY.txt").unlink(missing_ok=True)
                if summary is not None:
                    (root / "SUMMARY.txt").write_text(f"Hub context: hub\n{summary}\nACM release: other\nRight-sizing mode: other\n")
                out = self.analyze(root, release, **env)
                self.assertIn(f"\n  Mode: {mode}", out)
                self.assertIn(said, out)
                self.assertEqual(bool(re.search("from SUMMARY.txt|does not name", out)), bool(said), out)
                self.assertEqual("ManifestWorks with RS PrometheusRules: 1/1" in out, mode == "MCOA (", out)
                self.assertEqual("ManifestWork(s) with RS PrometheusRules in MCO mode" in out, mode == "MCO (", out)
                warnings = len(re.findall(r"(?m)^\[WARN\] (?!Analysis complete)", out))
                self.assertIn(f"{warnings} warning(s)", out)   # the missing release counts, too

    def test_a_failed_collection_is_not_a_clean_result(self):
        """Also with right-sizing off, where the bundle used to end with "no issues found"."""
        root = self.bundle(fleet()[:1], {"ocp-spoke": [manifestwork("ocp-spoke", [])]})
        (root / "spoke").mkdir()
        (root / "hub/logs").mkdir()
        files = {"hub/resources/pods-acm.txt": ("MCO operator pod", "multicluster-observability-operator-1 1/1 Running 0 1d"),
                 "hub/resources/pods-obs.txt": ("MCOA addon manager pod", "multicluster-observability-addon-manager-1 1/1 Running 0 1d"),
                 "hub/resources/events-obs.txt": ("Events", "1m Normal Started pod/one"),
                 "hub/logs/mco-operator.log": ("MCO operator log", "started"),
                 "hub/logs/mcoa-addon-manager.log": ("MCOA addon manager log", "started"),
                 "spoke/work-agent.log": ("Spoke work agent log", "started"),
                 "spoke/prometheusrules-list.txt": ("PrometheusRules on the spoke", "one 1d")}
        cr = root / "hub/resources/mco-cr.yaml"
        cr.write_text(self.mco_yaml().replace("enabled: true", "enabled: false"))
        adc = root / "hub/resources/addondeploymentconfig.yaml"
        adc.write_text("kind: AddOnDeploymentConfig\n")

        def write(answer=None, only=None):
            for name, (_, healthy) in files.items():
                broken = answer is not None and only in (None, name)
                (root / name).write_text("# Command: fixture\n\n" + (f"{answer['error']}\n(command failed)\n" if broken else healthy + "\n"))

        write()
        out = self.analyze(root, "5.1")
        self.assertIn("[OK] Analysis complete: no issues found", out)
        write(FAILURE)
        out = self.analyze(root, "5.1")
        for name, (what, _) in files.items():
            self.assertIn(f"[WARN] {what}: not checked, its collection failed (see {name})", out)
        self.assertIn(f"[WARN] Analysis complete: 0 finding(s), {len(files)} warning(s)", out)
        # One gap is enough.
        write(FAILURE, only="hub/resources/pods-acm.txt")
        self.assertIn("[WARN] Analysis complete: 0 finding(s), 1 warning(s)", self.analyze(root, "5.1"))
        # A log can hold these words. Only the last line of a file says that its command failed.
        write()
        (root / "hub/logs/mco-operator.log").write_text('error in rs-controller (command failed)\n(command failed) again\nstarted\n')
        out = self.analyze(root, "5.1")
        self.assertNotIn("not checked", out)
        self.assertIn("MCO operator: 1 right-sizing related error(s)", out)
        # MCO mode has no MCOA, so no log of it.
        write(FAILURE, only="hub/logs/mcoa-addon-manager.log")
        self.assertNotIn("not checked", self.analyze(root, "2.17"))

    def test_policies_that_could_not_be_read(self):
        """Not missing in MCO mode, and not "no stale ones" in MCOA mode. No Policy type on the hub is an answer: there are none."""
        root = self.bundle(fleet()[:1], {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])]})
        for release, answer, wanted, other in (
                ("2.17", FAILURE, "[WARN] Policies: not checked, its collection failed (see hub/resources/policies.yaml)", "rules-policy"),
                ("5.1", FAILURE, "[WARN] Stale RS Policies: not checked, its collection failed (see hub/resources/policies.yaml)", "rules-policy"),
                ("2.17", NO_TYPE, "rs-prom-rules-policy", "Policies: not checked"),
                ("5.1", NO_TYPE, "ManifestWorks with RS PrometheusRules: 1/1", "Policies: not checked")):
            with self.subTest(release=release, answer=answer):
                (root / "hub/resources/policies.yaml").write_text(f"{answer['error']}\n(command failed)\n")
                out = self.analyze(root, release)
                self.assertIn(wanted, out)
                self.assertNotIn(other, out)

    def test_a_configmap_that_could_not_be_read_is_not_a_missing_one(self):
        root = self.bundle(fleet()[:1], {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES)]})
        (root / "hub/resources/mco-cr.yaml").write_text(self.mco_yaml(workload_pod=True))
        gone = {"error": 'Error from server (NotFound): configmaps "fixture" not found'}
        for (level, name), answer in zip((("namespace", "rs-namespace-config"), ("virtualization", "rs-virt-config"),
                                          ("workload", "rs-workload-config"), ("pod", "rs-pod-config")), ("", FAILURE, gone, None)):
            path = root / f"hub/resources/configmap-{name}.yaml"
            if answer is not None:
                path.write_text(f"{answer['error']}\n(command failed)\n" if answer else "kind: ConfigMap\n")
            wanted = (f"[OK] {name}: exists" if answer == "" else
                      f"[WARN] {name}: not checked, its collection failed (see hub/resources/configmap-{name}.yaml)" if answer is FAILURE else
                      f"[ERROR] {name}: missing ({level} RS is enabled)")
            self.assertIn(wanted, self.analyze(root, "5.1"))

    def test_an_mco_cr_that_is_not_in_the_bundle(self):
        """Not there on the hub is an answer. Not read is none: then no feature counts as off, and on 2.17 there is no mode."""
        root = self.bundle(fleet()[:1], {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])]})
        cr = root / "hub/resources/mco-cr.yaml"
        gone = "MCO CR: not found on the hub, so right-sizing cannot run"
        unread = "MCO CR: not collected (see hub/resources/mco-cr.yaml), so what depends on the right-sizing features is not checked"
        for text, wanted in ((FAILURE["error"], unread), (None, unread), (NO_TYPE["error"], gone),
                             ('Error from server (NotFound): multiclusterobservabilities "observability" not found', gone)):
            for release in ("2.17", "5.1"):
                with self.subTest(text=text, release=release):
                    cr.unlink(missing_ok=True)
                    if text is not None:
                        cr.write_text(f"# Command: oc get mco observability -o yaml\n\n{text}\n(command failed)\n")
                    out = self.analyze(root, release)
                    self.assertIn("[ERROR] " + wanted, out)
                    self.assertIn("RS: namespace=unknown, virtualization=unknown, workload=unknown, pod=unknown", out)
                    self.assertEqual("Mode: MCOA" in out, release == "5.1", out)
                    self.assertNotRegex(out, "Mode: MCO |ADC mismatch|feature is disabled|no issues found")

    def test_summary_names_no_mode_it_does_not_know(self):
        for release, answer, mode in (("2.17", FAILURE, "UNKNOWN"), ("5.1", FAILURE, "MCOA"), ("2.16", FAILURE, "MCO"),
                                      ("2.17", self.mco_yaml(), "MCO"), ("2.17", self.mco_yaml("true"), "MCOA")):
            with self.subTest(release=release, answer=answer):
                self.write(state(mcs=[], raw={"get mco observability -o yaml": answer}))
                root = self.path / "collected"
                shutil.rmtree(root, ignore_errors=True)
                result = self.run_tool("bin/rs-collect-must-gather", "--skip-spoke", "--release", release, "--output-dir", str(root))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"\nRight-sizing mode: {mode} (", (root / "SUMMARY.txt").read_text())

    def test_a_cluster_being_deleted_is_named_not_checked(self):
        """Not in the list of clusters without rules, not as a stale work agent and not as the spoke of the bundle."""
        going = manifestwork("going", [])
        going["metadata"]["generation"] = 7
        self.write(state(mcs=fleet()[:1] + [cluster("going", {"vendor": "OpenShift"}, deleting=True)],
                         mws={"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])], "going": [going]}))
        root, _ = self.collect()
        (root / "spoke/prometheusrules-list.txt").write_text("unrelated-rules 1d\n")
        for spoke, checked in (("going", False), ("ocp-spoke", True)):
            summary = (root / "SUMMARY.txt").read_text()
            (root / "SUMMARY.txt").write_text(re.sub("(?m)^Spoke ManagedCluster: .*\n", "", summary) + f"Spoke ManagedCluster: {spoke}\n")
            out = self.analyze(root)
            self.assertIn("Not checked, being deleted: going", out)
            self.assertNotRegex(out, "OpenShift clusters without|generation=7")
            self.assertEqual("PrometheusRules on spoke going: not checked, it is being deleted" in out, not checked, out)
            self.assertEqual("PrometheusRule on spoke:" in out, checked, out)

    def test_collects_the_operator_for_the_dashboards_from_both_namespaces(self):
        first, second = (f"get csv -n {ns}" for ns in COO_NAMESPACES)
        title = "--- # oc {} --no-headers\n{}\n"
        for raw, wanted in (({second: COO}, title.format(first, "") + title.format(second, COO)),
                            ({first: FAILURE, second: COO},
                             title.format(first, FAILURE["error"]) + title.format(second, COO) + "(command failed)\n")):
            with self.subTest(raw=raw):
                self.write(state(raw=raw))
                root, _ = self.collect()
                self.assertTrue((root / "hub/resources/coo-csv.txt").read_text().endswith(wanted))
                shutil.rmtree(root)

    def test_summary_names_the_release(self):
        """analyze takes it from there. When the hub does not say, it is not known, and not 2.17."""
        for raw, args, release, mode in (({}, (), "5.0 (MCH 5.1.0)", "MCOA"), ({}, ("--release", "2.17"), "2.17", "MCO"),
                                         ({"get mch": FAILURE}, (), "unknown", "UNKNOWN")):
            with self.subTest(release=release):
                self.write(state(raw={"get mco observability -o yaml": self.mco_yaml(), **raw}))
                root = self.path / "collected"
                shutil.rmtree(root, ignore_errors=True)
                result = self.run_tool("bin/rs-collect-must-gather", "--skip-spoke", "--output-dir", str(root), *args)
                out = ANSI.sub("", result.stdout + result.stderr)
                self.assertEqual(result.returncode, 0, out)
                self.assertRegex((root / "SUMMARY.txt").read_text(),
                                 rf"(?m)^ACM release: {re.escape(release)}\n\nRight-sizing mode: {mode} \(")
                self.assertEqual("Collecting without the ACM release: analyze will need --release" in out, release == "unknown", out)

    def test_collects_the_policies_from_the_namespace_of_their_feature(self):
        """By their full type: Kyverno has a Policy, too. A failed read is said, also when the other namespace worked."""
        kinds = {"policies": "policy.policy", "placements": "placement.cluster",
                 "placementdecisions": "placementdecision.cluster", "placementbindings": "placementbinding.policy"}
        for shared, end in (("kind: List", "kind: List\n"), (FAILURE, FAILURE["error"] + "\n(command failed)\n")):
            raw = {f"get {kind}.open-cluster-management.io -n {ns}": answer for kind in kinds.values()
                   for ns, answer in ((GLOBAL_SET, shared), ("my-ns", f"kind: {kind}"), ("my-vms", f"vms: {kind}"))}
            self.write(bound(state(release="2.17.0", raw=raw), namespace="my-ns", virtualization="my-vms"))
            root, _ = self.collect()
            for name, kind in kinds.items():
                with self.subTest(name=name, end=end):
                    text = (root / f"hub/resources/{name}.yaml").read_text()
                    head = f"--- # oc get {kind}.open-cluster-management.io -n {{}} -o yaml\n"
                    self.assertTrue(text.endswith(head.format("my-ns") + f"kind: {kind}\n" + head.format("my-vms") + f"vms: {kind}\n" +
                                                  head.format(GLOBAL_SET) + end), text)
            shutil.rmtree(root)

    def test_policies_in_a_namespace_that_is_not_known(self):
        """The MCO CR names it. When it could not be read, the rest is collected, and no Policy is called missing."""
        self.write(bound(state(release="2.17.0", raw={"get mco observability -o json": FAILURE}), virtualization="my-ns"))
        root, _ = self.collect()
        for name, failed in (("policies.yaml", True), ("placements.yaml", True), ("placementdecisions.yaml", True),
                             ("placementbindings.yaml", True), ("managedclusteraddons.txt", False), ("coo-csv.txt", False)):
            text = (root / f"hub/resources/{name}").read_text()
            self.assertEqual(text.endswith("# The MCO CR could not be read: what is in a namespaceBinding is not here\n(command failed)\n"),
                             failed, text)
        out = self.analyze(root, "2.17")
        self.assertIn("[WARN] Policies: not checked, its collection failed (see hub/resources/policies.yaml)", out)
        self.assertNotIn("rules-policy", out)

    def test_manifestworks_that_were_not_collected_in_mco_mode(self):
        """They are where stale MCOA resources would show."""
        root = self.bundle(fleet()[:1], {"ocp-spoke": [manifestwork("ocp-spoke", [])]})
        self.assertNotIn("Stale MCOA resources", self.analyze(root, "2.17"))
        (root / "hub/manifests/ocp-spoke.not-collected").write_text("Could not list the ManifestWorks of ocp-spoke\n")
        self.assertIn("[WARN] Stale MCOA resources of some clusters: not checked, its collection failed "
                      "(see hub/manifests/*.not-collected)", self.analyze(root, "2.17"))
        (root / "hub/manifests/ocp-spoke.not-collected").unlink()
        fleet_file = root / "hub/resources/managedclusters.json"
        Path(f"{fleet_file}.stderr").write_text("a warning of the client\n")
        self.assertNotIn("Stale MCOA resources", self.analyze(root, "2.17"))
        fleet_file.unlink()
        self.assertIn("[WARN] Stale MCOA resources: not checked, its collection failed "
                      "(see hub/resources/managedclusters.json.stderr)", self.analyze(root, "2.17"))

    def test_a_spoke_without_the_prometheusrule_type(self):
        """Every OpenShift cluster has the type, so a spoke of unknown vendor without it is not one."""
        root = self.bundle(fleet(), {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])]})
        (root / "spoke").mkdir()
        (root / "spoke/prometheusrules-list.txt").write_text(f"{NO_TYPE['error']}\n(command failed)\n")
        for context, release, wanted in (("elsewhere", "5.1", r"\[INFO\].*none \(non-OpenShift: MCOA renders none\)$"),
                                         ("ocp-spoke", "5.1", r"\[ERROR\].*missing"), ("elsewhere", "2.17", r"\[ERROR\].*missing")):
            with self.subTest(context=context, release=release):
                (root / "SUMMARY.txt").write_text(f"Hub context: hub\nSpoke context: {context}\n")
                rows = [row for row in self.analyze(root, release).splitlines() if "PrometheusRule on spoke:" in row]
                self.assertEqual(len(rows), 2)
                for row in rows:
                    self.assertRegex(row, wanted)

    def test_a_spoke_context_that_does_not_work(self):
        """The bundle says so, and analyze does not call it clean."""
        self.write(state(raw={"config use-context dead-spoke": {"error": "error: no context exists with the name: \"dead-spoke\""}}))
        root = self.path / "collected"
        result = self.run_tool("bin/rs-collect-must-gather", "--spoke", "dead-spoke", "--output-dir", str(root))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((root / "spoke/prometheusrules-list.txt").read_text(),
                         "Could not use the kube context dead-spoke\n(command failed)\n")
        self.assertIn("[WARN] PrometheusRules on the spoke: not checked, its collection failed "
                      "(see spoke/prometheusrules-list.txt)", self.analyze(root))

    def test_a_feature_this_release_does_not_have(self):
        """Its missing profile snapshot is no gap, also when the bundle names the mode only."""
        root = self.bundle(fleet()[:1], {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])]})
        (root / "SUMMARY.txt").write_text("Right-sizing mode: MCOA (MCO CR annotation: )\n")
        for release in ("5.0", None):
            self.assertIn("[INFO] rs-pod-config is not part of this ACM release; no profile snapshot expected",
                          self.analyze(root, release))

    def test_non_openshift_only_bundle_is_not_a_finding(self):
        root = self.bundle(fleet()[1:], {"aks-spoke": [manifestwork("aks-spoke", [])],
                                         "overridden": [manifestwork("overridden", [])]})
        out = self.analyze(root, "5.1")
        self.assertIn("no ManagedCluster is OpenShift (MCOA renders none)", out)
        self.assertNotIn("No ManifestWorks contain RS PrometheusRules (RS enabled", out)
        self.assertIn(f"overridden: {OVERRIDE}=AKS {TRIGGER}=1766400000", out)
        self.assertIn("lift: oc patch managedcluster overridden", out)
        self.assertIn(NOTE, out)

    def test_lift_command_names_no_hub_context(self):
        """The analyst's hub context need not be the hub the bundle came from."""
        root = self.bundle(fleet(), {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])]})
        out = self.analyze(root, "5.1", HUB_CONTEXT="analyst-hub")
        self.assertNotIn("analyst-hub", out)
        hint = shlex.split(line(out, "lift: ").split("lift: ", 1)[1])
        self.assertEqual(hint[:5], ["oc", "patch", "managedcluster", "overridden", "--type=merge"])
        self.assertEqual(json.loads(hint[hint.index("-p") + 1]),
                         {"metadata": {"annotations": {OVERRIDE: None}, "labels": {TRIGGER: None}}})
        self.assertIn("Run the lift commands against the hub this bundle came from", out)

    def test_manifestconfigs_alone_are_not_rendered_rules(self):
        """The old grep counted every MCOA ManifestWork: manifestConfigs names every rule."""
        root = self.bundle(fleet()[:1], {"ocp-spoke": [manifestwork("ocp-spoke", [])]})
        out = self.analyze(root, "5.0")
        self.assertIn("No ManifestWorks contain RS PrometheusRules (RS enabled but not deployed)", out)
        self.assertIn("MCOA vendor overrides: none", out)

    def test_openshift_cluster_without_rules_is_reported(self):
        """Also when it has no ManifestWork at all, and when another cluster has rules."""
        aks = {"aks-spoke": [manifestwork("aks-spoke", [])]}
        out = self.analyze(self.bundle(fleet()[:2], aks), "5.1")
        self.assertIn("No ManifestWorks contain RS PrometheusRules (RS enabled but not deployed)", out)
        os.rename(self.path / "bundle", self.path / "none")
        mcs = fleet()[:2] + [cluster(n, {"vendor": "OpenShift"}) for n in ("ocp-2", "ocp-3")]
        out = self.analyze(self.bundle(mcs, dict(aks, **{"ocp-2": [manifestwork("ocp-2", RS_RULES[:2])]})), "5.1")
        self.assertRegex(out, r"WARN.*OpenShift clusters without RS PrometheusRules in the bundle: ocp-spoke ocp-3 \(")
        self.assertIn("ManifestWorks with RS PrometheusRules: 1/2", out)

    def test_unreadable_snapshots_are_loud_once(self):
        root = self.bundle(fleet()[:1], {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])]})
        work = next((root / "hub/manifests").glob("*.json"))
        clusters = root / "hub/resources/managedclusters.json"
        work.write_text(work.read_text()[:200])
        out = self.analyze(root, "5.1")
        self.assertRegex(out, r"WARN.*1 ManifestWork snapshot\(s\) are not readable JSON")
        self.assertNotIn("No ManifestWorks contain", out)
        self.assertNotIn("OpenShift clusters without", out)
        clusters.write_text(clusters.read_text()[:200])
        self.assertRegex(self.analyze(root, "5.1"), r"WARN.*not checked: hub/resources/managedclusters\.json is not readable JSON")
        clusters.unlink()
        Path(f"{clusters}.stderr").write_text("Error from server\n")
        self.assertRegex(self.analyze(root, "5.1"), r"WARN.*not checked: the ManagedClusters could not be collected, see .*\.stderr")

    def test_mco_mode_has_no_false_stale_warning(self):
        root = self.bundle(fleet()[:1], {"ocp-spoke": [manifestwork("ocp-spoke", [])]})
        out = self.analyze(root, "2.17")
        self.assertNotIn("stale MCOA resources", out)
        root2 = self.path / "bundle2"
        os.rename(root, root2)
        stale = self.bundle(fleet()[:1], {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:1])]})
        self.assertIn("Found 1 ManifestWork(s) with RS PrometheusRules in MCO mode", self.analyze(stale, "2.17"))

    def test_old_bundle_without_managedclusters(self):
        root = self.bundle(fleet()[1:2], {"aks-spoke": [manifestwork("aks-spoke", [])]}, managedclusters=False)
        out = self.analyze(root, "5.0")
        self.assertIn("No ManifestWorks contain RS PrometheusRules (RS enabled but not deployed)", out)
        self.assertRegex(out, r"INFO.*not checked: the bundle has no hub/resources/managedclusters\.json")

    def test_rules_of_a_cluster_of_unknown_vendor_are_not_flagged(self):
        """Without the ManagedClusters no vendor is known: rules are not "rendered for a non-OpenShift cluster"."""
        root = self.bundle(fleet()[:1], {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])]}, managedclusters=False)
        out = self.analyze(root, "5.1")
        self.assertIn("ManifestWorks with RS PrometheusRules: 1/1", out)
        self.assertNotIn("Non-OpenShift clusters with RS PrometheusRules", out)

    def test_not_collected_cluster_is_not_one_without_rules(self):
        """A failed ManifestWork list or read leaves a marker: the count is incomplete, not zero."""
        read = f"get manifestwork.work.open-cluster-management.io/{MW_NAME} -n ocp-spoke"
        aks = {"aks-spoke": [manifestwork("aks-spoke", [])]}
        for knob, what in (({"fail": ["mw_list:ocp-spoke"]}, "Could not list the ManifestWorks of ocp-spoke"),
                           ({"raw": {read: {"error": "Error from server: FIXTURE read failure"}}},
                            f"Could not collect ManifestWork ocp-spoke/{MW_NAME}")):
            with self.subTest(knob=knob):
                works = dict(aks, **{"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])]})
                self.write(state(mcs=fleet()[:2], mws=works, **knob))
                root, collected = self.collect()
                self.assertIn(f"{what}, see hub/manifests/ocp-spoke.not-collected", collected)
                marker = (root / "hub/manifests/ocp-spoke.not-collected").read_text()
                self.assertTrue(marker.startswith(what + "\n"), marker)
                self.assertRegex(marker, r"\n    Error from server: (synthetic|FIXTURE read) failure\n")
                self.assertFalse(list((root / "hub/manifests").glob("ocp-spoke_*.json")))
                self.assertFalse(list((root / "hub/manifests").glob(".*")))   # no scratch file left
                out = self.analyze(root, "5.1")
                self.assertRegex(out, r"WARN.*ManifestWorks not collected for: ocp-spoke \(see hub/manifests/"
                                      r"ocp-spoke\.not-collected\); RS PrometheusRule count is incomplete")
                self.assertNotIn("OpenShift clusters without", out)
                self.assertNotIn("No ManifestWorks", out)
                self.assertNotRegex(out, r"ERROR.*ManifestWork")
                shutil.rmtree(root)

    def test_failed_managedcluster_snapshot_is_not_an_idle_mcoa(self):
        """Without the ManagedClusters no ManifestWork can be listed: that says nothing about MCOA."""
        self.write(state(fail=["mc_json"]))
        root, _ = self.collect()
        out = self.analyze(root, "5.1")
        self.assertRegex(out, r"WARN.*ManifestWorks not collected: the ManagedCluster list failed, "
                              r"see hub/resources/managedclusters\.json\.stderr")
        self.assertNotIn("MCOA may not be reconciling", out)
        # An old bundle with neither file keeps the error.
        (root / "hub/resources/managedclusters.json.stderr").unlink()
        self.assertRegex(self.analyze(root, "5.1"), r"ERROR.*No ManifestWorks collected \(MCOA may not be reconciling\)")

    def test_spoke_rules_follow_the_vendor_of_the_spoke(self):
        """The spoke is matched by the `Spoke ManagedCluster:` line in SUMMARY.txt, else by its kube context;
        MCOA renders no rules for a non-OpenShift spoke."""
        root = self.bundle(fleet(), {"ocp-spoke": [manifestwork("ocp-spoke", RS_RULES[:2])],
                                     "overridden": [manifestwork("overridden", [])]})
        (root / "spoke").mkdir()
        (root / "spoke/prometheusrules-list.txt").write_text("NAME AGE\nunrelated-rules 1d\n")

        def spoke_lines(context, release="5.1", name=""):
            summary = root / "SUMMARY.txt"
            summary.unlink(missing_ok=True)
            if context:
                summary.write_text(f"Hub context: hub\nSpoke context: {context}\n" +
                                   (f"Spoke ManagedCluster: {name}\n" if name else ""))
            return [row for row in self.analyze(root, release).splitlines() if "PrometheusRule on spoke:" in row]

        # The collected name wins: the context name means nothing on another machine.
        for args, name in ((("overridden",), ""), (("elsewhere",), "overridden"), (("ocp-spoke",), "overridden")):
            rows = spoke_lines(*args, name=name)
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertIn("[INFO]", row)
                self.assertIn("none (non-OpenShift: MCOA renders none)", row)
        # An OpenShift spoke, a context that maps to no ManagedCluster, a bundle
        # without SUMMARY.txt and MCO mode all keep the errors.
        for args in (("ocp-spoke",), ("elsewhere",), ("",), ("overridden", "2.17")):
            rows = spoke_lines(*args)
            self.assertEqual(len(rows), 2, args)
            for row in rows:
                self.assertRegex(row, r"\[ERROR\].*missing", args)
        # Rules that are there: right on OpenShift, not on another vendor.
        (root / "spoke/prometheusrules-list.txt").write_text("".join(f"{rule} 1d\n" for rule in RS_RULES[:2]))
        for name, wanted in (("ocp-spoke", r"\[OK\].*exists$"), ("overridden", r"\[WARN\].*MCOA should render none")):
            rows = spoke_lines(name)
            self.assertEqual(len(rows), 2, name)
            for row in rows:
                self.assertRegex(row, wanted)
        # The workload and pod features follow the same rule.
        (root / "hub/resources/mco-cr.yaml").write_text(self.mco_yaml(workload_pod=True))
        for name, wanted in (("ocp-spoke", r"\[ERROR\].*missing"),
                             ("overridden", r"\[INFO\].*none \(non-OpenShift: MCOA renders none\)")):
            rows = spoke_lines(name)
            self.assertEqual(len(rows), 4, name)
            for row in rows[2:]:
                self.assertRegex(row, wanted)
        (root / "spoke/prometheusrules-list.txt").write_text("".join(f"{rule} 1d\n" for rule in RS_RULES))
        for name, wanted in (("ocp-spoke", r"\[OK\].*exists$"), ("overridden", r"\[WARN\].*MCOA should render none")):
            rows = spoke_lines(name)
            self.assertEqual(len(rows), 4, name)
            for row in rows:
                self.assertRegex(row, wanted)

    def test_rules_on_a_non_openshift_cluster_are_flagged(self):
        works = {n: [manifestwork(n, RS_RULES[:2])] for n in ("ocp-spoke", "aks-spoke", "eks-spoke")}
        out = self.analyze(self.bundle(fleet()[:2] + [cluster("eks-spoke", {"vendor": "EKS"})], works), "5.1")
        self.assertRegex(out, r"WARN.*Non-OpenShift clusters with RS PrometheusRules in the bundle: aks-spoke eks-spoke \(")

    def test_collect_names_the_managedcluster_of_the_spoke(self):
        rule = "NAME AGE\nacm-rs-namespace-prometheus-rules 1d"
        self.write(state(raw={"my-ctx: get klusterlet klusterlet -o jsonpath": "aks-spoke", "my-ctx: get prometheusrule": rule}))
        root = self.path / "collected"
        result = self.run_tool("bin/rs-collect-must-gather", "--spoke", "my-ctx", "--release", "5.1", "--output-dir", str(root))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Spoke context: my-ctx\nSpoke ManagedCluster: aks-spoke\n", (root / "SUMMARY.txt").read_text())
        self.assertIn(rule, (root / "spoke/prometheusrules-list.txt").read_text())

    def test_failed_klusterlet_read_is_said(self):
        """No name in SUMMARY.txt, so analyze falls back to the kube context; the console says so."""
        error = {"error": 'error: the server doesn\'t have a resource type "klusterlet"'}
        self.write(state(raw={"my-ctx: get klusterlet klusterlet": error}))
        root = self.path / "collected"
        result = self.run_tool("bin/rs-collect-must-gather", "--spoke", "my-ctx", "--release", "5.1", "--output-dir", str(root))
        out = ANSI.sub("", result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0, out)
        self.assertRegex(out, r"WARN.*Could not read the ManagedCluster name from the klusterlet on my-ctx")
        summary = (root / "SUMMARY.txt").read_text()
        self.assertIn("Spoke context: my-ctx\n", summary)
        self.assertNotRegex(summary, r"(?m)^Spoke ManagedCluster: ")

    def test_collected_manifestwork_has_no_secret_values(self):
        """MCOA ships credentials in its ManifestWorks; the bundle keeps the key names only. It copies the
        annotations of the source Secret too, and a last-applied one holds the values once more."""
        work = manifestwork("ocp-spoke", RS_RULES[:2])
        rendered = json.loads(json.dumps(work["spec"]["workload"]["manifests"]))
        applied = json.dumps({"apiVersion": "v1", "kind": "Secret", "stringData": {"token": "FIXTURE-APPLIED"}})
        secrets = [
            {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "data-only"},
             "data": {"tls.crt": "FIXTURE-CRT", "tls.key": "FIXTURE-KEY"}},
            {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "string-data-only"},
             "stringData": {"note": "FIXTURE-NOTE"}},
            {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "bare"}, "type": "Opaque"},
            {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "applied", "annotations": {
                "kubectl.kubernetes.io/last-applied-configuration": applied, "fixture.example/kept": "yes"}},
             "data": {"token": "FIXTURE-TOKEN"}, "stringData": {"user": "FIXTURE-USER"}},
        ]
        work["spec"]["workload"]["manifests"] += json.loads(json.dumps(secrets))
        self.write(state(mcs=fleet()[:1], mws={"ocp-spoke": [work]}))
        root = self.path / "collected"
        result = self.run_tool("bin/rs-collect-must-gather", "--skip-spoke", "--release", "5.1",
                               "--output-dir", str(root))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        snapshot = root / "hub/manifests" / f"ocp-spoke_{work['metadata']['name']}.json"
        self.assertTrue(snapshot.is_file())
        manifests = json.loads(snapshot.read_text())["spec"]["workload"]["manifests"]
        self.assertEqual(manifests[:len(rendered)], rendered)
        got = {m["metadata"]["name"]: m for m in manifests[len(rendered):]}
        self.assertEqual(list(got), ["data-only", "string-data-only", "bare", "applied"])
        self.assertEqual(got["data-only"]["data"], {"tls.crt": "REDACTED", "tls.key": "REDACTED"})
        self.assertEqual(got["string-data-only"]["stringData"], {"note": "REDACTED"})
        self.assertEqual(got["bare"], secrets[2])
        self.assertEqual(got["applied"]["data"], {"token": "REDACTED"})
        self.assertEqual(got["applied"]["stringData"], {"user": "REDACTED"})
        self.assertEqual(got["applied"]["metadata"]["annotations"], {"fixture.example/kept": "yes"})
        for path in root.rglob("*"):
            if path.is_file():
                self.assertNotRegex(path.read_text(errors="replace"), "FIXTURE-", str(path))
        self.assertRegex((root / "SUMMARY.txt").read_text(), r"(?m)^ACM release: 5\.1$")

    def test_collect_saves_vendors_and_overrides(self):
        """A ManifestWork list that fails is named and does not stop the collection."""
        self.write(state(fail=["mw_list:aks-spoke"]))
        root = self.path / "collected"
        result = self.run_tool("bin/rs-collect-must-gather", "--skip-spoke", "--release", "5.1", "--output-dir", str(root))
        out = ANSI.sub("", result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("Could not list the ManifestWorks of aks-spoke", out)
        self.assertTrue(list((root / "hub/manifests").glob("overridden_*.json")))
        self.assertEqual(len(json.loads((root / "hub/resources/managedclusters.json").read_text())["items"]), 3)
        summary = (root / "SUMMARY.txt").read_text()
        self.assertIn("Right-sizing mode: MCOA", summary)
        self.assertIn(f"overridden: {OVERRIDE}=AKS {TRIGGER}=1766400000", summary)

    def test_collect_retries_a_transient_error(self):
        self.write(state(raw={"get managedcluster -o json": [TIMEOUT], "get manifestwork -n ocp-spoke -o name": [TIMEOUT]}))
        root = self.path / "collected"
        result = self.run_tool("bin/rs-collect-must-gather", "--skip-spoke", "--release", "5.1", "--output-dir", str(root))
        self.assertNotIn("Could not", ANSI.sub("", result.stdout + result.stderr))
        self.assertEqual(len(json.loads((root / "hub/resources/managedclusters.json").read_text())["items"]), 3)
        self.assertEqual(len(list((root / "hub/manifests").glob("ocp-spoke_*.json"))), 1)

    def test_collect_without_the_managedclusters_is_loud(self):
        self.write(state(fail=["mc_json"]))
        root = self.path / "collected"
        result = self.run_tool("bin/rs-collect-must-gather", "--skip-spoke", "--release", "5.1", "--output-dir", str(root))
        out = ANSI.sub("", result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("Could not collect ManagedClusters, so no ManifestWorks either", out)
        self.assertIn("MCOA vendor overrides: unknown (the ManagedClusters could not be collected, see", (root / "SUMMARY.txt").read_text())
        self.assertIn("synthetic", (root / "hub/resources/managedclusters.json.stderr").read_text())

    def test_managedcluster_snapshot_drops_client_config_and_urls(self):
        claims = [{"name": "id.openshift.io", "value": "fixture-id"},
                  {"name": "infrastructure.openshift.io", "value": '{"infraName":"fixture-abcde"}'},
                  {"name": "apiserverurl.openshift.io", "value": "https://api.fixture.invalid:6443"},
                  {"name": "consoleurl.cluster.open-cluster-management.io", "value": "https://console.fixture.invalid"}]
        mcs = fleet()
        mcs[0]["status"]["clusterClaims"] = claims
        mcs[0]["metadata"]["annotations"] = {
            "kubectl.kubernetes.io/last-applied-configuration": '{"url":"https://api.fixture.invalid:6443"}',
            "open-cluster-management.io/image-registries": '{"registries":[{"mirror":"mirror.fixture.example"}]}'}
        mcs[0]["status"]["conditions"] = [
            {"type": "ManagedClusterConditionAvailable", "status": "Unknown", "reason": "ManagedClusterLeaseUpdateStopped",
             "message": "Registration agent stopped updating its lease.", "lastTransitionTime": "2026-12-23T00:00:00Z"},
            {"type": "ManagedClusterImportSucceeded", "status": "False", "reason": "ManagedClusterImportFailed",
             "message": 'Try to import managed cluster, apply resources error: Get "https://api.ocp.fixture.example:6443"',
             "lastTransitionTime": "2026-12-23T00:00:00Z", "observedGeneration": 1}]
        mcs[2]["metadata"]["annotations"]["open-cluster-management.io/image-registries"] = (
            '{"registries":[{"mirror":"mirror-2.fixture.example"}]}')
        del mcs[1]["status"], mcs[1]["metadata"]["annotations"]   # a ManagedCluster that never joined
        mcs[1]["metadata"]["deletionTimestamp"] = "2026-12-24T00:00:00Z"
        self.write(state(mcs=mcs))
        source = (ROOT / "bin/rs-collect-must-gather").read_text()
        func = re.search(r"^must_gather_read_managedclusters\(\) \{\n.*?^\}", source, re.M | re.S).group()
        snapshot = self.out(func + "\nmust_gather_read_managedclusters\n")
        data = json.loads(snapshot)
        self.assertTrue(json.loads(self.state_path.read_text())["calls"][0].startswith("--context=hub get managedcluster"))
        self.assertEqual([c["metadata"]["name"] for c in data["items"]], ["ocp-spoke", "aks-spoke", "overridden"])
        for item in data["items"]:
            self.assertNotIn("spec", item)
            self.assertNotIn("managedFields", item["metadata"])
        self.assertNotIn("://", snapshot)
        self.assertNotIn("fixture.example", snapshot)
        self.assertNotIn("stopped updating its lease", snapshot)
        self.assertEqual(data["items"][0]["status"]["clusterClaims"], claims[:1])
        self.assertEqual(data["items"][0]["metadata"]["annotations"], {})
        self.assertEqual(data["items"][0]["status"]["conditions"], [
            {k: c[k] for k in ("type", "status", "reason", "lastTransitionTime")} for c in mcs[0]["status"]["conditions"]])
        self.assertEqual(data["items"][2]["metadata"]["annotations"], {OVERRIDE: "AKS"})
        # The vendors read from the snapshot are those read from the hub.
        self.assertEqual(json.loads(self.out('mc_vendor_json_from "$1"', snapshot)),
                         json.loads(self.out("mc_vendor_json")))


class HelpTests(Base):

    def test_every_tool_takes_release_51(self):
        for tool in ("rs-status", "rs-mode-switch", "rs-collect-must-gather", "cluster-diagnose"):
            result = self.run_tool(f"bin/{tool}", "--release", "5.1", "--help")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
