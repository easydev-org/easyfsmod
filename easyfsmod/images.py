"""easyfsmod.images — where the two appliance images live, and which fs each serves.

    debian    ext4, xfs, btrfs     a Debian appliance with e2fsprogs, xfsprogs, btrfs-progs + easyvm-agent
    freebsd   ufs, ufs2, zfs       a FreeBSD appliance with newfs, zpool/zfs + easyvm-agent

Each image is TWO files published to ghcr (like the microvm disks): the root disk (`.raw.zst`) and the
kernel (`vmlinuz`/`kernel`). easyfsmod pulls them, boots qemu with the disk on /dev/vda and the target
on /dev/vdb, and drives the agent inside.

FREEBSD, NOT NETBSD, FOR THE BSD APPLIANCE: only FreeBSD's base system carries ZFS (`zpool`/`zfs` in
/sbin). NetBSD has no ZFS at all, so a NetBSD appliance could not edit a zfs target. UFS2 is identical
on both (same makefs/newfs), so FreeBSD covers every BSD filesystem in one image.
"""
from __future__ import annotations

import os
import pathlib
import subprocess

REGISTRY = "ghcr.io"
REPO = os.environ.get("EASYFSMOD_REPOSITORY", "easydev-org/easyfsmod")

# fs -> (appliance, ghcr disk tag, kernel tag, kernel filename, append line)
IMAGES = {
    "ext4":  ("debian",  "easyfsmod-debian-disk",  "easyfsmod-debian-kernel",  "vmlinuz",
              "console=ttyS0 root=/dev/vda rw rootfstype=ext4"),
    "xfs":   ("debian",  "easyfsmod-debian-disk",  "easyfsmod-debian-kernel",  "vmlinuz",
              "console=ttyS0 root=/dev/vda rw rootfstype=ext4"),
    "btrfs": ("debian",  "easyfsmod-debian-disk",  "easyfsmod-debian-kernel",  "vmlinuz",
              "console=ttyS0 root=/dev/vda rw rootfstype=ext4"),
    "ufs":   ("freebsd", "easyfsmod-freebsd-disk", "easyfsmod-freebsd-kernel", "kernel",
              "console=ttyS0 root=/dev/vda rw"),
    "ufs2":  ("freebsd", "easyfsmod-freebsd-disk", "easyfsmod-freebsd-kernel", "kernel",
              "console=ttyS0 root=/dev/vda rw"),
    "zfs":   ("freebsd", "easyfsmod-freebsd-disk", "easyfsmod-freebsd-kernel", "kernel",
              "console=ttyS0 root=/dev/vda rw"),
}


def image_for(fs: str) -> dict:
    """Resolve the appliance image (disk + kernel paths) for a target filesystem, pulling if needed."""
    fs = fs.lower()
    if fs not in IMAGES:
        raise SystemExit("easyfsmod: no appliance for fs %r; known: %s"
                         % (fs, ", ".join(sorted(IMAGES))))
    appliance, disk_tag, kern_tag, kern_name, append = IMAGES[fs]
    return {"appliance": appliance, "disk_tag": disk_tag, "kernel_tag": kern_tag,
            "kernel_name": kern_name, "append": append}


def pull(appliance: str, work: pathlib.Path, *, token: str | None = None) -> tuple[pathlib.Path, pathlib.Path]:
    """Pull and unpack the appliance disk + kernel into `work`; return (disk.raw, kernel).

    = 本地预置优先（离线运行时镜像用）======================================================
    若设了 EASYFSMOD_APPLIANCE_DIR（运行时容器镜像把 debian appliance 盘+内核预置在这里），直接用它，
    不联网拉 ghcr——镜像开箱即用、完全离线。
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    kern_name = "vmlinuz" if appliance == "debian" else "kernel"
    preset = os.environ.get("EASYFSMOD_APPLIANCE_DIR")
    if preset:
        pdir = pathlib.Path(preset) / appliance
        praw = pdir / ("easyfsmod-%s.raw" % appliance)
        pkern = pdir / kern_name
        if praw.exists() and pkern.exists():
            return praw, pkern
        raise SystemExit("EASYFSMOD_APPLIANCE_DIR set but %s missing disk/kernel" % pdir)

    from easyvm.oci import Registry  # only needed when actually pulling
    disk_tag = "easyfsmod-%s-disk" % appliance
    kern_tag = "easyfsmod-%s-kernel" % appliance
    reg = Registry(REGISTRY, REPO, token=token or os.environ.get("GITHUB_TOKEN", ""))
    raw = work / ("easyfsmod-%s.raw" % appliance)
    if not raw.exists():
        # `oci.pull` 对 `.zst` 层会自动解压（zstd -d --sparse），并把解压后的文件放到去掉 `.zst` 的名字。
        # 所以目标名给成 `<disk_tag>.raw.zst`，pull 返回的是 `<disk_tag>.raw`（已解压的稀疏 raw），
        # 不要再 zstd -d 一次（那会报 unsupported format）。
        staged = work / (disk_tag + ".raw.zst")
        got = reg.pull(disk_tag, staged)   # 返回解压后的路径
        got = pathlib.Path(got)
        if got != raw:
            got.rename(raw)
    kernel = work / kern_name
    if not kernel.exists():
        reg.pull(kern_tag, kernel)
    return raw, kernel