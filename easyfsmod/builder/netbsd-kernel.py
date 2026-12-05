#!/usr/bin/env python3
"""easyfsmod — BUILD THE NETBSD APPLIANCE KERNEL (`netbsd-MICROVM`) BY CROSS-COMPILING ON LINUX.

NetBSD's `build.sh` runs on a non-NetBSD host: it first builds the `nb*` toolchain on this Linux
machine, then cross-compiles the target kernel. No root, nothing installed into the host.

    ./build.sh -m amd64 -U -u -O <obj> tools            # nb* tools on the HOST
    ./build.sh -m amd64 -U -u -O <obj> kernel=MICROVM   # the kernel with those tools

THE SOURCE IS FOUR TARBALLS (NetBSD splits by component; build.sh needs pieces from several):

    src.tgz        build.sh, tools/, the userland
    sharesrc.tgz   share/mk (missing -> "src/share/mk is missing")
    gnusrc.tgz     external/gpl3/binutils (missing -> "Cannot open .../config")
    syssrc.tgz     sys/ AND usr.bin/config  (missing -> "Cannot open .../usr.bin/config/Makefile")

`MICROVM` is a stripped-down amd64 config: NO PCI, virtio over MMIO, ACPI disabled - exactly what qemu
`-machine microvm,acpi=off` provides. The output is bootable with qemu's `-kernel` (PVH, no firmware).

The root filesystem is `netbsd.py`'s job (from the release sets); this script only produces the kernel.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys
import urllib.request

VERSION = os.environ.get("NETBSD_VERSION", "11.1")
MIRROR = os.environ.get("NETBSD_MIRROR", "https://cdn.netbsd.org/pub/NetBSD")
KERNEL_CONF = "EASYFSMOD"
KERNEL_CONF_SOURCE = pathlib.Path(__file__).resolve().parent / "netbsd-appliance.conf"
SOURCES = ["src.tgz", "sharesrc.tgz", "gnusrc.tgz", "syssrc.tgz"]


def say(msg: str) -> None:
    print("netbsd-kernel: %s" % msg, flush=True)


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


def run(argv: list[str], *, cwd: pathlib.Path | None = None, step: str) -> None:
    say("$ %s" % " ".join(argv[:7]))
    r = subprocess.run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-15:]
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, "\n".join(tail)))


def main() -> int:
    ap = argparse.ArgumentParser(prog="netbsd-kernel.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--jobs", type=int, default=0)
    a = ap.parse_args()
    work = pathlib.Path(a.work)
    work.mkdir(parents=True, exist_ok=True)
    jobs = a.jobs or (os.cpu_count() or 4)

    # --- 1. the four source tarballs -----------------------------------------------------
    src = work / "netbsd-src"
    srcdir = src / "usr/src"
    if not (srcdir / "build.sh").exists():
        src.mkdir(parents=True, exist_ok=True)
        for name in SOURCES:
            tar = fetch("%s/NetBSD-%s/source/sets/%s" % (MIRROR, VERSION, name), work / name)
            say("unpacking %s" % name)
            run(["tar", "xzf", str(tar), "-C", str(src)], step="untar " + name)
    else:
        say("source tree already unpacked")
    if not (srcdir / "build.sh").exists():
        raise SystemExit("no build.sh in %s" % srcdir)
    for rel, why in (("share/mk/bsd.own.mk", "sharesrc.tgz"),
                     ("common/lib/libprop", "syssrc.tgz"),
                     ("external/gpl3/binutils", "gnusrc.tgz"),
                     ("sys/arch/amd64/conf/" + KERNEL_CONF, "syssrc.tgz (kernel config)")):
        if not (srcdir / rel).exists():
            raise SystemExit("%s is missing - %s did not unpack" % (rel, why))

    # place OUR kernel config (MICROVM.common + q35/USB device set) into the source tree
    conf = srcdir / "sys" / "arch" / "amd64" / "conf" / KERNEL_CONF
    if not conf.exists():
        import shutil as _sh
        _sh.copy2(KERNEL_CONF_SOURCE, conf)
        say("kernel config: %s from this repository" % KERNEL_CONF_SOURCE.name)

    obj = work / "netbsd-obj"
    # --- 2. cross-tools on this host -----------------------------------------------------
    if not list(obj.glob("tooldir.*")):
        say("building the nb* tools - about ten minutes")
        run(["./build.sh", "-m", "amd64", "-U", "-u", "-j%d" % jobs, "-O", str(obj), "tools"],
            cwd=srcdir, step="build.sh tools")
    tooldirs = list(obj.glob("tooldir.*"))
    if not tooldirs:
        raise SystemExit("no tooldir.* under %s after `build.sh tools`" % obj)
    if not (tooldirs[0] / "bin" / "nbmake-amd64").exists():
        raise SystemExit("no nbmake-amd64 in %s" % (tooldirs[0] / "bin"))

    # --- 3. the MICROVM kernel -----------------------------------------------------------
    say("building the %s kernel" % KERNEL_CONF)
    run(["./build.sh", "-m", "amd64", "-U", "-u", "-j%d" % jobs, "-O", str(obj),
         "kernel=" + KERNEL_CONF], cwd=srcdir, step="build.sh kernel=" + KERNEL_CONF)

    found = sorted(obj.glob("sys/arch/amd64/compile/%s/netbsd" % KERNEL_CONF))
    if not found:
        found = sorted(obj.glob("**/netbsd"), key=lambda p: p.stat().st_size, reverse=True)
    if not found:
        raise SystemExit("the kernel was not produced under %s" % obj)
    built = found[0]
    out = work / "netbsd-MICROVM"
    shutil.copy2(built, out)
    say("netbsd-MICROVM: %d MiB from %s" % (out.stat().st_size >> 20, built.relative_to(obj)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
