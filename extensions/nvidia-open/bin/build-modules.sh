#!/usr/bin/env bash
set -euo pipefail
umask 077

die() { printf '%s\n' "$*" >&2; exit 1; }

[[ $# -eq 3 || $# -eq 4 || ( $# -eq 5 && $4 == --target-json ) ]] ||
    die "Usage: bash $0 OPEN_SOURCE_ARCHIVE KERNEL_DEVEL_RPM SCRATCH_DIRECTORY [KERNEL_RELEASE | --target-json TARGET_JSON]"
[[ $EUID -ne 0 && $(uname -m) == x86_64 ]] ||
    die "Build as an unprivileged user on x86_64"
[[ -f $1 && -f $2 ]] || die "Expected existing source and kernel-devel files"
if ! scratch=$(realpath -e -- "$3") ||
    [[ ! -d $scratch || ! -O $scratch || $(stat -c '%a' -- "$scratch") != 700 ]]; then
    die "scratch must be an owned directory with mode 0700"
fi

version=620.85.02
kernel=${4-7.4.0-59.fc46.x86_64}
source_sha=afdbd06c129d83834caee49d9764ac8fe0afb2dd07e6030db776ef18befaad58
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
job=$(mktemp -d -- "$scratch/nvidia-modules.XXXXXXXX")
complete=0
work=
cleanup() {
    if [[ -n $work ]]; then
        rm -rf -- "$work"
    fi
    if (( ! complete )); then
        rm -rf -- "$job"
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

build_path="$job/work"
if [[ ${NVIDIA_ISOLATED_BUILD:-0} == 1 ]]; then
    # Kernel WARN sites retain absolute header paths even with -ffile-prefix-map.
    build_path=/work/module-build
fi
mkdir -m 0700 -- "$build_path"
work=$build_path
cp -- "$1" "$work/source.tar.gz"
cp -- "$2" "$work/kernel-devel.rpm"
cd -- "$work"
printf '%s  source.tar.gz\n' "$source_sha" | sha256sum --status -c - ||
    die "source SHA-256 mismatch"
if [[ $# -eq 5 ]]; then
    kernel=$(python3 "$script_dir/kernel-pin.py" --target-json "$5" "$work/kernel-devel.rpm") ||
        die "workstation target or kernel-devel identity refused"
else
    python3 "$script_dir/kernel-pin.py" "$kernel" "$work/kernel-devel.rpm" ||
        die "kernel target or kernel-devel pin refused"
fi
for tool in gcc g++ make rpm2cpio cpio tar modinfo; do
    command -v "$tool" >/dev/null || die "Missing module build tool: $tool"
done

# cpio stops at the trailer. Drain RPM padding so rpm2cpio can finish without SIGPIPE.
rpm2cpio kernel-devel.rpm | { cpio -idmu --quiet && cat >/dev/null; }
tar -xf source.tar.gz
source_dir="$work/open-gpu-kernel-modules-$version"
kernel_dir="$work/usr/src/kernels/$kernel"
[[ -f $kernel_dir/Module.symvers && -f $source_dir/Makefile ]] ||
    die "Pinned inputs did not provide the expected build tree"
LC_ALL=C make -C "$source_dir" -j6 modules SYSSRC="$kernel_dir" SYSOUT="$kernel_dir" \
    NV_BUILD_USER=builder NV_BUILD_HOST=luminusos DATE='date -u -d @1795957006' >&2

mkdir -- "$work/unsigned"
modules=(nvidia.ko nvidia-modeset.ko nvidia-drm.ko nvidia-uvm.ko)
for module in "${modules[@]}"; do
    path="$source_dir/kernel-open/$module"
    [[ -f $path && ! -L $path ]] || die "Missing regular module: $module"
    vermagic=$(modinfo -F vermagic "$path")
    module_version=$(modinfo -F version "$path")
    signer=$(modinfo -F signer "$path")
    [[ ${vermagic%% *} == "$kernel" && $module_version == "$version" && -z $signer ]] ||
        die "Unexpected version, kernel or signer: $module"
    install -m 0644 -- "$path" "$work/unsigned/$module"
done
(
    cd -- "$work/unsigned"
    sha256sum "${modules[@]}" > SHA256SUMS
)
if [[ $# -eq 5 ]]; then
    python3 "$script_dir/module-receipt.py" --driver-version "$version" "$5" "$work/unsigned"
fi
mv -- "$work/unsigned" "$job/candidate"
complete=1
printf '%s\n' "$job/candidate"
