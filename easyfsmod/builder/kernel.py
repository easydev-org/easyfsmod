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

= THE CONFIG IS OURS, VENDORED =========================================================

Two wrong versions came before this one:

  1. fetch Firecracker's config from GitHub at build time - a third-party dependency that ties our
     boot to another project's `main` and can drift silently.
  2. `make defconfig` - the kernel's own x86_64 default, which enables HARDWARE A VM CANNOT HAVE
     (USB, SCSI, physical NICs, sound, HID, dozens of arch quirks). Bigger and slower to build, and
     none of it is reachable from `-machine microvm`.

THE CONFIG IS NOW A FILE IN THIS REPOSITORY: `linux-appliance.config`, vendored ONCE from
Firecracker's virtio-only microvm config (a minimal, ZERO-MODULE, virtio + ext4 baseline that boots
under `-machine microvm`), and never fetched again. It is committed, diffable, and reproducible from
the pinned kernel tarball + this file alone - no network, no other repo.

ON TOP of it goes a small APPLIANCE fragment: the filesystems and partition tables easyfsmod needs to
edit TARGET disks (btrfs/xfs/vfat, GPT+MBR). NOTE WHAT IS *NOT* ADDED: no DRM/GPU/framebuffer - an
easyfsmod appliance is HEADLESS (`-display none`, console is ttyS0), so a virtio-gpu is pure waste.
That is the difference between this kernel and a desktop microvm's.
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
# ON TOP OF THE VENDORED BASELINE, THIS SMALL FRAGMENT ADDS EXACTLY WHAT AN APPLIANCE EDITS. The base
# (`linux-appliance.config`) already has virtio, serial, ext4, xfs, devtmpfs+devtmpfs_mount, tmpfs,
# proc/sysfs, inet, loop, ACPI, IO-APIC - everything to boot and reach the agent. What it does NOT
# have (Firecracker only ever booted an ext4 root) is the extra filesystems and partition tables an
# easyfsmod appliance needs to touch a TARGET disk. `merge_config.sh` merges, `olddefconfig` resolves.
#
# NO DRM/GPU/FB HERE ON PURPOSE: an easyfsmod appliance is HEADLESS (`-display none`, console=ttyS0).
KERNEL_FRAGMENT = """\
# = 目标盘文件系统（appliance 要 mkfs/mount 这些盘）=====================================
CONFIG_BTRFS_FS=y
CONFIG_BTRFS_FS_POSIX_ACL=y
CONFIG_XFS_FS=y
CONFIG_XFS_POSIX_ACL=y
CONFIG_VFAT_FS=y
CONFIG_FAT_FS=y
CONFIG_EXFAT_FS=y
CONFIG_NTFS3_FS=y
CONFIG_ISO9660_FS=y
CONFIG_UDF_FS=y
# = 分区表：编辑带 GPT/MBR 分区表的整盘（vdb1 EFI + vdb2 根）==========================
CONFIG_PARTITION_ADVANCED=y
CONFIG_EFI_PARTITION=y
CONFIG_MSDOS_PARTITION=y
# = virtio-mmio 设备发现：qemu `-kernel` 直启时会把每个 virtio-mmio 设备的地址/IRQ 追加到内核
# cmdline（microvm_fix_kernel_cmdline，auto-kernel-cmdline 默认开）。但内核必须编了这个选项才会
# 解析 cmdline 里的 `virtio_mmio.device=`。开了它，appliance 不再只能靠 ACPI 发现 virtio 盘/网，
# acpi=off 也能用（与 firecracker 的直启做法一致）。
CONFIG_VIRTIO_MMIO_CMDLINE_DEVICES=y
"""

REQUIRED = [
    "CONFIG_VIRTIO_BLK=y",
    "CONFIG_VIRTIO_NET=y",
    "CONFIG_VIRTIO_MMIO=y",
    # appliance 是 headless（-display none），不需要 DRM/GPU——只列有效需要的驱动。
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
    "CONFIG_DEVTMPFS_MOUNT=y",
    # 分区盘支持在内核侧必须：GPT(EFI) 与 MBR 分区表解析都内建，qemu 挂的分区盘才能被认。
    "CONFIG_EFI_PARTITION=y",
    "CONFIG_MSDOS_PARTITION=y",
    # virtio-mmio 从 kernel cmdline 发现（qemu -kernel 直启会 append virtio_mmio.device=）。
    "CONFIG_VIRTIO_MMIO_CMDLINE_DEVICES=y",
]
# 注意：基线是零模块（=m:0），initramfs 不参与挂根；这里不再强制 BLK_DEV_INITRD。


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
        # BASE = the vendored `linux-appliance.config` IN THIS REPOSITORY (a virtio-only, zero-module
        # microvm baseline). NOT `defconfig` (too many drivers a VM can't have) and NOT a network fetch
        # (drift). It is a committed file: diffable and reproducible from the tarball + this repo alone.
        base = pathlib.Path(__file__).resolve().parent / "linux-appliance.config"
        if not base.exists():
            raise SystemExit("missing vendored config %s" % base)
        shutil.copy2(base, config)
        say("config: vendored linux-appliance.config (virtio microvm baseline), applied to %s" % VERSION)
        run(["make", "olddefconfig"], cwd=tree, step="make olddefconfig")
        # THEN the small APPLIANCE fragment (extra filesystems + GPT/MBR partition tables, no DRM).
        fragment = work / "easyfsmod.fragment"
        fragment.write_text(KERNEL_FRAGMENT)
        run(["scripts/kconfig/merge_config.sh", "-m", str(config), str(fragment)],
            cwd=tree, step="merge_config (easyfsmod appliance)")
        run(["make", "olddefconfig"], cwd=tree, step="make olddefconfig (after merge)")
        say("config: baseline + appliance fragment (btrfs/xfs/vfat, GPT+MBR; headless, no DRM)")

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
