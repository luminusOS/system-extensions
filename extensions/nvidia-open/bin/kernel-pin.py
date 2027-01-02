import hashlib
import importlib.util
import os
import stat
import sys
from pathlib import Path

PINS = {
    "7.4.0-59.fc46.x86_64": "99e49991f439280aaf1e023f97d9335000480e18b4cb57a12a643cee3ff9e133",
}


def verify_digest(rpm, expected):
    try:
        fd = os.open(rpm, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise ValueError("cannot safely open kernel-devel RPM") from error
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size <= 0:
            raise ValueError("kernel-devel RPM must be a non-empty regular unlinked file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        after = os.fstat(fd)
        if (after.st_nlink != 1 or before.st_dev != after.st_dev or before.st_ino != after.st_ino
                or before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ctime_ns != after.st_ctime_ns):
            raise ValueError("kernel-devel RPM changed while hashing")
    finally:
        os.close(fd)
    if actual != expected:
        raise ValueError("kernel-devel SHA-256 mismatch")


def verify(kernel, rpm):
    if kernel not in PINS:
        raise ValueError("unsupported kernel target")
    verify_digest(rpm, PINS[kernel])


def verify_target(value, rpm):
    spec = importlib.util.spec_from_file_location(
        "assemble_local_candidate", Path(__file__).with_name("assemble-local-candidate.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    target = module.load_identity(value)
    module.validate_identity(target, module.TARGET)
    if (target["architecture"] != "x86_64" or not target["version"].startswith("46.")
            or not target["kernel"].endswith(".fc46.x86_64")):
        raise ValueError("unsupported target architecture or kernel")
    verify_digest(rpm, target["kernel_devel_sha256"])
    return target["kernel"]


if __name__ == "__main__":
    try:
        if len(sys.argv) == 4 and sys.argv[1] == "--target-json":
            print(verify_target(sys.argv[2], Path(sys.argv[3])))
        elif len(sys.argv) == 3:
            verify(sys.argv[1], Path(sys.argv[2]))
        else:
            raise ValueError("expected kernel target and kernel-devel RPM")
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
