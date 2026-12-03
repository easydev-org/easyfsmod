#!/usr/bin/env python3
"""easyvm — BUILD THE MICROVM KERNEL FROM SOURCE, ONCE, AND PUBLISH IT.

    python3 .github/kernel.py --work /work

= WHY A KERNEL WE BUILD, INSTEAD OF ONE A PACKAGE MANAGER INSTALLS ====================

A microvm's whole point is a small kernel that boots in about a second. A distribution's kernel
package is not that:

    linux-virt (alpine)   13 MiB,   `CONFIG_VIRTIO_PCI=y` but `VIRTIO_BLK=m` and `VIRTIO_NET=m`,
                                   so a guest needs an INITRAMFS to load its own disk driver.
    linux-generic (ubuntu) larger still, and it carries physical NICs, wifi, bluetooth, sensors -
                                   drivers a virtual machine can never have.

AND THE PACKAGE MANAGER ITSELF WAS THE PROBLEM. Installing a kernel package means running its
postinst, and that needs a /proc this container cannot mount:

    pacman  error: could not determine filesystem mount points
    dpkg    Can not open /etc/machine-id ... Function not implemented
    dpkg    posix_openpt (19: No such device)      (a pty for the postinst's log)

Three days of arch and ubuntu failures traced to those two sentences. A kernel built here has no
postinst: it is one file, and every reason to run a package manager inside a chroot disappears with
it.

= THE CONFIG IS FIRECRACKER'S, NOT OURS ================================================

`resources/guest_configs/microvm-kernel-ci-x86_64-6.18.config` is the configuration AWS runs in
production for Firecracker microVMs. MEASURED on it:

    CONFIG_VIRTIO_BLK=y      CONFIG_VIRTIO_MMIO=y      CONFIG_VIRTIO_PCI=y
    =m: 0                    <- ZERO MODULES. Every driver the guest needs is inside the image.

ZERO MODULES IS THE PROPERTY THAT MATTERS: no module means no initramfs, which means the kernel
mounts its root filesystem directly and the boot has that much less to do.

IT IS A 6.18 CONFIG APPLIED TO A 7.3 SOURCE. That is what `make olddefconfig` is for: it keeps every
choice the old file made and fills in only the options that did not exist. The alternative - writing
a config by hand - is a way to boot a black screen and spend a day finding out why.

= ONE ARTIFACT, FIVE DISTRIBUTIONS =====================================================

The kernel does not belong to a distribution. virtio-blk, virtio-net, virtio-gpu, ext4 and a serial
console are the same on alpine as on nixos, so this builds ONCE and every builder pulls it. The
rootfs is what differs, and that is the next stage's job.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import pathlib
import shutil
import subprocess
import sys
import urllib.request

# = THE VERSION IS PINNED, AND THE PIN IS THE POINT =====================================
#
# MEASURED on 2026-12-01: kernel.org's `v7.x/` carries 7.3 through 7.3.7, and 7.3.7 is the newest
# stable. It also matches what the distributions ship - archlinux's `linux` package is 7.3.6 - so a
# guest built on this kernel is not older than its own userland expects.
#
# `latest` WOULD BE WRONG HERE: a kernel is the one thing in a microvm that cannot be swapped after
# the boot, so "whatever is newest today" is a build that cannot be reproduced tomorrow.
VERSION = "7.3.7"
SOURCE_URL = "https://cdn.kernel.org/pub/linux/kernel/v7.x/linux-%s.tar.xz" % VERSION

# FIRECRACKER'S microvm CONFIG, at the newest version they publish (6.18 as of this writing).
# `olddefconfig` carries it forward to VERSION.
CONFIG_URL = ("https://raw.githubusercontent.com/firecracker-microvm/firecracker/main/"
              "resources/guest_configs/microvm-kernel-ci-x86_64-6.18.config")

# THE THINGS THIS KERNEL MUST HAVE, CHECKED IN THE BUILT .config RATHER THAN ASSUMED.
#
# EACH IS A MEASURED FAILURE FROM SOMEWHERE IN THIS REPOSITORY:
#   virtio_blk=y    `initramfs: /dev/vda never appeared` - the guest could not see its own disk
#   virtio_mmio=y   `-machine microvm` puts devices on MMIO, not PCIe (`pcie=off`)
#   virtio_gpu=y    a desktop microvm's console IS the GPU's scanout; without it, a black frame
#   ext4=y          the root filesystem is ext4 and nothing loads a module to read it
#   serial 8250=y   the console is a ttyS0 the daemon reads; without it there is no output at all
# = THE DESKTOP NEEDS A GPU, AND FIRECRACKER NEVER DID ==============================
#
# MEASURED against the Firecracker config: it has `# CONFIG_DRM is not set` and ZERO mentions of
# VIRTIO_GPU. Firecracker guests have no display - they are headless by design - so its config does
# not carry the DRM subsystem at all.
#
# THIS REPOSITORY DOES HAVE DESKTOPS. A microvm that runs GNOME or Plasma draws to a virtio-gpu, and
# the console a person watches IS that GPU's scanout. Without DRM the guest records a black frame and
# measures 0.7231 by `mean_brightness` - the exact number MEASURED on every one of arch's
# twenty-five desktops before `depmod` was fixed.
#
# SO THE FIRECRACKER CONFIG IS A FLOOR, NOT A CEILING, and this fragment is added ON TOP of it.
# `scripts/kconfig/merge_config.sh` is the kernel's own tool for exactly this: it takes the base
# .config and a fragment and resolves them together, warning about anything that conflicts.
DESKTOP_FRAGMENT = """\
CONFIG_DRM=y
CONFIG_DRM_VIRTIO_GPU=y
CONFIG_FB=y
CONFIG_FRAMEBUFFER_CONSOLE=y
CONFIG_DRM_FBDEV_EMULATION=y
# = 文件系统：appliance 要能挂载目标盘，所以 btrfs/xfs 必须内建 ======================
# 极简 microvm 内核原本只有 ext4；但 easyfsmod 的 debian appliance 要 mount btrfs/xfs 目标盘，
# 没有这两个文件系统，mkfs 出来的盘挂不上（Operation not supported）。全部 =y 内建（=m:0 不变）。
CONFIG_BTRFS_FS=y
CONFIG_BTRFS_FS_POSIX_ACL=y
CONFIG_XFS_FS=y
CONFIG_EXT4_FS=y
# Windows 盘与只读镜像，也让 appliance 能挂（future-proof，成本几 MB）：
CONFIG_VFAT_FS=y
CONFIG_FAT_FS=y
CONFIG_EXFAT_FS=y
CONFIG_NTFS3_FS=y
CONFIG_ISO9660_FS=y
CONFIG_UDF_FS=y
"""

REQUIRED = [
    "CONFIG_VIRTIO_BLK=y",
    "CONFIG_VIRTIO_NET=y",
    "CONFIG_VIRTIO_MMIO=y",
    "CONFIG_VIRTIO_PCI=y",
    # `DRM_VIRTIO_GPU`, NOT `VIRTIO_GPU`: the option was renamed in the DRM rework and 7.3 has no
    # `CONFIG_VIRTIO_GPU` at all. MEASURED on the built .config: `CONFIG_DRM_VIRTIO_GPU=y` and
    # `CONFIG_DRM_VIRTIO_GPU_KMS=y` are both set, which is the driver.
    "CONFIG_DRM_VIRTIO_GPU=y",
    "CONFIG_EXT4_FS=y",
    "CONFIG_BTRFS_FS=y",
    "CONFIG_XFS_FS=y",
    "CONFIG_VFAT_FS=y",
    "CONFIG_EXFAT_FS=y",
    "CONFIG_NTFS3_FS=y",
    "CONFIG_ISO9660_FS=y",
    "CONFIG_SERIAL_8250=y",
    "CONFIG_SERIAL_8250_CONSOLE=y",
    "CONFIG_DEVTMPFS=y",
    # 自动把 devtmpfs 挂到 /dev：内核识别到的每个块设备（含分区）都由内核自动建节点，无需 udev/mdev。
    # MEASURED：只 DEVTMPFS=y 不够——kernel 不会自动挂载，/dev 是空目录，运行中新建的分区 /dev/vdbN
    # 不存在（要 mknod）。DEVTMPFS_MOUNT=y 让内核在 init 前挂 devtmpfs，分区一被内核 scan 就出现节点。
    "CONFIG_DEVTMPFS_MOUNT=y",
    "CONFIG_BLK_DEV_INITRD=y",
]


def say(msg: str) -> None:
    print("kernel: %s" % msg, flush=True)


def fetch(url: str, dest: pathlib.Path) -> pathlib.Path:
    """Download `url` to `dest`, resuming nothing and never leaving a truncated final file."""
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
    """Run one program, and fail with ITS OWN words if it fails."""
    say("$ %s" % " ".join(argv[:4]))
    r = subprocess.run(argv, cwd=str(cwd) if cwd else None,
                       capture_output=True, text=True)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-12:]
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, "\n".join(tail)))


def check_config(config: pathlib.Path) -> None:
    """Read the .config back and prove the drivers are IN the kernel, not modules."""
    text = config.read_text(errors="replace")
    missing = [want for want in REQUIRED if want not in text.splitlines()]
    if missing:
        raise SystemExit("the built config is missing:\n  " + "\n  ".join(missing))
    modules = sum(1 for line in text.splitlines() if line.endswith("=m"))
    say("config check: %d required options present, %d module(s)" % (len(REQUIRED), modules))


def main() -> int:
    ap = argparse.ArgumentParser(prog="kernel.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--jobs", type=int, default=0, help="parallel make jobs (default: cpu count)")
    a = ap.parse_args()

    work = pathlib.Path(a.work)
    work.mkdir(parents=True, exist_ok=True)
    jobs = a.jobs or (os.cpu_count() or 4)

    # --- 1. the source and the config ----------------------------------------------------
    tarball = fetch(SOURCE_URL, work / ("linux-%s.tar.xz" % VERSION))
    tree = work / ("linux-%s" % VERSION)
    if not (tree / "Makefile").exists():
        say("unpacking %s" % tarball.name)
        run(["tar", "xJf", str(tarball), "-C", str(work)], step="untar")
    if not (tree / "Makefile").exists():
        raise SystemExit("no Makefile in %s - the unpack did not produce a kernel tree" % tree)

    # THE CONFIG IS RE-FETCHED ONLY WHEN THE TREE HAS NONE, so a rerun keeps the one that was
    # checked by `check_config` rather than silently starting over.
    config = tree / ".config"
    if not config.exists():
        upstream = fetch(CONFIG_URL, work / "microvm-kernel.config")
        shutil.copy2(upstream, config)
        say("config: Firecracker's microvm-kernel-ci-x86_64-6.18, applied to %s" % VERSION)
        # `olddefconfig` CARRIES THE OLD FILE FORWARD: every choice it made is kept, and only the
        # options that did not exist in 6.18 get their default. This is the one step that makes a
        # 6.18 config valid for a 7.3 kernel.
        run(["make", "olddefconfig"], cwd=tree, step="make olddefconfig")

        # AND THE DESKTOP'S GPU GOES ON TOP. `merge_config.sh` is the kernel's own merger; it is run
        # with the tree as its cwd so `scripts/kconfig/` resolves.
        fragment = work / "desktop.fragment"
        fragment.write_text(DESKTOP_FRAGMENT)
        run(["scripts/kconfig/merge_config.sh", "-m", str(config), str(fragment)],
            cwd=tree, step="merge_config (desktop GPU)")
        run(["make", "olddefconfig"], cwd=tree, step="make olddefconfig (after merge)")
        say("config: Firecracker microvm + DRM/virtio-gpu for the desktops")

    check_config(config)

    # --- 2. the image --------------------------------------------------------------------
    #
    # `bzImage` AND NOT `vmlinux`: qemu's `-kernel` takes bzImage on x86 and decompresses it itself,
    # so the artifact is compressed (about a third the size on disk) and there is no extra step.
    image = tree / "arch/x86/boot/bzImage"
    if not image.exists():
        say("building bzImage with %d job(s) - this is the slow part, five to eight minutes" % jobs)
        run(["make", "-j%d" % jobs, "bzImage"], cwd=tree, step="make bzImage")
    if not image.exists() or image.stat().st_size == 0:
        raise SystemExit("no bzImage was produced")

    out = work / "microvm-bzImage"
    shutil.copy2(image, out)
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    say("microvm-bzImage: %d MiB, sha256:%s" % (out.stat().st_size >> 20, digest[:16]))

    # --- 3. the two facts a boot needs, printed so the log carries them ------------------
    #
    # THE VERSION A bzImage REPORTS is what the guest will say in `uname -r`, and it is the only
    # way to tell a rebuilt artifact from a cached one.
    say("kernel release: %s" % (tree / "include/config/kernel.release").read_text().strip()
        if (tree / "include/config/kernel.release").exists() else "?")
    return 0


if __name__ == "__main__":
    sys.exit(main())
