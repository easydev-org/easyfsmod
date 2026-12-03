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

= THE CONFIG IS OURS, NOT FIRECRACKER'S ================================================

An earlier version fetched Firecracker's `microvm-kernel-ci-x86_64-6.18.config` from GitHub at build
time. That is a third-party dependency this repository does not need: it ties our appliance kernel to
another project's choices, and a change on their `main` could silently change our boot. So the base
is now `make defconfig` (the kernel SOURCE's own x86_64 default - nothing external), and OUR fragment
below forces on exactly what easyfsmod's appliances need, all `=y` (built in, no initramfs).

A bzImage built this way mounts its root filesystem and both /dev block devices directly, with the
same virtio/ext4/btrfs/xfs/devtmpfs the appliance uses - and the config is reproducible from a pinned
kernel tarball alone.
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
# SO THIS FRAGMENT IS COMPLETE, NOT A DELTA ON TOP OF SOMEONE ELSE'S CONFIG. The base is `make
# defconfig` (the kernel source's own x86_64 default - nothing external), and this fragment turns on
# EXACTLY what an easyfsmod appliance needs, all `=y` (built in, so no initramfs and the kernel
# mounts its own root and its /dev/vdb target directly).
#
# `merge_config.sh` is the kernel's own tool: it merges this fragment over the defconfig base and
# resolves conflicts, then `olddefconfig` fills any option 7.3 renamed or added. The whole config is
# therefore reproducible from the pinned kernel tarball + this file - no firecracker, no microvm.
KERNEL_FRAGMENT = """\
# = 串口控制台（qemu -serial → ttyS0；没有它启动无任何输出）==================================
CONFIG_SERIAL_8250=y
CONFIG_SERIAL_8250_CONSOLE=y
CONFIG_TTY=y
CONFIG_VT=y
CONFIG_UNIX98_PTYS=y
# = virtio：microvm 的盘/网/GPU 都挂在 virtio-mmio（-machine microvm, pcie=off）=============
CONFIG_VIRTIO=y
CONFIG_VIRTIO_MMIO=y
CONFIG_VIRTIO_BLK=y
CONFIG_VIRTIO_NET=y
CONFIG_VIRTIO_PCI=y
CONFIG_VIRTIO_BALLOON=y
# = 块层 + 分区表（GPT/MBR），分区盘支持在内核侧必须 =====================================
CONFIG_BLOCK=y
CONFIG_BLK_DEV=y
CONFIG_PARTITION_ADVANCED=y
CONFIG_EFI_PARTITION=y
CONFIG_MSDOS_PARTITION=y
CONFIG_BLK_DEV_LOOP=y
# = devtmpfs：内核自动在 /dev 建块设备（含分区）节点，无需 udev/mdev =======================
CONFIG_DEVTMPFS=y
CONFIG_DEVTMPFS_MOUNT=y
CONFIG_TMPFS=y
# = 文件系统：appliance 要 mkfs/mount 目标盘（ext4/btrfs/xfs），全部内建 ==================
CONFIG_EXT4_FS=y
CONFIG_EXT4_FS_POSIX_ACL=y
CONFIG_BTRFS_FS=y
CONFIG_BTRFS_FS_POSIX_ACL=y
CONFIG_XFS_FS=y
CONFIG_XFS_POSIX_ACL=y
# Windows 盘与只读镜像，也让 appliance 能挂（future-proof，成本几 MB）：
CONFIG_VFAT_FS=y
CONFIG_FAT_FS=y
CONFIG_EXFAT_FS=y
CONFIG_NTFS3_FS=y
CONFIG_ISO9660_FS=y
CONFIG_UDF_FS=y
# = 显示：desktop microvm 的控制台就是 virtio-gpu 的扫描输出（无它则黑屏）==================
CONFIG_DRM=y
CONFIG_DRM_VIRTIO_GPU=y
CONFIG_FB=y
CONFIG_FRAMEBUFFER_CONSOLE=y
CONFIG_DRM_FBDEV_EMULATION=y
# = 基础：EFI stub / 文件描述符 / 网络栈 ==================================================
CONFIG_BLK_DEV_INITRD=y
CONFIG_EFI=y
CONFIG_INET=y
CONFIG_PROC_FS=y
CONFIG_SYSFS=y
CONFIG_DEVTMPFS=y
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
    # 分区盘支持在内核侧必须：GPT(EFI) 与 MBR 分区表解析都内建，qemu 挂的分区盘才能被认。
    "CONFIG_EFI_PARTITION=y",
    "CONFIG_MSDOS_PARTITION=y",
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
        # BASE = the kernel source's OWN x86_64 default. NOTHING external is downloaded: no
        # firecracker config, no microvm repo. `make defconfig` is reproducible from the tarball alone.
        run(["make", "defconfig"], cwd=tree, step="make defconfig")
        say("config: kernel source defconfig base for %s (no external config)" % VERSION)
        # THEN OUR COMPLETE FRAGMENT ON TOP: every virtio / fs / partition / devtmpfs option the
        # appliance needs, all =y. `merge_config.sh` merges and resolves conflicts.
        fragment = work / "easyfsmod.fragment"
        fragment.write_text(KERNEL_FRAGMENT)
        run(["scripts/kconfig/merge_config.sh", "-m", str(config), str(fragment)],
            cwd=tree, step="merge_config (easyfsmod appliance)")
        run(["make", "olddefconfig"], cwd=tree, step="make olddefconfig (after merge)")
        say("config: defconfig + easyfsmod appliance fragment (virtio/fs/partition/devtmpfs)")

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
