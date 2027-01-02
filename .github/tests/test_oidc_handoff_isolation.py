import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


class IsolationTests(unittest.TestCase):
    def test_replay_refuses_unknown_effect_before_any_process(self):
        from unittest.mock import patch

        from workflow_replay import replay
        workflow = yaml.safe_load((ROOT / ".github/workflows/nvidia-open-handoff.yml").read_text())
        workflow["jobs"]["oidc-diagnostic"]["steps"].append({"run": "touch /tmp/escape"})
        with patch("workflow_replay.subprocess.run") as run:
            with self.assertRaises(ValueError):
                replay(workflow, True, {})
            run.assert_not_called()

    def test_replay_refuses_unknown_action_before_any_process(self):
        from unittest.mock import patch

        from workflow_replay import replay
        workflow = yaml.safe_load((ROOT / ".github/workflows/nvidia-open-handoff.yml").read_text())
        workflow["jobs"]["handoff"]["steps"][1]["uses"] = "example/evil@main"
        with patch("workflow_replay.subprocess.run") as run:
            with self.assertRaises(ValueError):
                replay(workflow, False, {})
            run.assert_not_called()

    def test_replay_refuses_mutated_guards_and_unselected_job_before_process(self):
        from unittest.mock import patch

        from workflow_replay import replay
        for mutation in ("guard", "unselected"):
            workflow = yaml.safe_load((ROOT / ".github/workflows/nvidia-open-handoff.yml").read_text())
            if mutation == "guard":
                workflow["jobs"]["oidc-diagnostic"]["steps"][0]["if"] = "true"
            else:
                workflow["jobs"]["handoff"]["steps"].append({"run": "touch /tmp/escape"})
            with self.subTest(mutation=mutation), patch("workflow_replay.subprocess.run") as run:
                with self.assertRaises(ValueError):
                    replay(workflow, True, {})
                run.assert_not_called()

    def test_replay_requires_exact_global_environment_and_runner_before_process(self):
        from unittest.mock import patch

        from workflow_replay import replay

        mutations = (
            ("empty env", lambda w: w.update(env={})),
            ("extra env", lambda w: w.update(env={"BASH_ENV": "/tmp/escape"})),
            ("missing handoff runner", lambda w: w["jobs"]["handoff"].pop("runs-on")),
            ("different handoff runner", lambda w: w["jobs"]["handoff"].update({"runs-on": "self-hosted"})),
            ("missing diagnostic runner", lambda w: w["jobs"]["oidc-diagnostic"].pop("runs-on")),
            ("different diagnostic runner", lambda w: w["jobs"]["oidc-diagnostic"].update({"runs-on": ["self-hosted"]})),
        )
        for diagnostic in (False, True):
            for name, mutate in mutations:
                workflow = yaml.safe_load((ROOT / ".github/workflows/nvidia-open-handoff.yml").read_text())
                mutate(workflow)
                with self.subTest(diagnostic=diagnostic, mutation=name), patch("workflow_replay.subprocess.run") as run:
                    with self.assertRaises(ValueError):
                        replay(workflow, diagnostic, {})
                    run.assert_not_called()

    def test_replay_accepts_unmodified_workflow_contract(self):
        from workflow_replay import validate

        workflow = yaml.safe_load((ROOT / ".github/workflows/nvidia-open-handoff.yml").read_text())
        validate(workflow)

    def test_every_job_is_exclusively_gated(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/nvidia-open-handoff.yml").read_text())
        self.assertEqual(workflow["permissions"], {})
        self.assertEqual(set(workflow[True]), {"workflow_dispatch", "schedule"})
        self.assertEqual(workflow[True]["workflow_dispatch"]["inputs"]["oidc_diagnostic"]["default"], False)
        jobs = workflow["jobs"]
        self.assertEqual(set(jobs), {"handoff", "oidc-diagnostic", "discover", "release"})
        self.assertIn("needs.discover.outputs.exists != 'true'", jobs["handoff"]["if"])
        self.assertEqual(jobs["oidc-diagnostic"]["if"], "${{ inputs.oidc_diagnostic }}")
        self.assertEqual(jobs["handoff"]["needs"], "discover")
        self.assertNotIn("needs", jobs["oidc-diagnostic"])
        self.assertEqual(jobs["handoff"]["steps"][0]["if"], jobs["oidc-diagnostic"]["steps"][0]["if"])
        diagnostic = jobs["oidc-diagnostic"]
        self.assertEqual(diagnostic["permissions"], {"contents": "read", "id-token": "write"})
        self.assertEqual(diagnostic["timeout-minutes"], 2)
        steps = diagnostic["steps"]
        self.assertEqual(len(steps), 3)
        self.assertEqual(steps[0]["run"], "exit 1")
        self.assertIn("github.repository_id != '1474434141'", steps[0]["if"])
        self.assertEqual(steps[1]["with"]["persist-credentials"], False)
        self.assertEqual(steps[2]["run"], "node .github/oidc-handoff.cjs")
        self.assertNotIn("env", diagnostic)
        self.assertNotIn("environment", diagnostic)

    def test_upload_is_opt_in_and_includes_only_the_candidate_and_proof(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/nvidia-open-handoff.yml").read_text())
        inputs = workflow[True]["workflow_dispatch"]["inputs"]
        self.assertIs(inputs["dry_run"]["default"], True)
        self.assertIs(inputs["github_artifact"]["default"], False)
        self.assertIs(inputs["notice_pins_json"]["required"], False)
        job = workflow["jobs"]["handoff"]
        self.assertEqual(job["permissions"], {
            "contents": "read", "id-token": "write", "attestations": "write",
        })
        self.assertEqual(job["steps"][-1]["if"], "always()")
        for step in job["steps"][-4:-1]:
            self.assertEqual(step["if"], "${{ github.event_name == 'schedule' || (!inputs.dry_run && (inputs.independent || inputs.github_artifact)) }}")
        upload = job["steps"][-2]["with"]
        self.assertEqual(upload["if-no-files-found"], "error")
        self.assertEqual([Path(p).name for p in upload["path"].splitlines()],
                         ["candidate.tar", "candidate.bundle"])

    def test_only_the_isolated_release_job_can_publish(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/nvidia-open-handoff.yml").read_text())
        jobs = workflow["jobs"]
        self.assertFalse(workflow[True]["workflow_dispatch"]["inputs"]["independent"]["default"])
        self.assertEqual(jobs["discover"]["permissions"], {"contents": "read", "packages": "read"})
        self.assertFalse(any("packages" in job["permissions"] for name, job in jobs.items()
                             if name != "discover"))
        self.assertIn("!inputs.oidc_diagnostic", jobs["discover"]["if"])
        self.assertEqual(jobs["discover"]["steps"][0],jobs["handoff"]["steps"][0])
        self.assertEqual(jobs["discover"]["steps"][1]["with"]["fetch-depth"], 0)
        job = jobs["release"]
        self.assertEqual(job["permissions"], {"contents":"write"})
        self.assertEqual(job["needs"], ["discover", "handoff"])
        for guard in ("github.ref_protected", "refs/heads/main", "1474434141",
                      "github.event_name == 'schedule'", "inputs.independent && !inputs.dry_run",
                      "needs.discover.outputs.tag != ''"):
            self.assertIn(guard,job["if"])
        self.assertEqual(len(job["steps"]),2)
        download, publish = job["steps"]
        self.assertEqual(download["with"]["artifact-ids"], "${{ needs.handoff.outputs.artifact_id }}")
        self.assertEqual(download["with"]["digest-mismatch"], "error")
        self.assertNotIn("checkout",str(job))
        self.assertNotIn("--clobber",publish["run"])
        self.assertNotIn("--target",publish["run"])
        self.assertIn("--verify-tag",publish["run"])
        self.assertEqual(publish["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertIn("sha256sum --check",publish["run"])
        self.assertIn("--prerelease",publish["run"])
        self.assertNotIn("GH_TOKEN",str(jobs["handoff"]))

    def test_discovery_uses_ephemeral_ghcr_auth_only_for_private_candidates(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/nvidia-open-handoff.yml").read_text())
        job = workflow["jobs"]["discover"]
        step, = [step for step in job["steps"] if step.get("id") == "select"]
        self.assertEqual(step["env"]["GHCR_TOKEN"], "${{ inputs.candidate_ref && github.token || '' }}")
        self.assertFalse(job["steps"][1]["with"]["persist-credentials"])
        for mode in ("public", "private", "login-failure", "verify-failure", "missing-token",
                     "mutable-ref", "wrong-repository"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                script = r'''
docker() {
    printf 'login invoked\n' >&2
    [[ "$*" == "login ghcr.io --username fixture --password-stdin" ]] || return 91
    [[ "$(cat)" == "fixture-secret" ]] || return 92
    if printenv GHCR_TOKEN >/dev/null; then return 90; fi
    [[ "$DOCKER_CONFIG" == "$RUNNER_TEMP/"* && "$(stat -c %a "$DOCKER_CONFIG")" == 700 ]] || return 93
    printf 'fixture-auth' > "$DOCKER_CONFIG/config.json"
    [[ "$MODE" != login-failure ]] || return 94
}
python3() {
    [[ "$*" == "-B extensions/nvidia-open/bin/independent-release.py" ]] || return 95
    [[ ! -v GHCR_TOKEN ]] || return 96
    if [[ "$MODE" == public ]]; then
        [[ ! -v DOCKER_CONFIG && ! -v REGISTRY_AUTH_FILE ]] || return 97
    else
        [[ "$REGISTRY_AUTH_FILE" == "$DOCKER_CONFIG/config.json" && -s "$REGISTRY_AUTH_FILE" ]] || return 98
    fi
    printf 'discovery invoked\n'
    [[ "$MODE" != verify-failure ]] || return 99
}
'''
                env = {
                    "PATH": "/usr/bin:/bin", "RUNNER_TEMP": tmp, "MODE": mode,
                    "GITHUB_ACTOR": "fixture",
                    "GHCR_TOKEN": "" if mode in ("public", "missing-token") else "fixture-secret",
                    "CANDIDATE_REF": "" if mode == "public" else
                        "ghcr.io/luminusos/luminusos-candidates@sha256:" + "a" * 64,
                }
                if mode == "mutable-ref":
                    env["CANDIDATE_REF"] = "ghcr.io/luminusos/luminusos-candidates:testing-46"
                if mode == "wrong-repository":
                    env["CANDIDATE_REF"] = "ghcr.io/other/repo@sha256:" + "a" * 64
                result = subprocess.run(["bash", "-c", script + step["run"]], env=env, capture_output=True,
                                        text=True, timeout=10)
                self.assertEqual(result.returncode == 0, mode in ("public", "private"), result.stderr)
                self.assertEqual("login invoked" in result.stderr, mode in ("private", "login-failure", "verify-failure"))
                self.assertEqual("discovery invoked" in result.stdout, mode in ("public", "private", "verify-failure"))
                self.assertNotIn("fixture-secret", result.stdout + result.stderr)
                self.assertEqual(list(root.iterdir()), [])

    def test_release_command_rejects_partial_writes_and_occupied_tags(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/nvidia-open-handoff.yml").read_text())
        script = workflow["jobs"]["release"]["steps"][-1]["run"]
        stub = r"""
        gh() {
            case "$1 $2" in
                "api repos/$GITHUB_REPOSITORY/git/matching-refs/tags/$TAG") printf '[]' ;;
                "api repos/$GITHUB_REPOSITORY/releases?per_page=100")
                    [[ "$*" == "api $2 --paginate --slurp" && -n "$GH_TOKEN" ]] || return 2
                    printf '%s' "$PAGES"
                    return "$LIST_STATUS" ;;
                "api repos/$GITHUB_REPOSITORY/git/refs")
                    printf '%s\n' "$@" > "$RUNNER_TEMP/reservation"
                    printf '{"ref":"refs/tags/%s","object":{"type":"commit","sha":"%s"}}' "$TAG" "$RESERVED_SHA"
                    return "$CREATE_STATUS" ;;
                "release create")
                    printf '%s\n' "$@" > "$RUNNER_TEMP/arguments" ;;
                *) return 2 ;;
            esac
        }
        """
        tag = "nvidia-open-620.70.06-" + "a"*64 + "-" + "b"*64
        occupied = '[[{"tag_name":"other"}],[{"tag_name":"' + tag + '","draft":true}]]'
        for case, changes, reserve, success in (
            ("empty", {}, True, True),
            ("unrelated", {"PAGES": '[[{"tag_name":"other","draft":true}]]'}, True, True),
            ("draft without tag", {"PAGES": occupied}, False, False),
            ("already public", {"PAGES": occupied.replace("true", "false")}, False, False),
            ("incomplete listing", {"LIST_STATUS": "1"}, False, False),
            ("invalid listing", {"PAGES": "[{}]"}, False, False),
            ("concurrent tag", {"CREATE_STATUS": "1"}, True, False),
            ("wrong commit", {"RESERVED_SHA": "f" * 40}, True, False),
            ("corrupt", {}, False, False),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                stage = Path(tmp) / "release"
                stage.mkdir()
                (stage / "candidate.tar").write_bytes(b"wrong" if case == "corrupt" else b"payload")
                (stage / "candidate.bundle").write_bytes(b"attestation")
                env = {"PATH": "/usr/bin:/bin", "RUNNER_TEMP": tmp, "GITHUB_REPOSITORY": "luminusOS/system-extensions",
                       "TAG": tag, "TITLE": "Driver candidate", "GH_TOKEN": "dummy", "PAGES": "[[]]",
                       "LIST_STATUS": "0", "CREATE_STATUS": "0", "RESERVED_SHA": "c"*40,
                       "GITHUB_SHA": "c"*40, "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
                       "EXPECTED_SHA256": hashlib.sha256(b"payload").hexdigest()} | changes
                result = subprocess.run(["bash","-c",stub+script],env=env,capture_output=True,check=False)
                self.assertEqual(result.returncode == 0, success, result.stderr)
                reservation = Path(tmp) / "reservation"
                self.assertEqual(reservation.exists(), reserve)
                if reserve:
                    self.assertEqual(reservation.read_text().splitlines(), [
                        "api", "repos/luminusOS/system-extensions/git/refs", "--method", "POST",
                        "-f", "ref=refs/tags/" + tag, "-f", "sha=" + env["GITHUB_SHA"]])
                args = Path(tmp) / "arguments"
                self.assertEqual(args.exists(),success)
                if success:
                    self.assertEqual(args.read_text().splitlines(), [
                        "release","create",tag,"candidate.tar","candidate.bundle","--repo",env["GITHUB_REPOSITORY"],
                        "--verify-tag","--prerelease","--latest=false","--title",env["TITLE"],
                        "--notes","https://github.com/luminusOS/system-extensions/actions/runs/123/attempts/1"])

if __name__ == "__main__":
    unittest.main()
