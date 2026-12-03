#!/usr/bin/env python3
"""easyvm — BUILD THE FREEBSD MICROVM KERNEL ON A LINUX HOST, BY CROSS-COMPILING.

    python3 .github/freebsd-kernel.py --work /work

= FREEBSD SUPPORTS PVH, SO A MICROVM IS POSSIBLE - AND THAT WAS MEASURED ===============

An earlier reading of this repository concluded FreeBSD could not run as a microvm because its kernel
has no Linux boot protocol. THAT WAS WRONG, and the correction is in FreeBSD's own source:

    sys/amd64/conf/FIRECRACKER
        # FIRECRACKER -- kernel configuration file for Firecracker VM
        # ... It adds support for the Virtio MMIO bus, which Firecracker uses for exposing devices,
        # and legacy mptable ... Since Firecracker loads the kernel directly via the PVH boot
        # protocol, it bypasses the boot loader

and Firecracker's docs say the same in one line: "PVH boot mode is enabled by default in FreeBSD,
which has support for Firecracker starting with FreeBSD 14.0."

`-kernel` on qemu drives the same PVH entry, so this kernel boots with no firmware.

= THE CROSS-BUILD IS HARDER THAN NETBSD'S, AND THE REASON IS MEASURED ==================

NetBSD's `build.sh` was written for a non-NetBSD host. FreeBSD's makefiles were not:

    $ make -n kernel-toolchain
    Makefile:127: *** missing separator.  Stop.

GNU make cannot read them at all; `bmake` (Debian's package) can, and then:

    $ bmake -n kernel-toolchain
    Makefile.inc1: line 164: Unknown target amd64:x86_64.

because the target must be stated on the command line - `TARGET=amd64 TARGET_ARCH=amd64`. With both,
the build PLAN is produced and the first real step fails for the honest reason:

    /bin/sh: 1: config: not found

`config` is one of the tools `kernel-toolchain` BUILDS, so it does not exist yet. That is the same
shape as NetBSD's `nbmake`: the first phase makes the tools, the second uses them.

= THIS FILE IS THEREFORE TWO PHASES, AND THE FIRST IS THE RISKY ONE ====================

    1  `bmake kernel-toolchain`   builds config, clang, lld and the rest with the HOST's compiler
    2  `bmake buildkernel`        builds ONE kernel with those tools, `KERNCONF=FIRECRACKER`

PHASE 1 IS THE WHOLE DIFFICULTY. It compiles FreeBSD's own LLVM, which wants a C++ toolchain and a
few headers the runner may not have, and it is the part that has no analogue in NetBSD's build. When
it fails, the failure names a missing header or a compiler flag rather than anything about microvms.

= WHAT IT PRODUCES ====================================================================

    freebsd-kern.bin     the kernel, bootable with `-kernel` (PVH)

THE ROOT FILESYSTEM IS NOT THIS FILE'S JOB. FreeBSD's release sets are `base.txz` and `kernel.txz`;
`freebsd.py` puts them on a disk. This script makes the one artifact a distribution cannot provide
pre-built: the kernel with `FIRECRACKER`'s configuration.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys
import urllib.request

# THE VERSION IS PINNED. MEASURED on 2026-12-01: `download.freebsd.org/releases/VM-IMAGES/` carries
# 14.4, 14.5, 15.0 and 15.1 as RELEASE, and 15.2 only as BETA1/2/3/RC1 - so 15.1 is the newest
# STABLE, and 15.2 is not.
VERSION = os.environ.get("FREEBSD_VERSION", "15.1-RELEASE")
MIRROR = os.environ.get("FREEBSD_MIRROR", "https://download.freebsd.org/releases")

# ONE TARBALL, BECAUSE FREEBSD DOES NOT SPLIT ITS SOURCE THE WAY NETBSD DOES. 241 MiB compressed,
# and `sys/` comes with it - there is no separate `syssrc` to fetch.
SOURCE = "amd64/amd64/%s/src.txz"

# = `EASYFSMOD`, NOT `FIRECRACKER`, AND THE CONFIG FILE SAYS WHY =====================
#
# FreeBSD's `sys/amd64/conf/FIRECRACKER` was written for AWS FIRECRACKER, and it bakes that
# hypervisor's quirks into the kernel as `envvar` hints - because PVH bypasses the loader and there is
# no `loader.conf` to override them:
#
#     envvar hw.broken_txfifo="1"        "Firecracker seems to have a bug in its UART emulation"
#     options MPTABLE_LINUX_BUG_COMPAT   "Firecracker relies on these bugs"
#
# MEASURED on qemu's `-machine microvm`: that kernel boots, prints 30 lines, and STOPS at
#
#     ioapic0 <Version 2.0> irqs 0-23
#
# with no further output under every combination of `acpi=on/off`, `pic=on/off`, `-m 512/1024`, with
# and without `virtio-blk`. THE WORKAROUNDS ARE FOR A HYPERVISOR THIS IS NOT.
#
# So `easyfsmod/builder/freebsd-appliance.conf` is the same kernel with those two removed and the reasoning
# written beside each, and it is copied into the source tree at build time. Everything else - the
# virtio-MMIO bus, the ISA uart hint, `NO_LEGACY_PCIB`, `acpi.0.disabled` - is identical, because
# qemu's microvm and Firecracker agree on those.
KERNEL_CONF = "EASYFSMOD"
# THE CONFIG IS A FILE IN THIS REPOSITORY, not a string: it is 190 lines with comments and it is the
# difference between a guest that boots and one that stops at an ioapic line.
KERNEL_CONF_SOURCE = pathlib.Path(__file__).resolve().parent / "freebsd-appliance.conf"


def say(msg: str) -> None:
    print("freebsd-kernel: %s" % msg, flush=True)


def fetch(url: str, dest: pathlib.Path) -> pathlib.Path:
    if dest.exists() and dest.stat().st_size > 0:
        say("%s already present (%d MiB)" % (dest.name, dest.stat().st_size >> 20))
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    say("fetch %s" % url)
    with urllib.request.urlopen(url, timeout=1800) as r, open(part, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    part.rename(dest)
    say("%s: %d MiB" % (dest.name, dest.stat().st_size >> 20))
    return dest


def run(argv: list[str], *, cwd: pathlib.Path, step: str, env: dict[str, str]) -> None:
    """Run `bmake` with the target stated, and report ITS OWN words when it fails."""
    say("$ %s" % " ".join(argv[:5]))
    r = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-20:]
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, "\n".join(tail)))


def main() -> int:
    ap = argparse.ArgumentParser(prog="freebsd-kernel.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--jobs", type=int, default=0)
    a = ap.parse_args()

    work = pathlib.Path(a.work)
    work.mkdir(parents=True, exist_ok=True)
    jobs = a.jobs or (os.cpu_count() or 4)

    # --- 0. `bmake`, WITHOUT WHICH NOTHING HERE RUNS -------------------------------------
    #
    # GNU make cannot read FreeBSD's makefiles - MEASURED: `Makefile:127: *** missing separator`.
    # `bmake` is Debian's package for FreeBSD's make, and it is the only host prerequisite this
    # script adds.
    if shutil.which("bmake") is None:
        raise SystemExit("bmake is not installed; it is Debian/Ubuntu's package for FreeBSD's make, "
                         "and GNU make cannot read these makefiles (Makefile:127: missing separator)")

    # --- 1. the source ------------------------------------------------------------------
    src = work / "freebsd-src"
    srcdir = src / "usr/src"
    if not (srcdir / "Makefile").exists():
        tar = fetch("%s/%s" % (MIRROR, SOURCE % VERSION), work / "freebsd-src.txz")
        say("unpacking %s" % tar.name)
        # `tar -C` NEEDS THE DIRECTORY TO EXIST. MEASURED on run 46703331607:
        #     untar failed: tar: .../freebsd-src: Cannot open: No such file or directory
        src.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["tar", "xJf", str(tar), "-C", str(src)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit("untar failed: %s" % (r.stderr or "")[-500:])
    else:
        say("source tree already unpacked")
    # THE CONFIG IS COPIED IN FROM THIS REPOSITORY, every run, so an edit here takes effect.
    conf = srcdir / "sys" / "amd64" / "conf" / KERNEL_CONF
    if KERNEL_CONF_SOURCE.exists():
        conf.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(KERNEL_CONF_SOURCE, conf)
        say("config: %s from this repository" % KERNEL_CONF_SOURCE.name)
    if not conf.exists():
        raise SystemExit("no sys/amd64/conf/%s - the source tree is wrong for this version"
                         % KERNEL_CONF)
    say("kernel config: sys/amd64/conf/%s (%d lines)" % (KERNEL_CONF, len(conf.read_text().splitlines())))

    # = THE ONE SOURCE PATCH: PVH IS NOT SYNONYMOUS WITH XEN =============================
    #
    # qemu's `-machine microvm` starts a kernel through the PVH entry point, which FreeBSD
    # implements in `sys/x86/xen/pv.c` - and that file installs Xen's `early_delay` unconditionally.
    # qemu publishes no Xen shared-info page, so `xen_delay()` page-faults in
    # `pvclock_get_timecount()` before the kernel can finish booting. MEASURED on install run
    # 46771762814.
    #
    # The patch is a repository FILE applied with `patch(1)`, not a sed here, so a failed hunk is a
    # FAILED BUILD rather than a silently unpatched kernel (see the patch's own comment for the fix).
    patch_file = pathlib.Path(__file__).resolve().parent / "freebsd-appliance.patch"
    if patch_file.exists():
        applied = subprocess.run(["patch", "-p1", "-N", "-r", "-", "-i", str(patch_file)],
                                 cwd=str(srcdir), capture_output=True, text=True)
        # A hunk that already applied is not a failure (the tree is reused across phases); a hunk that
        # did not apply AND was not already applied is.
        if applied.returncode != 0 and "Reversed" not in (applied.stdout + applied.stderr) \
                and "previously applied" not in (applied.stdout + applied.stderr):
            raise SystemExit("the PVH patch did not apply:\n%s"
                             % ((applied.stdout or "") + (applied.stderr or ""))[-800:])
        say("patch: %s %s" % (patch_file.name,
                              "applied" if applied.returncode == 0 else "already applied"))

    obj = work / "freebsd-obj"
    # = THE TWO VARIABLES THAT MAKE GNU-HOST CROSS-BUILDING POSSIBLE =====================
    #
    # MEASURED: without them `bmake -n kernel-toolchain` answered `Unknown target amd64:x86_64`.
    # `MAKEOBJDIRPREFIX` keeps every generated file out of the source tree, which is what lets a
    # second run reuse the toolchain.
    env = dict(os.environ)
    env.update({
        "TARGET": "amd64",
        "TARGET_ARCH": "amd64",
        "MAKEOBJDIRPREFIX": str(obj),
        "KERNCONF": KERNEL_CONF,
        # FreeBSD's build wants a clean PATH ordering; `-j` parallelism is passed per invocation.
        "LC_ALL": "C",
    })

    # = 2. THE TOOLCHAIN IS GIVEN TO US, NOT BUILT HERE ==================================
    #
    # `kernel-toolchain` builds FreeBSD's own clang, lld and `config` and is THIRTY TO SIXTY MINUTES
    # - MEASURED on run 46725600731: the freebsd job started at 19:22 and published at 19:54,
    # thirty-two minutes, almost all of it that phase.
    #
    # SO IT IS ITS OWN STEP AND ITS OWN ARTIFACT (`.github/freebsd-toolchain.py`): one job builds and
    # publishes it, another pulls it and does nothing else. THIS SCRIPT IS THE SECOND KIND - it
    # requires the toolchain to be present and FAILS if it is not. There is no fallback that builds
    # one, because a build step that silently does thirty minutes of work is a build step whose time
    # nobody can predict.
    toolchain_marker = obj / ".easyvm-kernel-toolchain-done"
    if not toolchain_marker.exists():
        raise SystemExit(
            "the FreeBSD toolchain is not present at %s. This script builds a KERNEL and expects "
            "the toolchain to have been fetched by the step before it - see "
            ".github/freebsd-toolchain.py. There is no fallback on purpose: a fallback here would "
            "turn a missing artifact into a silent thirty-minute build." % obj)    # --- 3. phase 2: the FIRECRACKER kernel ---------------------------------------------
    # = 用 toolchain 的 legacy/bin（config/clang/lld），否则 buildkernel 报 "config: not found" ====
    # MEASURED: 容器里 buildkernel 报 `sh: config: not found` + `SYSTEM_COMPILER: libclang will be
    # built`——它没找到 kernel-toolchain 的产物。FreeBSD 的 buildkernel 从 PATH 里的 `config` 与
    # `WORLDTMP` 找工具。把 toolchain 解包出来的 `**/legacy/bin` 加进 PATH。
    legacy = sorted(obj.glob("**/legacy/bin"))
    if legacy:
        env["PATH"] = str(legacy[-1]) + ":" + env.get("PATH", os.environ.get("PATH", ""))
        say("PATH += %s" % legacy[-1])
    say("phase 2/2: buildkernel KERNCONF=%s" % KERNEL_CONF)
    run(["bmake", "-j%d" % jobs, "buildkernel", "KERNCONF=" + KERNEL_CONF], cwd=srcdir,
        step="bmake buildkernel", env=env)

    # THE KERNEL LANDS UNDER THE OBJECT PREFIX, at `.../sys/<CONF>/kernel`.
    found = sorted(obj.glob("**/sys/%s/kernel" % KERNEL_CONF))
    if not found:
        found = sorted(obj.glob("**/kernel"), key=lambda p: p.stat().st_size, reverse=True)
    if not found:
        raise SystemExit("no kernel was produced under %s" % obj)
    built = found[0]
    out = work / "freebsd-kern.bin"
    shutil.copy2(built, out)
    say("freebsd-kern.bin: %d MiB from %s" % (out.stat().st_size >> 20, built.relative_to(obj)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
