"""Validate the untrusted dispatch inputs before using them."""

import importlib.util
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
KERNEL = re.compile(r"([0-9]+(?:\.[0-9]+)*)-([0-9][A-Za-z0-9._+~]*\.fc46)\.x86_64")


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


assembler = load("assemble-local-candidate")
notices = load("source-and-notices")


def validate_target(raw):
    target = assembler.load_identity(raw)
    assembler.validate_identity(target, assembler.TARGET)
    if (target["architecture"] != "x86_64" or not target["version"].startswith("46.")
            or not KERNEL.fullmatch(target["kernel"])):
        raise ValueError("expected an x86_64 Fedora 46 workstation and kernel")
    return target


def kernel_url(kernel):
    match = KERNEL.fullmatch(kernel)
    if not match:
        raise ValueError("invalid Fedora 46 kernel")
    version, release = match.groups()
    return (f"https://kojipkgs.fedoraproject.org/packages/kernel/{version}/{release}"
            f"/data/signed/91211fce/x86_64/kernel-devel-{kernel}.rpm")


def validate_kernel_url(url, kernel):
    if url != kernel_url(kernel):
        raise ValueError("invalid kernel-devel URL")
    return url


def validate_pins(raw):
    pins = notices.repo_pins() | {
        "NVIDIA-acknowledgements.html": "f09d27be287d8cd9185dbc928a0ee710f5ad933f461d6d5b1fc8cfc0d9099000",
        "NVIDIA-supported-gpus-LICENSE": "e14ea9d08a233060042b0f66131fb46aff3f5f96359256797c49cc33f75211c5",
        "kernel-open-COPYING": "d8e96d29bc323000e7ba56102d77c88226a7a3d0d94e2081cb4b071ae9de4a06",
    }
    if raw != "" and notices.load_pins_json(raw) != pins:
        raise ValueError("unexpected hosted notice pins")
    return notices.validate_pins(pins)


def producer(env):
    workflow = ".github/workflows/nvidia-open-handoff.yml"
    if (
        env["GITHUB_WORKFLOW_REF"]
        != f"luminusOS/system-extensions/{workflow}@refs/heads/main"
    ):
        raise ValueError("unexpected workflow context")
    result = {
        "repository": env["GITHUB_REPOSITORY"],
        "commit": env["GITHUB_SHA"],
        "workflow": workflow,
        "run_id": int(env["GITHUB_RUN_ID"]),
        "attempt": int(env["GITHUB_RUN_ATTEMPT"]),
    }
    assembler.validate_identity(result, assembler.PRODUCER)
    if result["repository"] != "luminusOS/system-extensions":
        raise ValueError("unexpected repository")
    return result
