import hashlib
import importlib.util
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = "ghcr.io/luminusos/luminusos-workstation"
CANDIDATES = "ghcr.io/luminusos/luminusos-candidates"
PROJECT = "luminusOS/system-extensions"
PROJECT_ID = 1474434141
WORKFLOW = ".github/workflows/nvidia-open-handoff.yml"
ASSET_LIMITS = {"candidate.tar": 512 << 20, "candidate.bundle": 4 << 20}
INDEXES = {"application/vnd.oci.image.index.v1+json",
           "application/vnd.docker.distribution.manifest.list.v2+json"}
MANIFESTS = {"application/vnd.oci.image.manifest.v1+json",
             "application/vnd.docker.distribution.manifest.v2+json"}


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fetch = load("ci-fetch")
inputs = load("hosted-handoff-inputs")


def command(*args):
    return subprocess.check_output(args, timeout=120)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def checked_json(raw, expected):
    if len(raw) > 1 << 20 or "sha256:" + sha(raw) != expected:
        raise ValueError("Workstation digest mismatch")
    return json.loads(raw)


def workstation(candidate_ref=""):
    repo, key, ref = REPO, "luminusos.pub", f"{REPO}:testing-46"
    if candidate_ref:
        if not re.fullmatch(re.escape(CANDIDATES) + r"@sha256:[0-9a-f]{64}", candidate_ref):
            raise ValueError("expected the immutable candidate index")
        repo, key, ref = CANDIDATES, "candidate.pub", candidate_ref
    raw = command("skopeo", "inspect", "--raw", f"docker://{ref}")
    digest = "sha256:" + sha(raw)
    if candidate_ref and candidate_ref != f"{repo}@{digest}":
        raise ValueError("candidate index digest mismatch")
    command("cosign", "verify", "--key", str(HERE.parent / key), f"{repo}@{digest}")
    index = checked_json(raw, digest)
    if index.get("schemaVersion") != 2 or index.get("mediaType") not in INDEXES:
        raise ValueError("expected a signed Workstation index")
    matches = [m for m in index["manifests"] if m.get("platform", {}).get("os") == "linux"
               and m.get("platform", {}).get("architecture") == "amd64"]
    if len(matches) != 1 or matches[0].get("mediaType") not in MANIFESTS:
        raise ValueError("expected one linux/amd64 Workstation manifest")
    child = matches[0]["digest"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", child):
        raise ValueError("invalid platform digest")
    ref = f"docker://{repo}@{child}"
    manifest = checked_json(command("skopeo", "inspect", "--raw", ref), child)
    if manifest.get("schemaVersion") != 2 or manifest.get("mediaType") != matches[0]["mediaType"]:
        raise ValueError("unexpected Workstation manifest")
    config = checked_json(command("skopeo", "inspect", "--config", "--raw", ref),
                          manifest["config"]["digest"])
    labels = config["config"]["Labels"]
    version = labels["org.opencontainers.image.version"]
    kernel = labels["ostree.linux"]
    if (config.get("os") != "linux" or config.get("architecture") != "amd64"
            or labels.get("org.luminusos.core.fedora") != "46"
            or not re.fullmatch(r"46\.[0-9]{8}\.[1-9][0-9]*", version)
            or not inputs.KERNEL.fullmatch(kernel)):
        raise ValueError("invalid Workstation platform, version or kernel")
    return {"version": version, "manifest": child, "kernel": kernel, "architecture": "x86_64"}


def recipe_id(revision="HEAD"):
    ids = command("git", "rev-parse", f"{revision}:extensions/nvidia-open", f"{revision}:{WORKFLOW}").decode().splitlines()
    if len(ids) != 2 or not all(re.fullmatch(r"[0-9a-f]{40}", item) for item in ids):
        raise ValueError("invalid recipe or workflow revision")
    return sha(":".join(ids).encode())


def api(path):
    with urllib.request.urlopen("https://api.github.com/repos/" + path, timeout=30) as response:
        return json.loads(response.read(1 << 20))


def successful_run(tag, run_id):
    path = f"{PROJECT}/actions/runs/{run_id}"
    run = api(path)
    commit = run["head_sha"]
    if (run["id"] != run_id or run["run_attempt"] != 1 or run["status"] != "completed"
            or run["conclusion"] != "success" or run["event"] not in ("schedule", "workflow_dispatch")
            or run["head_branch"] != "main" or run["path"] != WORKFLOW
            or not re.fullmatch(r"[0-9a-f]{40}", commit)):
        return False
    for repo in (run["repository"], run["head_repository"]):
        if repo.get("id") != PROJECT_ID or repo.get("full_name") != PROJECT:
            return False
    if (command("git", "rev-parse", "--verify", f"refs/tags/{tag}").decode().strip() != commit
            or command("git", "merge-base", "HEAD", commit).decode().strip() != commit
            or not tag.endswith("-" + recipe_id(commit))):
        return False
    result = api(f"{path}/attempts/1/jobs?per_page=100")
    jobs = result["jobs"]
    if result["total_count"] != len(jobs):
        return False
    for name in ("discover", "handoff", "release"):
        matches = [job for job in jobs if job["name"] == name]
        if len(matches) != 1:
            return False
        job = matches[0]
        if (job["run_id"] != run_id or job["run_attempt"] != 1 or job["head_sha"] != commit
                or job["status"] != "completed" or job["conclusion"] != "success"):
            return False
    return True


def reusable(release, tag):
    origin = f"https://github.com/{PROJECT}/actions/runs/"
    match = re.fullmatch(re.escape(origin) + r"([1-9][0-9]{0,18})/attempts/1", (release["body"] or "").strip())
    assets = release["assets"]
    if (not match or int(match[1]) >= 2**63 or release["tag_name"] != tag or release["draft"] is not False
            or release["prerelease"] is not True or release["author"]["login"] != "github-actions[bot]"
            or sorted(a["name"] for a in assets) != sorted(ASSET_LIMITS)):
        return False
    for asset in assets:
        if (asset["state"] != "uploaded" or type(asset["id"]) is not int or not 0 < asset["id"] < 2**63
                or type(asset["size"]) is not int or not 0 < asset["size"] <= ASSET_LIMITS[asset["name"]]
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", asset["digest"])):
            return False
    return successful_run(tag, int(match[1]))


def existing(tag):
    try:
        release = api(f"{PROJECT}/releases/tags/{tag}")
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        error.close()
        return False
    message = f"Cannot reuse {tag}; inspect the tag, release assets and first workflow attempt before retrying"
    try:
        if reusable(release, tag):
            return True
    except (KeyError, TypeError, OSError, subprocess.CalledProcessError) as error:
        raise ValueError(message) from error
    raise ValueError(message)


def rpm_digest(url):
    opener = urllib.request.build_opener(load("hosted-handoff-run").SameOriginRedirect())
    with opener.open(url, timeout=60) as response:
        raw = response.read(fetch.KERNEL_DEVEL_LIMIT + 1)
    if not 0 < len(raw) <= fetch.KERNEL_DEVEL_LIMIT:
        raise ValueError("invalid kernel-devel size")
    return sha(raw)


def driver_version():
    driver = json.loads(fetch.MANIFEST.read_text())["driver_version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", driver) or driver != inputs.notices.DRIVER_VERSION:
        raise ValueError("driver and recipe pins disagree")
    return driver


def check_upstream():
    def numbers(value):
        return tuple(map(int, value.split(".")))

    approved = driver_version()
    try:
        tags = api("NVIDIA/open-gpu-kernel-modules/tags?per_page=30")
        newest = max((t["name"] for t in tags if re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){2}", t["name"])),
                     key=numbers)
    except (KeyError, OSError, TypeError, ValueError):
        print("::warning::Cannot check upstream NVIDIA tags; using the approved recipe")
        return
    if numbers(newest) > numbers(approved):
        print(f"::warning::Review NVIDIA {newest}; continuing with the approved {approved} recipe")


def discover(candidate_ref=""):
    target = workstation(candidate_ref)
    tag = f"nvidia-open-{driver_version()}-{target['manifest'][7:]}-{recipe_id()}"
    if existing(tag):
        print(f"Already published: https://github.com/{PROJECT}/releases/tag/{tag}")
        return {"exists": "true"}
    kernel = target["kernel"]
    url = inputs.kernel_url(kernel)
    target["kernel_devel_sha256"] = rpm_digest(url)
    raw = json.dumps(target, sort_keys=True, separators=(",", ":"))
    inputs.validate_target(raw)
    return {"tag": tag, "target": raw, "url": url,
            "title": f"NVIDIA {driver_version()} for Workstation {target['version']} ({kernel})"}


def main(env):
    if env["GITHUB_RUN_ATTEMPT"] != "1" or any(
        env.get(name) for name in ("TARGET_JSON", "KERNEL_DEVEL_URL", "NOTICE_PINS_JSON")
    ):
        raise ValueError("independent builds require a fresh run without supplied inputs")
    check_upstream()
    values = discover(env.get("CANDIDATE_REF", ""))
    with Path(env["GITHUB_OUTPUT"]).open("a", encoding="ascii") as output:
        for name, value in values.items():
            if not value.isprintable():
                raise ValueError("invalid discovery output")
            print(f"{name}={value}", file=output)


if __name__ == "__main__":
    main(os.environ)
