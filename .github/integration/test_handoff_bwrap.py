import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".github/tests"))
from workflow_replay import replay


class SandboxIntegrationTests(unittest.TestCase):
    def test_offline_job_replay_intercepts_commands_in_both_modes(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/nvidia-open-handoff.yml").read_text())
        checkout = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
        for diagnostic in (True, False):
            with self.subTest(diagnostic=diagnostic):
                result = replay(workflow, diagnostic, {})
                self.assertFalse(result["failed"])
                self.assertEqual(result["actions"], [checkout])
                calls = result["calls"]
                if diagnostic:
                    self.assertEqual(len(calls), 1)
                    self.assertTrue(calls[0].endswith("/node .github/oidc-handoff.cjs"))
                    for forbidden in ("prepare", "build", "publish", "cleanup", "relay", "sign"):
                        self.assertNotIn(forbidden, calls[0])
                else:
                    self.assertEqual([call.split()[-1] for call in calls], [
                        "extensions/nvidia-open/tests", "prepare", "build", "publish", "cleanup"])

    def test_only_a_successful_public_build_attests_and_uploads(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/nvidia-open-handoff.yml").read_text())
        public = {"dry_run": False, "github_artifact": True}
        for inputs, failure, expected in (
            (public, None, ["actions/checkout", "actions/attest", "actions/upload-artifact"]),
            ({"event":"schedule"}, None, ["actions/checkout", "actions/attest", "actions/upload-artifact"]),
            ({"independent":True,"dry_run":False}, None, ["actions/checkout", "actions/attest", "actions/upload-artifact"]),
            ({"independent":True,"dry_run":True}, None, ["actions/checkout"]),
            (public | {"dry_run": True}, None, ["actions/checkout"]),
            (public | {"github_artifact": False}, None, ["actions/checkout"]),
            (public, "-m unittest discover -s extensions/nvidia-open/tests", ["actions/checkout"]),
            (public, "extensions/nvidia-open/bin/hosted-handoff-run.py publish", ["actions/checkout"]),
        ):
            with self.subTest(inputs=inputs, failure=failure):
                result = replay(workflow, False, inputs, fail_command=failure)
                self.assertEqual(result["failed"], bool(failure))
                self.assertEqual([a.split("@")[0] for a in result["actions"]], expected)
                self.assertTrue(result["calls"][-1].endswith(" cleanup"))

    def test_guard_and_failure_paths_in_both_modes(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/nvidia-open-handoff.yml").read_text())
        for diagnostic in (True, False):
            for context in ({"repository": "example/other"},
                            {"repository_id": "1"}, {"ref": "refs/heads/other"},
                            {"event": "push"}, {"ref_protected": False}):
                with self.subTest(diagnostic=diagnostic, context=context):
                    result = replay(workflow, diagnostic, context)
                    self.assertTrue(result["failed"])
                    self.assertEqual(result["actions"], [])
                    self.assertEqual([c.split()[-1] for c in result["calls"]],
                                     [] if diagnostic else ["cleanup"])
            failure = (".github/oidc-handoff.cjs" if diagnostic else
                       "extensions/nvidia-open/bin/hosted-handoff-run.py build")
            result = replay(workflow, diagnostic, {}, fail_command=failure)
            self.assertTrue(result["failed"])
            self.assertEqual([c.split()[-1] for c in result["calls"]],
                             [".github/oidc-handoff.cjs"] if diagnostic else [
                                 "extensions/nvidia-open/tests", "prepare", "build", "cleanup"])


if __name__ == "__main__":
    unittest.main()
