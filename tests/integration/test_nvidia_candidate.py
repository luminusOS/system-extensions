import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "extensions/nvidia-open/tests"))
sys.path.insert(0, str(Path(os.environ["IMAGES_CHECKOUT"]) / ".github/scripts/workflow"))

import hardware_relay_archive as archive
import hardware_relay_contract as contract
import testing_feature_policy as policy
from candidate_archive_fixture import load, packer


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


class NvidiaCandidateTests(unittest.TestCase):
    def test_images_accepts_the_hosted_producer_and_packed_bytes(self):
        inputs = load("hosted-handoff-inputs.py")
        repository = "luminusOS/system-extensions"
        workflow = f"{repository}/.github/workflows/nvidia-open-handoff.yml@refs/heads/main"
        policy.require_workflow("nvidia-driver", workflow)
        producer = inputs.producer({
            "GITHUB_REPOSITORY": repository, "GITHUB_WORKFLOW_REF": workflow,
            "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": "c" * 40,
        })
        target = {
            "version": "46.20270101.1", "manifest": "sha256:" + "a" * 64,
            "architecture": "x86_64", "kernel": "7.4.0-59.fc46.x86_64",
            "kernel_devel_sha256": "b" * 64,
        }
        raw_target = canonical(target)
        self.assertEqual(inputs.validate_target(raw_target.decode("ascii")), target)
        shape = contract.validate_untrusted_target(raw_target)
        with tempfile.TemporaryDirectory() as tmp:
            candidate = Path(tmp) / "candidate"
            candidate.mkdir(mode=0o700)
            files = {}
            for name in packer.FILES:
                payload = name.encode()
                (candidate / name).write_bytes(payload)
                files[name] = {"size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
            manifest = {"schema": 1, "target": target, "producer": producer, "files": files}
            (candidate / "candidate.json").write_bytes(canonical(manifest) + b"\n")
            output = Path(tmp) / "candidate.tar"
            record = contract.validate_untrusted_record(canonical({
                "schema": 1, "target_sha256": shape.sha256, "producer": producer,
                "repository_id": 1474434141, **packer.pack(candidate, output),
            }), shape)
            with archive.private_archive(output, shape, record, max_size=contract.MAX_ARCHIVE_BYTES) as verified:
                self.assertEqual(verified.stream.read(), output.read_bytes())
