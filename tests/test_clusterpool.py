"""Exercise bin/clusterpool through its CLI with a fake oc and no kubeconfig."""

import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
SCRIPT = TESTS.parent / "bin" / "clusterpool"
MOCK = TESTS / "fixtures" / "clusterpool_oc.py"


class ClusterPoolTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.directory = Path(temp_dir.name)
        mock_oc = self.directory / "oc"
        mock_oc.write_text(
            f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(MOCK))} \"$@\"\n"
        )
        mock_oc.chmod(0o755)
        self.operations = self.directory / "operations"

    def run_pool(self, scenario, command, *args, returncode=0):
        self.operations.write_text("")
        result = subprocess.run(
            [str(SCRIPT), command, "--context", "mock", "--namespace", "test-namespace",
             "--image-set", "new-image", *args],
            env={
                **os.environ,
                "PATH": str(self.directory) + os.pathsep + os.environ["PATH"],
                "KUBECONFIG": os.devnull,
                "CLUSTERPOOL_TEST_DIR": str(self.directory),
                "CLUSTERPOOL_TEST_SCENARIO": scenario,
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, returncode, result.stdout + result.stderr)
        return result

    def assert_operations(self, *expected):
        self.assertEqual(self.operations.read_text().splitlines(), list(expected))

    def test_preview_explains_rollout(self):
        result = self.run_pool("default", "update-image", "first", "second")
        self.assertIn("first: old-image -> new-image", result.stdout)
        self.assertIn("Hive deletes and reprovisions unclaimed clusters", result.stdout)
        self.assertIn("Already-claimed clusters keep their installed release", result.stdout)
        self.assert_operations()

    def test_denied_preflight_stops_all_writes(self):
        result = self.run_pool("denied", "update-image", "--apply", "first", "second", returncode=1)
        self.assertIn("Preflight failed for second", result.stderr)
        self.assert_operations("preflight first", "preflight second")

    def test_timeout_after_write_reads_all_pools_and_allows_retry(self):
        result = self.run_pool("timeout", "update-image", "--apply", "first", "second", returncode=1)
        self.assertIn("first currently uses new-image", result.stderr)
        self.assertIn("second currently uses old-image", result.stderr)
        self.assert_operations("preflight first", "preflight second", "patch first")

        result = self.run_pool("timeout", "update-image", "--apply", "first", "second")
        self.assertIn("first already uses new-image", result.stdout)
        self.assert_operations("preflight second", "patch second")

    def test_stale_managed_copy_is_rejected_before_and_after_pool_creation(self):
        for scenario in ("stale-pending", "stale-existing"):
            for mode in ("--dry-run", "--apply"):
                with self.subTest(scenario=scenario, mode=mode):
                    result = self.run_pool(
                        scenario, "create-pool", mode, "source", "target", returncode=1
                    )
                    self.assertIn(
                        "install-config Secret target-install-config matches source Secret source-template",
                        result.stderr,
                    )
                    self.assert_operations(
                        "read target-install-config", "read source-template",
                        "read source-template", "read target-install-config",
                    )

    def test_existing_pool_with_matching_copy_is_a_noop(self):
        result = self.run_pool("matching-pool", "create-pool", "--apply", "source", "target")
        self.assertIn("target already matches", result.stdout)
        self.assert_operations(
            "read target-install-config", "read source-template",
            "read source-template", "read target-install-config",
        )

    def test_secret_copy_failure_redacts_payload_on_both_streams(self):
        result = self.run_pool("copy-error", "create-pool", "--apply", "source", "target", returncode=1)
        self.assertIn("Could not copy install-config Secret source-template", result.stderr)
        self.assertNotIn("SYNTHETIC_INSTALL_TEMPLATE", result.stdout + result.stderr)
        self.assert_operations(
            "read target-install-config", "read source-template", "read source-template", "create Secret"
        )

    def test_reports_missing_pool_fields(self):
        for scenario, command, names, message in (
            ("missing-image", "update-image", ["first"], "Pool has no image set: first"),
            ("missing-uid", "update-image", ["first"], "Pool has no UID: first"),
            ("missing-uid", "create-pool", ["source", "target"], "Source pool has no UID: source"),
        ):
            with self.subTest(scenario=scenario, command=command):
                result = self.run_pool(scenario, command, *names, returncode=1)
                self.assertIn(message, result.stderr)
                self.assert_operations()

    def test_preview_shows_effective_capacity_and_standby_settings(self):
        for scenario, size, cap in (("default", "2", "2"), ("unlimited", "3", "unlimited")):
            with self.subTest(scenario=scenario):
                result = self.run_pool(scenario, "create-pool", "--size", size, "source", "target")
                self.assertIn(f"size={size}, runningCount=0 (idle standbys hibernate)", result.stdout)
                self.assertIn(f"maxSize={cap} (from source)", result.stdout)
                self.assert_operations("read target-install-config", "read source-template")

    def test_create_at_capacity_preserves_cap_and_clears_running_count(self):
        self.run_pool("default", "create-pool", "--apply", "--size", "2", "source", "target")
        self.assert_operations(
            "read target-install-config", "read source-template", "read source-template",
            "create Secret", "create ClusterPool",
        )

    def test_rejects_size_above_capacity_before_checking_secrets(self):
        for mode in ("--dry-run", "--apply"):
            with self.subTest(mode=mode):
                result = self.run_pool(
                    "default", "create-pool", mode, "--size", "3", "source", "target", returncode=1
                )
                self.assertIn("Requested size 3 exceeds maxSize 2 on source pool source", result.stderr)
                self.assert_operations()


if __name__ == "__main__":
    unittest.main()
