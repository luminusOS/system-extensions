import subprocess
import tempfile
from pathlib import Path

CURRENT = "luminusOS/system-extensions"
GUARD = (
    "github.repository != 'luminusOS/system-extensions' || github.repository_id != '1474434141' || "
    "github.ref != 'refs/heads/main' || "
    "(github.event_name != 'workflow_dispatch' && github.event_name != 'schedule') || !github.ref_protected"
)
CHECKOUT = {
    "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
    "with": {"persist-credentials": False},
}
CONTEXT = {"name": "Enforce trusted context", "if": GUARD, "run": "exit 1"}
NO_OIDC = {
    "ACTIONS_ID_TOKEN_REQUEST_URL": "",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "",
    "PYTHONDONTWRITEBYTECODE": "1",
}
PUBLIC = "${{ github.event_name == 'schedule' || (!inputs.dry_run && (inputs.independent || inputs.github_artifact)) }}"
HANDOFF_IF = "${{ !cancelled() && !failure() && !inputs.oidc_diagnostic && needs.discover.outputs.exists != 'true' }}"
OUTPUT = "${{ runner.temp }}/nvidia-handoff-${{ github.run_id }}-${{ github.run_attempt }}/work/out"
HANDOFF = [
    CONTEXT,
    CHECKOUT,
    {
        "name": "Test NVIDIA recipe and handoff",
        "env": NO_OIDC,
        "run": "python3 -m unittest discover -s extensions/nvidia-open/tests",
    },
    {
        "name": "Download and verify inputs",
        "env": {
            "TARGET_JSON": "${{ needs.discover.outputs.target || inputs.target_json }}",
            "KERNEL_DEVEL_URL": "${{ needs.discover.outputs.url || inputs.kernel_devel_url }}",
            "NOTICE_PINS_JSON": "${{ inputs.notice_pins_json }}",
            **NO_OIDC,
        },
        "run": "python3 extensions/nvidia-open/bin/hosted-handoff-run.py prepare",
    },
    {
        "name": "Build offline",
        "env": NO_OIDC,
        "run": "python3 extensions/nvidia-open/bin/hosted-handoff-run.py build",
    },
    {
        "name": "Publish public metadata",
        "id": "publish",
        "env": {"DRY_RUN": "${{ github.event_name != 'schedule' && inputs.dry_run }}",
                "DELIVER_ARTIFACT": "${{ github.event_name == 'schedule' || inputs.independent || inputs.github_artifact }}",
                "PYTHONDONTWRITEBYTECODE": "1"},
        "run": "python3 extensions/nvidia-open/bin/hosted-handoff-run.py publish",
    },
    {
        "name": "Attest NVIDIA candidate",
        "if": PUBLIC,
        "id": "attest",
        "uses": "actions/attest@1e69f48acb82d1966a394da916b4c1698aa569d6",
        "with": {"subject-path": OUTPUT + "/candidate.tar", "push-to-registry": False,
                 "create-storage-record": False, "show-summary": False},
    },
    {
        "name": "Collect candidate proof",
        "if": PUBLIC,
        "env": {"BUNDLE": "${{ steps.attest.outputs.bundle-path }}"},
        "run": 'test -s "$BUNDLE"\ninstall -m 600 "$BUNDLE" '
               '"$RUNNER_TEMP/nvidia-handoff-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT/work/out/candidate.bundle"\n',
    },
    {
        "name": "Deliver NVIDIA candidate",
        "id": "delivery",
        "if": PUBLIC,
        "uses": "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9",
        "with": {
            "name": "nvidia-candidate-${{ github.run_id }}-${{ github.run_attempt }}",
            "path": OUTPUT + "/candidate.tar\n" + OUTPUT + "/candidate.bundle\n",
            "if-no-files-found": "error", "compression-level": 0, "retention-days": 7,
        },
    },
    {
        "name": "Remove private scratch",
        "if": "always()",
        "env": NO_OIDC,
        "run": "python3 extensions/nvidia-open/bin/hosted-handoff-run.py cleanup",
    },
]
DIAGNOSTIC = [
    CONTEXT,
    CHECKOUT,
    {"name": "Verify signed OIDC identity", "run": "node .github/oidc-handoff.cjs"},
]


def validate(workflow):
    if (
        set(workflow) != {"name", True, "permissions", "jobs"}
        or workflow["permissions"] != {}
    ):
        raise ValueError("unexpected workflow configuration")
    if set(workflow["jobs"]) != {"handoff", "oidc-diagnostic", "discover", "release"}:
        raise ValueError("unexpected jobs")
    if workflow["jobs"]["handoff"].get("needs") != "discover" or "needs" in workflow["jobs"]["oidc-diagnostic"]:
        raise ValueError("unexpected dependencies")
    for name, expected_if, expected_steps in (
        ("handoff", HANDOFF_IF, HANDOFF),
        ("oidc-diagnostic", "${{ inputs.oidc_diagnostic }}", DIAGNOSTIC),
    ):
        job = workflow["jobs"][name]
        if (
            set(job)
            - {"if", "runs-on", "timeout-minutes", "permissions", "outputs", "steps", "needs"}
            or job.get("if") != expected_if
            or job.get("runs-on") != "ubuntu-24.04"
            or job.get("steps") != expected_steps
        ):
            raise ValueError("unexpected job or step")


def replay(workflow, diagnostic, context, fail_command=None):
    validate(workflow)
    repo = context.get("repository", CURRENT)
    reject = (
        repo != CURRENT
        or context.get("repository_id", "1474434141") != "1474434141"
        or context.get("ref", "refs/heads/main") != "refs/heads/main"
        or context.get("event", "workflow_dispatch") not in ("workflow_dispatch", "schedule")
        or not context.get("ref_protected", True)
    )
    steps = DIAGNOSTIC if diagnostic else HANDOFF
    actions = []
    failed = False
    with tempfile.TemporaryDirectory(prefix="handoff-replay-") as temp:
        root = Path(temp)
        (root / "proof").write_text("fixture")
        for command in ("node", "python3", "install"):
            stub = root / command
            stub.write_text(
                "#!/bin/sh\n[ ! -e /etc/passwd ] && [ ! -e /proc/net ] || exit 3\n"
                'printf "%s\\n" "$0 $*" >> /work/effects\n'
                'if [ "$*" = "$FAIL_COMMAND" ]; then exit 1; fi\n'
            )
            stub.chmod(0o755)

        def execute(command):
            return subprocess.run(
                [
                    "/usr/bin/bwrap",
                    "--unshare-all",
                    "--die-with-parent",
                    "--new-session",
                    "--clearenv",
                    "--ro-bind",
                    "/usr/lib",
                    "/usr/lib",
                    "--ro-bind",
                    "/usr/lib64",
                    "/usr/lib64",
                    "--symlink",
                    "usr/lib",
                    "/lib",
                    "--symlink",
                    "usr/lib64",
                    "/lib64",
                    "--dir",
                    "/bin",
                    "--ro-bind",
                    "/usr/bin/bash",
                    "/bin/bash",
                    "--symlink",
                    "bash",
                    "/bin/sh",
                    "--bind",
                    temp,
                    "/work",
                    "--chdir",
                    "/work",
                    "--setenv",
                    "PATH",
                    "/work",
                    "--setenv",
                    "FAIL_COMMAND",
                    fail_command or "",
                    "--setenv", "BUNDLE", "/work/proof",
                    "--setenv", "RUNNER_TEMP", "/work",
                    "--setenv", "GITHUB_RUN_ID", "12",
                    "--setenv", "GITHUB_RUN_ATTEMPT", "1",
                    "/bin/bash",
                    "-eu",
                    "-c",
                    command,
                ],
                capture_output=True,
                check=False,
            ).returncode

        for step in steps:
            if step is CONTEXT:
                if reject:
                    failed = execute(step["run"]) != 0
                continue
            if failed and step.get("if") != "always()":
                continue
            if step.get("if") == PUBLIC and context.get("event") != "schedule" and (
                    context.get("dry_run", True) or not (context.get("github_artifact") or context.get("independent"))):
                continue
            if "uses" in step:
                actions.append(step["uses"])
            elif execute(step["run"]) != 0:
                failed = True
        effects = root / "effects"
        calls = effects.read_text().splitlines() if effects.exists() else []
    return {"failed": failed, "actions": actions, "calls": calls}
