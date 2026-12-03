"""easyeditfs.images — where the two appliance images live, and which fs each serves.

    debian    ext4, xfs, btrfs     a Debian appliance with e2fsprogs, xfsprogs, btrfs-progs + easyvm-agent
    freebsd   ufs, ufs2, zfs       a FreeBSD appliance with newfs, zpool/zfs + easyvm-agent

Each image is TWO files published to ghcr (like the microvm disks): the root disk (`.raw.zst`) and the
kernel (`vmlinuz`/`kernel`). easyeditfs pulls them, boots qemu with the disk on /dev/vda and the target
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
REPO = os.environ.get("EASYEDITFS_REPOSITORY", "easydev-org/easyeditfs")

# fs -> (appliance, ghcr disk tag, kernel tag, kernel filename, append line)
IMAGES = {
    "ext4":  ("debian",  "easyeditfs-debian-disk",  "easyeditfs-debian-kernel",  "vmlinuz",
              "console=ttyS0 root=/dev/vda rw rootfstype=ext4"),
    "xfs":   ("debian",  "easyeditfs-debian-disk",  "easyeditfs-debian-kernel",  "vmlinuz",
              "console=ttyS0 root=/dev/vda rw rootfstype=ext4"),
    "btrfs": ("debian",  "easyeditfs-debian-disk",  "easyeditfs-debian-kernel",  "vmlinuz",
              "console=ttyS0 root=/dev/vda rw rootfstype=ext4"),
    "ufs":   ("freebsd", "easyeditfs-freebsd-disk", "easyeditfs-freebsd-kernel", "kernel",
              "console=ttyS0 root=/dev/vda rw"),
    "ufs2":  ("freebsd", "easyeditfs-freebsd-disk", "easyeditfs-freebsd-kernel", "kernel",
              "console=ttyS0 root=/dev/vda rw"),
    "zfs":   ("freebsd", "easyeditfs-freebsd-disk", "easyeditfs-freebsd-kernel", "kernel",
              "console=ttyS0 root=/dev/vda rw"),
}


def image_for(fs: str) -> dict:
    """Resolve the appliance image (disk + kernel paths) for a target filesystem, pulling if needed."""
    fs = fs.lower()
    if fs not in IMAGES:
        raise SystemExit("easyeditfs: no appliance for fs %r; known: %s"
                         % (fs, ", ".join(sorted(IMAGES))))
    appliance, disk_tag, kern_tag, kern_name, append = IMAGES[fs]
    return {"appliance": appliance, "disk_tag": disk_tag, "kernel_tag": kern_tag,
            "kernel_name": kern_name, "append": append}


def pull(appliance: str, work: pathlib.Path, *, token: str | None = None) -> tuple[pathlib.Path, pathlib.Path]:
    """Pull and unpack the appliance disk + kernel into `work`; return (disk.raw, kernel)."""
    from easyvm.oci import Registry  # only needed when actually pulling
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    disk_tag = "easyeditfs-%s-disk" % appliance
    kern_tag = "easyeditfs-%s-kernel" % appliance
    kern_name = "vmlinuz" if appliance == "debian" else "kernel"
    reg = Registry(REGISTRY, REPO, token=token or os.environ.get("GITHUB_TOKEN", ""))
    raw = work / ("easyeditfs-%s.raw" % appliance)
    if not raw.exists():
        packed = work / (disk_tag + ".raw.zst")
        reg.pull(disk_tag, packed)
        subprocess.run(["zstd", "-d", "-q", "-f", "--sparse", str(packed), "-o", str(raw)], check=True)
    kernel = work / kern_name
    if not kernel.exists():
        reg.pull(kern_tag, kernel)
    return raw, kernel