import hashlib
import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "bin/independent-release.py"
spec = importlib.util.spec_from_file_location("release", SCRIPT)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


def encoded(value):
    return json.dumps(value, separators=(",", ":")).encode()


def digest(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


class ReleaseTests(unittest.TestCase):
    def test_signed_candidate_index_can_bootstrap_the_testing_line(self):
        index, manifest, config = self.image()
        repo = "ghcr.io/luminusos/luminusos-candidates"
        ref = repo + "@" + digest(index)
        with patch.object(release, "command", side_effect=[index, b"", manifest, config]) as cmd:
            self.assertEqual(release.workstation(ref)["manifest"], digest(manifest))
            self.assertEqual(cmd.call_args_list[0].args[-1], "docker://" + ref)
            self.assertEqual(cmd.call_args_list[1].args[-1], ref)
            self.assertTrue(cmd.call_args_list[1].args[-2].endswith("/candidate.pub"))
            self.assertEqual(cmd.call_args_list[2].args[-1], f"docker://{repo}@{digest(manifest)}")
        for bad in (repo + ":testing-46", ref.replace(repo, "ghcr.io/other/repo"), ref + "\n"):
            with patch.object(release, "command") as cmd, self.assertRaises(ValueError):
                release.workstation(bad)
            cmd.assert_not_called()
        with patch.object(release, "command", return_value=index+b" "), self.assertRaises(ValueError):
            release.workstation(ref)

    def image(self, *, kernel="7.4.0-59.fc46.x86_64", version="46.20270101.1",
              arch="amd64", count=1):
        config = encoded({"os": "linux", "architecture": arch, "config": {"Labels": {
            "org.opencontainers.image.version": version, "ostree.linux": kernel,
            "org.luminusos.core.fedora": "46",
        }}})
        media = "application/vnd.oci.image.manifest.v1+json"
        manifest = encoded({"mediaType": media, "schemaVersion": 2, "config": {"digest": digest(config)}})
        child = {"digest": digest(manifest), "mediaType": media,
                 "platform": {"os": "linux", "architecture": "amd64"}}
        index = encoded({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
                         "manifests": [child] * count})
        return index, manifest, config

    def test_index_is_verified_before_fetching_the_platform(self):
        index, manifest, config = self.image()
        with patch.object(release, "command", side_effect=[index, b"", manifest, config]) as calls:
            image = release.workstation()
        self.assertEqual(image["manifest"], digest(manifest))
        self.assertEqual(image["kernel"], "7.4.0-59.fc46.x86_64")
        self.assertEqual(calls.call_args_list[1].args[:2], ("cosign", "verify"))
        self.assertEqual(calls.call_args_list[1].args[-1], release.REPO + "@" + digest(index))
        for call in calls.call_args_list[2:]:
            self.assertEqual(call.args[-1], "docker://" + release.REPO + "@" + digest(manifest))
        with patch.object(release, "command", side_effect=[index, ValueError("bad signature")]) as calls:
            with self.assertRaisesRegex(ValueError, "signature"):
                release.workstation()
            self.assertEqual(calls.call_count, 2)

    def test_invalid_platform_digest_or_line_fails_closed(self):
        index, manifest, config = self.image()
        for i, m, c in (
            self.image(count=0), self.image(count=2), self.image(arch="arm64"),
            self.image(kernel="7.3.11-300.fc45.x86_64"), self.image(kernel="../x"),
            self.image(version="45.20261229.1"), (index, manifest + b" ", config),
            (index, manifest, config + b" "),
        ):
            with (self.subTest(config=c), patch.object(release, "command", side_effect=[i, b"", m, c]),
                  self.assertRaises(ValueError)):
                release.workstation()

    def test_unchanged_inputs_do_not_fetch_the_rpm(self):
        image = {"version":"46.20270101.1","architecture":"x86_64",
                 "manifest":digest(b"manifest"),"kernel":"7.4.0-59.fc46.x86_64"}
        with patch.object(release,"workstation",return_value=image), \
             patch.object(release,"recipe_id",return_value="f"*64), \
             patch.object(release,"existing",return_value=True) as existing, \
             patch.object(release,"rpm_digest",return_value="a"*64) as rpm:
            self.assertEqual(release.discover(), {"exists":"true"})
            rpm.assert_not_called()
            existing.return_value = False
            result = release.discover()
        self.assertEqual(result["tag"], "nvidia-open-620.85.02-" + image["manifest"][7:] + "-" + "f"*64)
        self.assertEqual(json.loads(result["target"]), dict(image,kernel_devel_sha256="a"*64))
        url = "https://kojipkgs.fedoraproject.org/packages/kernel/7.4.0/59.fc46/data/signed/91211fce/x86_64/kernel-devel-7.4.0-59.fc46.x86_64.rpm"
        rpm.assert_called_once_with(url)
        self.assertEqual(result["url"], url)

    def existing(self, *, metadata=None, run=None, jobs=None, ref=None, ancestor=None, recipe=None):
        commit = "c" * 40
        tag = "nvidia-open-620.85.02-" + "a" * 64 + "-" + "b" * 64
        repo = {"id": 1474434141, "full_name": "luminusOS/system-extensions"}
        url = "https://github.com/luminusOS/system-extensions/actions/runs/123/attempts/1"
        assets = [{"name": name, "state": "uploaded", "size": 10, "digest": digest(b"data"), "id": i}
                  for i, name in enumerate(("candidate.tar", "candidate.bundle"), 1)]
        published = {"tag_name": tag, "author": {"login": "github-actions[bot]"}, "draft": False,
                     "prerelease": True, "body": url + "\n", "assets": assets}
        workflow = {"id": 123, "head_sha": commit, "head_branch": "main", "repository": repo,
                    "head_repository": repo, "path": ".github/workflows/nvidia-open-handoff.yml",
                    "run_attempt": 1, "event": "schedule", "status": "completed", "conclusion": "success"}
        if jobs is None:
            jobs = self.successful_jobs()
        responses = {
            f"{release.PROJECT}/releases/tags/{tag}": published | (metadata or {}),
            f"{release.PROJECT}/actions/runs/123": workflow | (run or {}),
            f"{release.PROJECT}/actions/runs/123/attempts/1/jobs?per_page=100":
                {"total_count": len(jobs), "jobs": jobs},
        }
        git = {
            ("git", "rev-parse", "--verify", "refs/tags/" + tag): (ref or commit).encode(),
            ("git", "merge-base", "HEAD", commit): (ancestor or commit).encode(),
        }
        with (patch.object(release, "api", side_effect=responses.__getitem__),
              patch.object(release, "command", side_effect=lambda *args: git[args]),
              patch.object(release, "recipe_id", return_value=recipe or "b" * 64)):
            return release.existing(tag)

    def successful_jobs(self):
        return [{"name": name, "head_sha": "c" * 40, "run_id": 123, "run_attempt": 1,
                 "status": "completed", "conclusion": "success"} for name in ("discover", "handoff", "release")]

    def test_only_a_completed_first_attempt_can_be_reused(self):
        for event in ("workflow_dispatch", "schedule"):
            self.assertTrue(self.existing(run={"event": event}))
        for change in (
            {"conclusion": "cancelled"}, {"status": "in_progress"}, {"run_attempt": 2},
            {"event": "pull_request"}, {"id": 124}, {"head_sha": "a" * 40}, {"head_branch": "other"},
            {"path": ".github/workflows/other.yml"}, {"head_repository": {"id": 1}},
            {"repository": {"id": 1474434141, "full_name": "other/system-extensions"}},
        ):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "inspect"):
                self.existing(run=change)

    def test_partial_or_untrusted_release_is_not_a_cache_hit(self):
        for change in (
            {"assets": []}, {"draft": True}, {"tag_name": "other"}, {"author": {"login": "other"}},
            {"prerelease": False}, {"body": None}, {"body": "https://github.com/other/actions/runs/123/attempts/1"},
            {"body": "https://github.com/luminusOS/system-extensions/actions/runs/123/attempts/2"},
        ):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "inspect"):
                self.existing(metadata=change)
        for key in ("ref", "ancestor", "recipe"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "inspect"):
                self.existing(**{key: "f" * 40})

    def test_unusable_assets_require_maintainer_review(self):
        archive = {"name": "candidate.tar", "id": 1, "size": 20, "digest": digest(b"data"), "state": "uploaded"}
        bundle = archive | {"id": 2, "name": "candidate.bundle"}
        for change in ({"id": 0}, {"size": 0}, {"size": (4 << 20) + 1}, {"digest": None},
                       {"state": "new"}, {"name": "candidate.tar"}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "inspect"):
                self.existing(metadata={"assets": [archive, bundle | change]})

    def test_required_jobs_must_have_succeeded_once_for_the_same_run(self):
        jobs = self.successful_jobs()
        for invalid in (jobs[:-1], jobs + jobs[:1], jobs[1:], jobs[::2]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "inspect"):
                self.existing(jobs=invalid)
        for change in ({"run_id": 124}, {"head_sha": "a" * 40}, {"run_attempt": 2}, {"conclusion": "skipped"}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "inspect"):
                self.existing(jobs=jobs[:-1] + [jobs[-1] | change])

    def test_recipe_revision_tracks_only_nvidia_and_the_workflow(self):
        with patch.object(release,"command",return_value=b"a"*40+b"\n"+b"b"*40+b"\n") as command:
            self.assertEqual(release.recipe_id(),hashlib.sha256(("a"*40+":"+"b"*40).encode()).hexdigest())
        self.assertEqual(command.call_args.args[2:],("HEAD:extensions/nvidia-open","HEAD:.github/workflows/nvidia-open-handoff.yml"))

    def test_discovery_never_accepts_an_explicit_target(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(release,"discover") as discover:
            for key in ("TARGET_JSON","KERNEL_DEVEL_URL","NOTICE_PINS_JSON"):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    release.main({key:"caller input","GITHUB_OUTPUT":tmp+"/output","GITHUB_RUN_ATTEMPT":"1"})
            discover.assert_not_called()

    def test_newer_upstream_tags_only_report_reviewable_versions(self):
        tags = [{"name":"999.9.1"}, {"name":"999.10.0"}, {"name":"999.12.0\n::error::injected"}]
        with patch.object(release, "api", return_value=tags), redirect_stdout(io.StringIO()) as out:
            release.check_upstream()
        self.assertIn("999.10.0", out.getvalue())
        self.assertIn("620.85.02", out.getvalue())
        self.assertNotIn("injected", out.getvalue())

    def test_failed_lookup_never_schedules_a_duplicate(self):
        from urllib.error import HTTPError
        for status in (403, 404, 500):
            error = HTTPError("https://api.github.com", status, "", {}, None)
            self.addCleanup(error.close)
            with self.subTest(status=status), patch.object(release,"api",side_effect=error):
                if status == 404:
                    self.assertFalse(release.existing("nvidia-test"))
                else:
                    with self.assertRaises(HTTPError):
                        release.existing("nvidia-test")
