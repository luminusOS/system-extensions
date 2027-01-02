import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from candidate_archive_fixture import load


class HandoffInputTests(unittest.TestCase):
    url = ("https://kojipkgs.fedoraproject.org/packages/kernel/7.4.0/59.fc46/"
           "data/signed/91211fce/x86_64/kernel-devel-7.4.0-59.fc46.x86_64.rpm")

    @classmethod
    def setUpClass(cls):
        cls.helper = load("hosted-handoff-inputs.py")
        cls.notices = load("source-and-notices.py")

    def test_target_rejects_duplicate_keys_and_non_amd64(self):
        target = {
            "version": "46.20270101.1",
            "manifest": "sha256:" + "b" * 64,
            "architecture": "x86_64",
            "kernel": "7.4.0-59.fc46.x86_64",
            "kernel_devel_sha256": "a" * 64,
        }
        self.assertEqual(self.helper.validate_target(json.dumps(target)), target)
        for mismatch in ({"version": "45.20270101.1"}, {"kernel": "7.4.0-59.fc45.x86_64"}):
            with self.subTest(mismatch=mismatch), self.assertRaises(ValueError):
                self.helper.validate_target(json.dumps(target | mismatch))
        with self.assertRaises(ValueError):
            self.helper.validate_target(
                json.dumps(target | {"architecture": "aarch64"})
            )
        with self.assertRaises(ValueError):
            self.helper.validate_target('{"version":"x","version":"y"}')

    def test_kernel_url_is_limited_to_koji_kernel_packages(self):
        kernel = "7.4.0-59.fc46.x86_64"
        self.assertEqual(self.helper.validate_kernel_url(self.url, kernel), self.url)
        for url in (
            self.url.replace("91211fce", "f577861e"),
            self.url.replace("59.fc46", "60.fc46"),
            self.url.replace("fc46", "fc45"),
            self.url.replace("/data/signed/91211fce", ""),
            self.url + "?",
            "http://kojipkgs.fedoraproject.org/packages/kernel/x.rpm",
            "https://kojipkgs.fedoraproject.org.evil.test/packages/kernel/x.rpm",
            "https://user@kojipkgs.fedoraproject.org/packages/kernel/x.rpm",
            "https://kojipkgs.fedoraproject.org/packages/kernel/../evil.rpm",
            "https://kojipkgs.fedoraproject.org/packages/kernel/%2e%2e/evil.rpm",
            "https://kojipkgs.fedoraproject.org/packages/kernel/x.rpm?x=1",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.helper.validate_kernel_url(url, kernel)

    def test_notice_pins_include_repository_pins(self):
        pins = self.helper.validate_pins("")
        self.assertEqual(set(pins), set(self.notices.PAYLOAD_FILES))
        self.assertEqual(self.helper.validate_pins(json.dumps(pins)), pins)
        for name in pins:
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.helper.validate_pins(json.dumps(pins | {name: "a" * 64}))

    def test_producer_only_accepts_expected_repository_and_workflow(self):
        env = {
            "GITHUB_REPOSITORY": "luminusOS/system-extensions",
            "GITHUB_WORKFLOW_REF": (
                "luminusOS/system-extensions/.github/workflows/nvidia-open-handoff.yml@refs/heads/main"
            ),
            "GITHUB_SHA": "a" * 40,
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "2",
        }
        self.assertEqual(self.helper.producer(env)["run_id"], 123)
        self.assertEqual(
            self.helper.producer(env | {"GITHUB_REPOSITORY_ID": "1474434142"}),
            self.helper.producer(env),
        )
        with self.assertRaises(ValueError):
            self.helper.producer(env | {"GITHUB_REPOSITORY": "bad/repo"})
        with self.assertRaises(ValueError):
            self.helper.producer(env | {"GITHUB_WORKFLOW_REF": "bad"})
        old = "luminusOS/hardware-support"
        new = env["GITHUB_REPOSITORY"]
        old_ref = env["GITHUB_WORKFLOW_REF"].replace(new, old)
        for repo, ref in (
            (old, old_ref),
            (new, old_ref),
            (old, env["GITHUB_WORKFLOW_REF"]),
        ):
            with self.subTest(repo=repo, ref=ref), self.assertRaises(ValueError):
                self.helper.producer(
                    env | {"GITHUB_REPOSITORY": repo, "GITHUB_WORKFLOW_REF": ref}
                )

    def test_prepare_uses_real_producer_validation_before_any_download(self):
        runner = load("hosted-handoff-run.py")
        target = {
            "version": "46.20270101.1",
            "manifest": "sha256:" + "b" * 64,
            "architecture": "x86_64",
            "kernel": "7.4.0-59.fc46.x86_64",
            "kernel_devel_sha256": "a" * 64,
        }
        new, old = "luminusOS/system-extensions", "luminusOS/hardware-support"
        suffix = "/.github/workflows/nvidia-open-handoff.yml@refs/heads/main"
        env = {
            "TARGET_JSON": json.dumps(target),
            "KERNEL_DEVEL_URL": self.url,
            "NOTICE_PINS_JSON": "",
            "GITHUB_SHA": "a" * 40,
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "2",
        }
        fetch = Mock()
        fetch.KERNEL_DEVEL_LIMIT = 100
        fetch.plan.return_value = {
            name: {"url": "https://example.invalid/file", "sha256": "a" * 64, "size": 1}
            for name in ("run", "source")
        }
        original_load = runner.load
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(
                runner,
                "load",
                side_effect=lambda name: (
                    fetch if name == "ci-fetch" else original_load(name)
                ),
            ),
        ):
            for i, (repo, ref, accepted) in enumerate(
                (
                    (new, new + suffix, True),
                    (old, old + suffix, False),
                    (new, old + suffix, False),
                    (old, new + suffix, False),
                )
            ):
                scratch = Path(temp) / str(i)
                fetch.reset_mock()
                with (
                    self.subTest(repo=repo, ref=ref),
                    patch.dict(
                        os.environ,
                        env | {"GITHUB_REPOSITORY": repo, "GITHUB_WORKFLOW_REF": ref},
                        clear=True,
                    ),
                ):
                    if accepted:
                        runner.prepare(scratch)
                        config = json.loads((scratch / "work/config.json").read_text())
                        self.assertEqual(json.loads(config["pins"]), self.helper.validate_pins(""))
                        self.assertEqual(
                            json.loads(config["producer"])["repository"], new
                        )
                        self.assertEqual(fetch.download.call_count, 3)
                    else:
                        with self.assertRaises(ValueError):
                            runner.prepare(scratch)
                        self.assertFalse(scratch.exists())
                        fetch.download.assert_not_called()


if __name__ == "__main__":
    unittest.main()
