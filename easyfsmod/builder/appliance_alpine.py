"""easyfsmod — build the alpine appliance: the SMALLEST root that can edit a filesystem.

= WHY ALPINE ==========================================================================

An appliance exists to do one job: run easyvm-agent and edit a target disk's filesystem with the
distribution's own native tools. That is not a desktop, so the right base is the smallest userland that
still has a real package manager, a real init, and a libc — and Alpine is exactly that:

    alpine minirootfs   ~3 MiB compressed / ~8 MiB unpacked   (vs Debian LXC ~430 MiB)
    busybox + openrc    a few hundred KiB                    (vs systemd's ~100 MiB dependency chain)
    musl libc           the static Go agent and musl-built fs tools run unchanged

So the published disk is a FRACTION of the Debian one, which is what makes a tiny runtime image.

= WHAT IT DOES (all in-repo, no chroot to the host, offline after the apk fetch) ========

    1  unpack the alpine minirootfs (a plain directory tree)
    2  chroot -> `apk add` the fs tools (e2fsprogs, xfsprogs, btrfs-progs, dosfstools) + util-linux
    3  configure the guest: /etc/resolv.conf, dhcp on eth0 (udhcpc), hostname, /etc/fstab(no-op)
    4  inject easyvm-agent + an OpenRC service (v2 reverse channel: -connect 10.0.2.2:<port>)
    5  slim: drop docs/man/locale/apk caches — keep only what fs work touches (easyfsmod.slim)
    6  mke2fs -d the tree onto a small ext4 image, zstd it

= THE KERNEL IS NOT HERE ==============================================================

The disk is a root filesystem; the kernel boots it via `-kernel` (microvm + PVH) exactly like debian.
`acpi=on` (the Linux appliance needs ACPI to discover virtio-mmio and run multi-core — see
easyfsmod.builder.kernel / launch.MACHINE). The kernel is built/published separately.

= CHROOT IS NEEDED, AND IT IS THE PACKAGE MANAGER'S, NOT A USER TREE'S =================

`apk add` runs INSIDE the alpine tree (its own musl apk, its own scripts). That is a chroot — but the
rule "no chroot" in this project is about not chrooting the HOST into a user's disk; chrooting a
BUILD tree into its own package manager is how every image builder works and how debian's own
pkgdistro stage does it. The appliance at RUN time does no chroot to edit a disk.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import uuid

from .agent_inject import inject_alpine

ALPINE_VER = os.environ.get("ALPINE_VERSION", "3.25")
ALPINE_MIRROR = os.environ.get("ALPINE_MIRROR", "https://dl-cdn.alpinelinux.org/alpine")
MINIROOTFS = "alpine-minirootfs-%s.0-x86_64.tar.gz" % ALPINE_VER

# The fs tools this appliance must have. `e2fsprogs` = mkfs.ext4/fsck.ext4; xfsprogs/btrfs-progs are
# the others; `dosfstools` = mkfs.vfat (EFI partitions); `util-linux` = lsblk/blkid/partx/blockdev
# (easyfsmod.editor uses these to find partitions without udev); `kmod` = modprobe (harmless).
# `alpine-base` IS REQUIRED: the minirootfs ships `/etc/inittab` that execs `/sbin/openrc`, but the
# minirootfs itself carries NO openrc binary and no runlevel service links — without this package init
# answers "not found" and the boot hangs before any service (measured: e2e-alpine ext4, no openrc
# output, agent never connects). `alpine-base` is the tiny meta that completes a bootable alpine:
# openrc + alpine-baselayout + the sysinit/boot/shutdown runlevel links. We list it first.
PACKAGES = ["alpine-base", "e2fsprogs", "xfsprogs", "btrfs-progs", "dosfstools", "util-linux", "kmod",
            "ifupdown-ng"]


def say(m: str) -> None:
    print("appliance_alpine: %s" % m, flush=True)


def _put(path: pathlib.Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.exists():
        path.unlink()
    path.write_text(text)
    path.chmod(mode)


def _minirootfs_url() -> str:
    return "%s/v%s/releases/x86_64/%s" % (ALPINE_MIRROR, ALPINE_VER, MINIROOTFS)


def build_alpine_appliance(work: pathlib.Path, *, size_mb: int | None = None) -> pathlib.Path:
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    tree = work / "root"

    from easyvm.rootfs import chroot, device_nodes, mke2fs_image, unpack_image
    from .guestcfg import fetch_tarball

    # 1) the minirootfs
    if not (tree / "etc/alpine-release").exists():
        img = work / MINIROOTFS
        if not img.exists():
            fetch_tarball(_minirootfs_url(), img)
        unpack_image(img, tree)
        say("unpacked alpine %s -> %s" % (ALPINE_VER, tree))

    # chroot apk's scripts expect /dev/{null,zero,random} etc; create them (needs MKNOD cap, which the
    # build container has). Idempotent.
    device_nodes(tree)

    # 2) the fs tools (chroot into alpine's own apk). Write the mirror first: the minirootfs ships an
    # empty /etc/apk/repositories, and apk needs a real index for this release.
    base = "%s/v%s" % (ALPINE_MIRROR, ALPINE_VER)
    _put(tree / "etc/apk/repositories", "%s/main\n%s/community\n" % (base, base))
    # resolver for the chroot (the guest gets its own at boot). A REAL file, not a symlink to a stub.
    _put(tree / "etc/resolv.conf", "nameserver 10.0.2.3\nnameserver 1.1.1.1\n")
    chroot(tree, ["/sbin/apk", "update"], step="apk update", capture=True)
    chroot(tree, ["/sbin/apk", "add", "--no-cache"] + PACKAGES, step="apk add fs tools", capture=True)
    say("apk added: %s" % " ".join(PACKAGES))

    # 3) the guest network/init facts a package manager does not write.
    _put(tree / "etc/hostname", "easyfsmod\n")
    _put(tree / "etc/machine-id", uuid.uuid4().hex + "\n")
    # eth0 DHCP via busybox udhcpc (the OpenRC `networking` service reads /etc/network/interfaces).
    _put(tree / "etc/network/interfaces",
         "auto lo\niface lo inet loopback\n\n"
         "auto eth0\niface eth0 inet dhcp\n")
    boot = tree / "etc/runlevels/boot"
    boot.mkdir(parents=True, exist_ok=True)
    link = boot / "networking"
    if not (link.exists() or link.is_symlink()):
        link.symlink_to("/etc/init.d/networking")

    # enable a serial getty on ttyS0 (the qemu console) so a failed boot is diagnosable; the
    # minirootfs leaves it commented out. The agent does not need it, but a silent console is the
    # worst failure to debug.
    inittab = tree / "etc/inittab"
    if inittab.exists():
        txt = inittab.read_text()
        if "ttyS0" not in txt.replace("#ttyS0", ""):
            txt += "\nttyS0::respawn:/sbin/getty -L 115200 ttyS0 vt100\n"
            inittab.write_text(txt)

    # 4) the agent + its OpenRC service (v2 reverse channel).
    inject_alpine(tree, work)

    # 5) slim to what fs work needs. Alpine's own removals are small, but /var/cache/apk and
    # /usr/share/{man,doc,locale} are pure weight; the shared list covers them.
    from ..slim import slim_and_report
    slim_and_report(tree, "alpine")
    # 5.5) PURGE THE PACKAGE MANAGER. The fs tools were installed AT BUILD TIME; at RUN time the
    # appliance only runs easyvm-agent + mkfs/mount/fsck, none of which calls apk. Removing apk drops
    # its HTTPS stack too (libapk -> libssl/libcrypto ~5.6 MiB unpacked, the single biggest weight in
    # this disk). kmod/ssl_client go because they are the only other users of libcrypto and nothing
    # here calls modprobe (the microvm kernel has virtio/ext4 built in).
    #
    # MEASURED (extracted disk, chroot): after this purge `mke2fs -V` and the xfs/btrfs tools still
    # run — their own deps (libinih/urcu/blkid/uuid/zstd) are kept. Unpacked tree 27 -> 21 MiB.
    for rel in ("sbin/apk", "usr/bin/ssl_client", "bin/kmod", "usr/sbin/kmod",
                "lib/apk", "etc/apk", "usr/share/apk", "var/cache/apk", "var/lib/apk",
                "usr/lib/libapk.so.3.0.0", "usr/lib/libapk.so.3"):
        p = tree / rel
        if p.is_symlink() or p.is_file():
            p.unlink(missing_ok=True)
        elif p.is_dir():
            import shutil
            shutil.rmtree(p, ignore_errors=True)
    # the SSL libraries, only after apk/ssl_client are gone (nothing else links them).
    for pat in ("usr/lib/libcrypto.so*", "usr/lib/libssl.so*"):
        for p in tree.glob(pat):
            p.unlink(missing_ok=True)
    say("purged apk + its HTTPS stack (libssl/libcrypto)")
    # drop the apk index caches explicitly (alpine keeps them under /var/cache/apk and /lib/apk/db).
    for rel in ("var/cache/apk", "etc/apk/cache"):
        p = tree / rel
        if p.exists():
            import shutil
            shutil.rmtree(p, ignore_errors=True)

    # 6) the disk: small ext4, mke2fs -d (no loop). Alpine's whole root is a few tens of MiB.
    # The disk IMAGE size (apparent) is NOT the .zst size — the .zst is ~5.9 MiB regardless, because
    # the unused blocks are holes that zstd compresses away. The size only sets (a) how much the
    # EXTRACTED raw occupies on the host (512 MiB → 128 MiB saves 384 MiB of tmp) and (b) how much the
    # running appliance can write to its own `/` (logs, /tmp, /run).
    #
    # MEASURED (mke2fs -d of the real tree): the tree is ~50 MiB. The disk IMAGE (apparent) size does
    # NOT change the .zst (~5.9 MiB) — unused blocks are holes zstd erases. It only sets how much the
    # EXTRACTED raw costs on the host and how much the appliance can write to its own `/`.
    # STANDARDISED: all appliance system disks are 1 GiB (was 8 GiB — unnecessary waste; not the
    # target disk). zst size is unchanged; 1 GiB leaves ample headroom. Override EASYFSMOD_ALPINE_MB.
    size = size_mb or int(os.environ.get("EASYFSMOD_ALPINE_MB", "1024"))
    raw = work / "easyfsmod-alpine.raw"
    mke2fs_image(tree, raw, size_mb=size)
    say("mke2fs: %s (%d MiB)" % (raw.name, size))

    packed = raw.with_name(raw.name + ".zst")
    subprocess.run(["zstd", "-T0", "-19", "-q", "-f", "-o", str(packed), str(raw)], check=True)
    raw.unlink()
    say("done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(prog="appliance_alpine.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    a = ap.parse_args()
    build_alpine_appliance(pathlib.Path(a.work))
