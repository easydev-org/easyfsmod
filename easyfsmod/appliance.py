"""easyfsmod.appliance — which filesystem tools a target fs needs, and the mkfs line for it.

A FILESYSTEM IS MADE BY THE APPLIANCE THAT KNOWS IT, on the target block device:

    ext4   Linux   mkfs.ext4 -F /dev/vdb
    xfs    Linux   mkfs.xfs -f /dev/vdb
    btrfs  Linux   mkfs.btrfs -f /dev/vdb
    ufs    BSD     newfs -U /dev/vdb           (UFS2)
    ufs2   BSD     newfs -U /dev/vdb           (UFS2, explicit)
    zfs    BSD     zpool create -f tank /dev/vdb   (a pool, not a mount-on-device fs)

`newfs` and `zpool` are FreeBSD's, and a Linux appliance cannot make them - which is why `fs` selects
the appliance IMAGE, not just a command. The images (`easyfsmod/linux`, `easyfsmod/bsd`) carry
exactly these tools; `EASYFSMOD_IMAGE` names which published image to boot.
"""
from __future__ import annotations

import shlex

# fs -> the appliance family that owns it.
FAMILY = {
    "ext4": "linux",
    "xfs": "linux",
    "btrfs": "linux",
    "ufs": "bsd",
    "ufs2": "bsd",
    "zfs": "bsd",
    # NetBSD's native FFS (UFS2-compatible). Its `newfs`/`fsck_ffs`/`dumpfs` are in base.
    "ffs": "bsd",
    "ffs2": "bsd",
    # illumos(OmniOS) appliance: its own zpool/zfs and newfs.
    "illumos-zfs": "bsd",
    "illumos-ufs": "bsd",
    # OpenBSD's own FFS (newfs on a disklabel 'a' partition).
    "openbsd-ffs": "bsd",
    # DragonFly BSD: HAMMER2 (native root) and UFS (its /boot lives on UFS). Native newfs_hammer2/newfs.
    "dragonfly-hammer2": "bsd",
    "dragonfly-ufs": "bsd",
    # Solaris: its own zpool/zfs and newfs (ZFS rpool root / UFS).
    "solaris-zfs": "bsd",
    "solaris-ufs": "bsd",
}


def family_for(fs: str) -> str:
    f = FAMILY.get(fs.lower())
    if f is None:
        raise SystemExit("easyfsmod: unknown fs %r; known: %s" % (fs, ", ".join(sorted(FAMILY))))
    return f


def mkfs_command(fs: str, device: str = "/dev/vdb", *,
                 label: str | None = None, extra: str = "") -> str:
    """The one shell line that creates `fs` on `device`, run inside the matching appliance."""
    fs = fs.lower()
    fam = family_for(fs)
    lab = (" -L %s" % shlex.quote(label)) if label else ""
    x = (" " + extra) if extra else ""
    if fs == "ext4":
        return "mkfs.ext4 -F%s %s%s" % (lab, device, x)
    if fs == "xfs":
        # `-f` because an image may already carry a signature; a fresh device ignores it.
        return "mkfs.xfs -f%s %s%s" % (lab, device, x)
    if fs == "btrfs":
        return "mkfs.btrfs -f%s %s%s" % (lab, device, x)
    if fs in ("ufs", "ufs2"):
        # UFS2 IS THE POINT (`-U`); `-L` takes a volume label, `-U` enables soft updates (UFS2).
        return "newfs -U%s %s%s" % (lab, device, x)
    if fs in ("ffs", "ffs2"):
        # NetBSD newfs: FFSv2 is the amd64 default; no `-U`. `-L` sets the volume label.
        # BUT newfs REFUSES a bare disk: "partition type is not `4.2BSD'". NetBSD needs a disklabel
        # with a 4.2BSD partition first. `disklabel -rw <whole raw disk> auto` writes the default
        # label (partition 'a' = whole disk, type 4.2BSD); then newfs partition 'a' (rld1a).
        # the raw (character) whole-disk node is the block node with an `r` prefix: /dev/ld1 ->
        # /dev/rld1, /dev/sd0 (USB) -> /dev/rsd0. (was ld-only, broke the hot-plugged USB sd disk).
        base = device.rsplit("/", 1)[-1]
        raw = "/dev/r" + base.lstrip("r")
        return ("disklabel -rw %s auto 2>/dev/null || true; "
                "newfs%s %sa%s" % (raw, lab, raw, x))
    if fs == "zfs":
        # ZFS IS A POOL over the device, not a filesystem laid on it. The caller then uses `zfs`
        # datasets under the pool; `Editor.mount()` is not meaningful for a bare pool, so a ZFS edit
        # uses `zpool`/`zfs mount` through `Editor.run`.
        return "zpool create -f%s tank %s%s" % (lab, device, x)
    if fs == "illumos-zfs":
        # illumos/OmniOS zpool over the raw device (/dev/rdsk/cXtYdZ).
        return "zpool create -f%s tank %s%s" % (lab, device, x)
    if fs == "illumos-ufs":
        # illumos newfs over the raw device.
        return "newfs%s %s%s" % (lab, device, x)
    if fs == "openbsd-ffs":
        # OpenBSD newfs needs a disklabel (4.2BSD partition). `disklabel -w -A` writes a default label
        # (partition 'a' = whole disk); then newfs the raw 'a' partition. `device` is /dev/sdN ->
        # raw whole disk /dev/rsdN.
        # OpenBSD: the whole-disk raw node /dev/rsdN does not exist for a label-less disk; the 'c'
        # partition (/dev/rsdNc) is the whole disk. Write a default label via 'c', then newfs 'a'.
        rsdc = device.replace("/dev/sd", "/dev/rsd") + "c"   # /dev/sd1 -> /dev/rsd1c
        rsda = device.replace("/dev/sd", "/dev/rsd") + "a"   # /dev/sd1 -> /dev/rsd1a
        return ("disklabel -w -A %s auto; newfs%s %s%s" % (rsdc, lab, rsda, x))
    if fs == "dragonfly-hammer2":
        # DragonFly HAMMER2: newfs_hammer2 on the whole disk (raw node /dev/daN, no 'r' prefix like
        # NetBSD — DragonFly uses /dev/daN and /dev/sdN directly). Label via -L.
        return "newfs_hammer2%s %s%s" % (lab, device, x)
    if fs == "dragonfly-ufs":
        # DragonFly UFS (newfs -U; the whole disk). Typical for its /boot.
        return "newfs -U%s %s%s" % (lab, device, x)
    if fs == "solaris-zfs":
        # Solaris zpool. A USB-removable target has NO SMI label / slice table, so zpool must be
        # given the BARE disk name (e.g. `c2t2d0`), NOT `/dev/rdsk/cXtYdZs2` (that errors "must be a
        # block device"). Strip any /dev/rdsk/ or /dev/dsk/ prefix. MEASURED: `zpool create tank c1t0d0`
        # on an ehci USB disk succeeds and persists across export/import.
        dev = device
        for pre in ("/dev/rdsk/", "/dev/dsk/"):
            if dev.startswith(pre):
                dev = dev[len(pre):]
        return "zpool create -f%s tank %s%s" % (lab, dev, x)
    if fs == "solaris-ufs":
        # Solaris newfs over the whole disk (bare name, no SMI slice for a USB removable target).
        # Strip /dev/rdsk|/dev/dsk prefix like solaris-zfs.
        dev = device
        for pre in ("/dev/rdsk/", "/dev/dsk/"):
            if dev.startswith(pre):
                dev = dev[len(pre):]
        return "newfs%s %s%s" % (lab, dev, x)
    raise SystemExit("easyfsmod: no mkfs for %r" % fs)