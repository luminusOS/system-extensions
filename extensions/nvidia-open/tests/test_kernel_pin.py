import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ENTRY = Path(__file__).resolve().parents[1] / "bin/kernel-pin.py"
SPEC = importlib.util.spec_from_file_location("kernel_pin", ENTRY)
kernel_pin = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(kernel_pin)


class KernelPinTests(unittest.TestCase):
    def test_workstation_target_verifies_supplied_kernel_devel(self):
        with tempfile.TemporaryDirectory() as tmp:
            rpm = Path(tmp) / "kernel.rpm"
            rpm.write_bytes(b"workstation kernel")
            target = {
                "version": "46.abcdef012345",
                "manifest": "sha256:" + "a" * 64,
                "architecture": "x86_64",
                "kernel": "7.4.0-60.fc46.x86_64",
                "kernel_devel_sha256": hashlib.sha256(rpm.read_bytes()).hexdigest(),
            }

            def run(value):
                return subprocess.run(
                    [sys.executable, ENTRY, "--target-json", json.dumps(value), rpm],
                    capture_output=True, text=True, check=False,
                )

            for version in ("46.abcdef012345", "46.20261202.0"):
                with self.subTest(version=version):
                    accepted = run(target | {"version": version})
                    self.assertEqual(accepted.returncode, 0, accepted.stderr)
                    self.assertEqual(accepted.stdout.strip(), target["kernel"])

            for changed in (
                {"manifest": "latest"},
                {"architecture": "aarch64"},
                {"kernel": "../bad.x86_64"},
                {"kernel": "7.4.0-60.fc46.aarch64"},
                {"kernel_devel_sha256": "0" * 64},
                {"kernel_devel_sha256": ""},
                {"version": ""},
                {"version": "44.abcdef012345"},
                {"version": "45.20270101.1"},
                {"kernel": "7.4.0-59.fc45.x86_64"},
                {"extra": "unexpected"},
            ):
                with self.subTest(changed=changed):
                    self.assertNotEqual(run(target | changed).returncode, 0)

            nevra_only = {k: v for k, v in target.items() if k != "kernel_devel_sha256"}
            self.assertNotEqual(run(nevra_only).returncode, 0)

            isolated_nevra = subprocess.run(
                [sys.executable, ENTRY, "7.4.0-60.fc46.x86_64", rpm],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(isolated_nevra.returncode, 0)

            symlink = Path(tmp) / "kernel-link.rpm"
            symlink.symlink_to(rpm)
            symlink_result = subprocess.run(
                [sys.executable, ENTRY, "--target-json", json.dumps(target), symlink],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(symlink_result.returncode, 0)

            duplicate = json.dumps(target)[:-1] + ',"kernel":"other.x86_64"}'
            result = subprocess.run(
                [sys.executable, ENTRY, "--target-json", duplicate, rpm],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("duplicate JSON key", result.stderr)

    def test_fedora_46_is_the_only_pinned_kernel(self):
        self.assertEqual(
            kernel_pin.PINS,
            {"7.4.0-59.fc46.x86_64": "99e49991f439280aaf1e023f97d9335000480e18b4cb57a12a643cee3ff9e133"},
        )

    def test_wrong_kernel_bytes_and_unknown_target_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            rpm = Path(tmp) / "kernel.rpm"
            rpm.write_bytes(b"legacy")
            with patch.dict(kernel_pin.PINS, {
                "7.3.4-300.fc45.x86_64": hashlib.sha256(b"legacy").hexdigest(),
                "7.3.6-300.fc45.x86_64": hashlib.sha256(b"new").hexdigest(),
            }):
                kernel_pin.verify("7.3.4-300.fc45.x86_64", rpm)
                with self.assertRaises(ValueError):
                    kernel_pin.verify("7.3.6-300.fc45.x86_64", rpm)
                with self.assertRaises(ValueError):
                    kernel_pin.verify("other", rpm)
