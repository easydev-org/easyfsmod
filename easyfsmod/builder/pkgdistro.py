#!/usr/bin/env python3
"""alpine's root filesystem, in Python — the one distribution this builder still owns.

= THE THREE ARE ONE SHAPE ============================================================

    unpack a registry image, create the device nodes, install a kernel and e2fsprogs with the
    distribution's own package manager, build an initramfs, write the disk. What differs is WHICH
    PACKAGE MANAGER and WHICH KERNEL PACKAGE, and both are a table entry here.

= THE MEASURED DIFFERENCE THAT IS NOT COSMETIC ========================================

    ALPINE'S INITRAMFS IS REBUILT WITH ext4 EXPLICITLY. Its stock one carries 72 modules and ext4 is
    not among them, so a guest whose root is ext4 answers

        mount: /dev/vda: No such device

    and drops to an emergency shell. That is why Alpine's own `mkinitfs -o ... -F ext4` is called
    instead of the default, and why the console walk waits for `vda` before anything else: it is the
    line that proves the kernel claimed the disk.

    FEDORA AND LEAP USE `make-initramfs.py`, WHICH WRITES ONE FROM THE MODULES ON DISK. Their own
    dracut hooks want a running system; this repository's script builds a cpio the kernel can mount.
"""

from __future__ import annotations

import os
import pathlib
import sys

from easyvm.rootfs import (BuildError, chroot, device_nodes, log, mke2fs_image,
                           need_files, pull_image, run, to_qcow2, unpack_image)

from .busybox import get as get_busybox
from .guestcfg import build_resolver, configure_guest, fetch_tarball, lxc_rootfs_url

# ONE ROW PER DISTRIBUTION: the image, the output prefix, the kernel package, the initramfs tool.
DISTRIBUTIONS = {
    "debian": {
        "lxc": {"distro": "debian", "release": "trixie"},
        "prefix": "debian",
        # appliance 不需要 sshd（agent 走 user-net + HTTP）；只要 fs 工具 + 网络 + util-linux。
        "packages": ["e2fsprogs", "xfsprogs", "btrfs-progs", "dosfstools", "mtools", "util-linux", "kmod"],
        "install": ["/usr/bin/apt-get", "install", "-y", "--no-install-recommends"],
        "kernel_glob": None,
    }
}


INITTAB = """::sysinit:/sbin/openrc sysinit
::sysinit:/sbin/openrc boot
::wait:/sbin/openrc default
::ctrlaltdel:/sbin/reboot
::shutdown:/bin/umount -a -r
# BUSYBOX GETTY'S `-n -l LOGIN` IS AUTOLOGIN, AND `-a` IS NOT.
#
# MEASURED on the first CI run of this rootfs: `/sbin/getty: unrecognized option: a` - `-a` is
# util-linux's agetty, Alpine's getty is busybox. getty printed its usage and exited, respawn
# restarted it, and the console filled with that block every few seconds. A wait for `login:` was
# waiting for a prompt that could never exist.
#
# THE SESSION BELONGS TO vmuser BECAUSE THE DESKTOP DOES: PipeWire refuses root, so a root console
# cannot start a Wayland session.
tty1::respawn:/sbin/getty -L -n -l /sbin/autologin tty1 38400 vt100
ttyS0::respawn:/sbin/getty -L -n -l /sbin/autologin ttyS0 115200 vt100
"""

# BUSYBOX SHIPS NO `/sbin/autologin`, so the inittab above names one this build writes. `exec` SO THE
# SHELL IS THIS PROCESS rather than its child: getty respawns what it started.
AUTOLOGIN = """#!/bin/sh
exec /bin/su - vmuser
"""

# A GUEST WITH NO INTERFACES GETS NO ADDRESS. `alpine-base` brings `networking` and `udhcpc` and
# configures nothing - a container gets its interface from its runtime, a VM has a bare tap and
# SOMETHING INSIDE must ask for a lease. MEASURED on the Debian guest: the bridge's ARP table showed
# `172.30.0.2 FAILED` with dnsmasq running and the tap up, because nothing sent a DHCPREQUEST.
INTERFACES = """auto lo
iface lo inet loopback

auto eth0
iface eth0 inet dhcp
"""

GROWFS = """#!/bin/sh
# Grow / into the disk once. A disk that was never enlarged makes resize2fs fail, and that is fine.
[ -f /var/lib/growfs-done ] && exit 0
resize2fs /dev/vda 2>/dev/null || true
touch /var/lib/growfs-done
"""


def _alpine_guest_config(root: pathlib.Path) -> None:
    """Everything an alpine guest needs that a package manager does not write.

    EACH IS A MEASURED FAILURE FROM THE SCRIPT THIS REPLACES, and together they are the difference
    between "the kernel booted" and "a shell is waiting": a console with no getty prints OpenRC's
    startup banner and then nothing, forever.
    """
    from easyvm.rootfs import chroot, log, run

    (root / "etc").mkdir(parents=True, exist_ok=True)
    (root / "etc/inittab").write_text(INITTAB)
    (root / "sbin/autologin").write_text(AUTOLOGIN)
    (root / "sbin/autologin").chmod(0o755)

    # THE RESOLVER THE BRIDGE RUNS. `net.BridgeIP` is 172.30.0.1 and is a constant in easyvm: one
    # guest per container, fixed addressing, nothing to allocate.
    (root / "etc/resolv.conf").unlink(missing_ok=True)
    (root / "etc/resolv.conf").write_text("nameserver 172.30.0.1\n")

    (root / "etc/network").mkdir(parents=True, exist_ok=True)
    (root / "etc/network/interfaces").write_text(INTERFACES)
    boot = root / "etc/runlevels/boot"
    boot.mkdir(parents=True, exist_ok=True)
    (boot / "networking").unlink(missing_ok=True)
    (boot / "networking").symlink_to("/etc/init.d/networking")

    # THE ACCOUNT AND THE DAEMON. The disk was built with `vmuser`/`admin1` and this image had NO
    # sshd at all, so `/api/state` would answer `ssh_ready: false` forever on a healthy guest.
    chroot(root, ["/bin/sh", "-c", (
        "set -e\n"
        "id vmuser >/dev/null 2>&1 || adduser -D -s /bin/ash vmuser\n"
        # THE PASSWORD IS THE ONE EVERY DISK IN THIS TREE USES; `--password` overrides it at run time
        # and a mismatch is "unable to authenticate" on a guest whose sshd is listening.
        "echo 'vmuser:admin1' | chpasswd\n"
        "mkdir -p /etc/ssh/sshd_config.d\n"
        "printf 'PasswordAuthentication yes\\nPermitRootLogin no\\n' > /etc/ssh/sshd_config.d/10-easyvm.conf\n"
    )], step="the guest account")
    # HOST KEYS AT BUILD TIME, NOT FIRST BOOT: sshd refuses to start without them and a microvm's
    # entropy-less RNG makes `ssh-keygen -A` a boot that can hang.
    # A GUEST WHOSE RNG IS SLOW CAN FAIL `ssh-keygen -A`; that is not a reason to lose the build,
    # and the keys are regenerated on the next boot if they are missing.
    try:
        chroot(root, ["ssh-keygen", "-A"], step="host keys")
    except Exception as e:
        log("host keys: %s (sshd will generate them on first boot)" % e)
    default = root / "etc/runlevels/default"
    default.mkdir(parents=True, exist_ok=True)
    for svc in ("sshd", "local"):
        link = default / svc
        link.unlink(missing_ok=True)
        link.symlink_to("/etc/init.d/" + svc)

    (root / "etc/local.d").mkdir(parents=True, exist_ok=True)
    (root / "etc/local.d/growfs.start").write_text(GROWFS)
    (root / "etc/local.d/growfs.start").chmod(0o755)
    log("alpine guest configured: inittab, autologin, network, account, sshd, growfs")


def build(work: pathlib.Path, distro: str) -> None:
    work = pathlib.Path(work)
    spec = DISTRIBUTIONS[distro]
    root = work / "root"
    prefix = spec["prefix"]

    image = work / "rootfs.tar"
    if spec.get("lxc"):
        # = THE UPSTREAM IS images.linuxcontainers.org, WHICH PUBLISHES A PLAIN ROOTFS =====
        #
        # MEASURED per distribution (see `lxc_rootfs_url` for how the newest build is found): each
        # image directory carries `rootfs.tar.xz`, a DIRECTORY TREE - debian/trixie is 15696 entries
        # starting `./bin`, `./boot/`, `./etc/` - not a `disk.raw` and not an OCI layout.
        #
        # SO THIS REPLACES TWO TOOLS THAT ARE OTHERWISE NEEDED, WITH NONE:
        #
        #   debian   the ONLY official artefact is `debian-*-genericcloud-amd64.tar.xz`, which is a
        #            single `disk.raw` inside a tarball - MEASURED, `tar tJf` gives exactly one line.
        #            Reaching it needs `mount`, which this container cannot do (no CAP_SYS_ADMIN), so
        #            the alternative was `debootstrap` from apt.
        #   fedora   the official artefact is `Fedora-Container-Base-Generic-*.oci.tar.xz`, an OCI
        #            layout that needs `umoci unpack` before there is a tree.
        #
        # Both are ONE LINE here now. The distro/release are in the spec, the newest build is looked
        # up, and the tarball goes through the same `unpack_image` as everything else.
        lxc = spec["lxc"]
        url = lxc_rootfs_url(lxc["distro"], lxc["release"],
                             variant=lxc.get("variant", "default"))
        if not image.exists():
            fetch_tarball(url, image)
        unpack_image(image, root)
    elif spec.get("tarball"):
        # A DISTRIBUTION'S OWN ROOTFS TARBALL, from the vendor. Same `fetch_tarball` + `unpack_image`
        # path as alpine's minirootfs, because it is the same kind of artefact.
        if not image.exists():
            fetch_tarball(spec["tarball"], image)
        unpack_image(image, root)
    elif spec.get("minirootfs"):
        # A MINIROOTFS ARRIVES AS A `.tar.gz`, and it goes through `unpack_image` like every other
        # image - which means `tar`, not `tarfile`. MEASURED: a tree unpacked with `tarfile` answers
        # `/sbin/apk --version` and runs `/bin/sh`, and then `apk add` fails with
        #
        #     ERROR: busybox-1.37.0-r14.trigger: failed to execute: No such file or directory
        #
        # on files that exist; the same tarball unpacked with `tar -xzf` installed 54 packages. The
        # difference is directory modes and hard links.
        if not image.exists():
            fetch_tarball(spec["minirootfs"], image)
        unpack_image(image, root)
    else:
        if not image.exists():
            pull_image(spec["image"], image)
        unpack_image(image, root)
    device_nodes(root)

    # = A RESOLVER BEFORE ANY PACKAGE MANAGER RUNS =========================================
    #
    # MEASURED on run 46669591812 (fedora-minimal): the build answered
    #
    #     Curl error (6): Could not resolve hostname for https://mirrors.fedoraproject.org/...
    #
    # because `build_resolver` was written INSIDE the alpine branch - and fedora, leap and every other
    # distribution this builder owns unpack an image whose `/etc/resolv.conf` is a symlink to a systemd
    # stub that does not exist in the tree. The resolver has to be in place BEFORE the first fetch,
    # which means before the branch, not inside one of them.
    build_resolver(root)

    if distro == "alpine":
        # THE MIRROR IS WRITTEN EXPLICITLY, at the version the IMAGE is - not at one this file
        # picked. MEASURED on the first real build (run 46177760643): a hard-coded `v3.21` against an
        # image that had moved answered
        #
        #     /sbin/apk install: exit 5: required by: world[openssh]
        #
        # - apk could not resolve the package because the repository index was for another release.
        # The image's own `/etc/alpine-release` is the authority on which release it is.
        release = "3.24"
        marker = root / "etc/alpine-release"
        if marker.exists():
            # `/etc/alpine-release` IS `3.21.0` AND THE REPOSITORY PATH IS `v3.21`. MEASURED on the
            # first local run of this build: taking the file verbatim produced
            #
            #     WARNING: fetching .../alpine/v3.21.0/main: No such file or directory
            #     ERROR: unable to select packages: alpine-base (no such package)
            #
            # - every package "did not exist" because the INDEX did not. A patch release is not a
            # repository: Alpine publishes one repository per MINOR version.
            raw = marker.read_text().strip()
            parts = raw.split(".")
            if len(parts) >= 2:
                release = "%s.%s" % (parts[0], parts[1])
        base = "https://dl-cdn.alpinelinux.org/alpine/v" + release
        repos = root / "etc/apk/repositories"
        repos.parent.mkdir(parents=True, exist_ok=True)
        repos.write_text("%s/main\n%s/community\n" % (base, base))
        log("alpine release %s, repositories written to %s" % (release, base))

        # THE CHROOT NEEDS A RESOLVER. MEASURED in the script this replaces: the image ships
        # `/etc/resolv.conf` as a SYMLINK to a systemd stub that does not exist in a tree dumped out
        # of an image, so apk answers `temporary failure in name resolution` and installs nothing.
        # A REAL FILE is written - the guest gets its own at boot.

    # A SPEC MAY NEED A COMMAND BEFORE THE INSTALL - see opensuse's `patterns-base-fips` note.
    for pre in spec.get("pre_install") or []:
        chroot(root, pre, step="pre-install: %s" % pre[-1][:60])

    install = chroot(root, spec["install"] + spec["packages"],
                     step="%s install" % spec["install"][0], capture=True)

    # = A KERNEL'S FILE IS IN ONE OF TWO PLACES DEPENDING ON THE PACKAGE ================
    #
    # MEASURED on run 46671641059 (fedora-minimal): dnf installed 37 packages SUCCESSFULLY and the
    # build then answered
    #
    #     dnf install: no kernel under boot/vmlinuz-*
    #
    # because Fedora's `kernel-core` puts the image at `/usr/lib/modules/<ver>/vmlinuz`, not in
    # `/boot`. Debian and alpine put it in `/boot`. A builder that names ONE path is wrong for the
    # other family, and this is the second time this file has had to learn that (leap's `/lib/modules`
    # note is the first).
    #
    # SO THE SEARCH IS BY SHAPE, not by one literal: `/boot/vmlinuz-*`, then `usr/lib/modules/*/vmlinuz`,
    # then `boot/vmlinuz-*`. The first list that is non-empty wins.
    # = A BUILDER WITH NO `kernel_glob` PRODUCES NO KERNEL, AND THIS IS WHERE THAT IS HONOURED ==
    #
    # MEASURED on run 46703754418, the first run after alpine's `kernel_glob` became `None`:
    #
    #     TypeError: argument should be a str or an os.PathLike object where __fspath__ returns a
    #     str, not 'NoneType'
    #
    # `root.glob(None)` - the check for the kernel was OUTSIDE the conditional that was meant to skip
    # it, so `None` reached `glob`. The whole search now lives inside the conditional, and a builder
    # without a kernel simply has an empty `kernels`.
    kernels = []
    if spec.get("kernel_glob"):
        for pattern in (spec["kernel_glob"], "usr/lib/modules/*/vmlinuz", "lib/modules/*/vmlinuz"):
            kernels = sorted(root.glob(pattern))
            if kernels:
                break
        if not kernels:
            log("package manager output:\n%s" % (install.stdout or install.stderr or "")[-2500:])
            raise BuildError("%s install" % spec["install"][0],
                             "no kernel under %s, usr/lib/modules/*/vmlinuz or lib/modules/*/vmlinuz"
                             % spec["kernel_glob"])

    # = THE KERNEL VERSION IS FOUND ONCE, BEFORE EITHER INITRAMFS BRANCH ================
    #
    # MEASURED on run 46670993186 (leap-minimal):
    #
    #     UnboundLocalError: cannot access local variable 'kver' where it is not associated with a value
    #
    # `kver` was computed INSIDE `if spec["initramfs"]:` (alpine's branch) and READ inside the `else`
    # (fedora's and leap's, which use make-initramfs.py). Python reports that as UnboundLocalError
    # rather than NameError because the name IS assigned in the function - just on the other path.
    #
    # SO IT IS COMPUTED HERE, for both. THE VERSION COMES FROM `/lib/modules`, NOT FROM THE KERNEL'S
    # FILENAME: MEASURED on Alpine 3.24, `boot/vmlinuz-virt` is the FILE and `lib/modules/6.18.65-0-virt`
    # is the VERSION, and `mkinitfs` wants the second - stripping `vmlinuz-` off the first gave
    # `virt`, and mkinitfs answered `/lib/modules/virt does not exist or is not a directory`.
    # = A KERNEL IS OPTIONAL HERE NOW, AND FOR ALPINE IT IS ABSENT =====================
    #
    # `kernel_glob: None` MEANS "this builder does not produce a kernel". Alpine's kernel comes from
    # `.github/kernel.py` - one shared microvm bzImage - so this build makes a ROOT FILESYSTEM and
    # stops there. The `lib/modules` check below is skipped for the same reason: there is no kernel
    # package to install modules.
    #
    # WHEN THERE IS A KERNEL GLOB, the old path is unchanged: find the version under `/lib/modules`
    # (NOT from the kernel's filename - MEASURED on Alpine 3.24, `boot/vmlinuz-virt` is the FILE and
    # `lib/modules/6.18.65-0-virt` is the VERSION), then build an initramfs from it.
    kver = ""
    initramfs = None
    if spec.get("kernel_glob"):
        kvers = sorted(d.name for d in (root / "lib/modules").iterdir() if d.is_dir()) \
            if (root / "lib/modules").exists() else []
        if not kvers:
            raise BuildError("kernel", "no /lib/modules/* - the kernel package did not install")
        kver = kvers[0]
        log("kernel %s" % kver)

        if spec["initramfs"]:
            if spec.get("initramfs_features"):
                conf = root / "etc/mkinitfs/mkinitfs.conf"
                if conf.exists():
                    text = conf.read_text()
                    import re as _re
                    m = _re.search(r'^features="([^"]*)"', text, _re.M)
                    if m:
                        have = m.group(1).split()
                        want = [f for f in spec["initramfs_features"].split() if f not in have]
                        if want:
                            conf.write_text(text.replace(m.group(0),
                                'features="%s"' % " ".join(have + want)))
                            log("initramfs features += %s" % " ".join(want))
            chroot(root, spec["initramfs"] + [kver], step=spec["initramfs"][0])
            initramfs = root / spec["initramfs_file"].lstrip("/")
        else:
            initramfs = work / "initramfs.img"
            busybox = get_busybox(work / "busybox",
                                  repository=os.environ.get("EASYVM_PACKAGE",
                                                            "easydev-org/easyvm-microvm"),
                                  token=os.environ.get("GITHUB_TOKEN", ""))
            run([sys.executable, str(work / ".github/make-initramfs.py"),
                 "--busybox", str(busybox), "--kver", kver,
                 "--modules-dir", str(root / "lib/modules" / kver),
                 "--out", str(initramfs), "--root", "/dev/vda", "--fstype", "ext4",
                 "--module", "virtio_pci", "--module", "virtio_blk", "--module", "virtio_net",
                 "--module", "ext4"], step="make-initramfs")
    else:
        log("no kernel package: this build produces a root filesystem only")

    if initramfs is not None and (not initramfs.exists() or initramfs.stat().st_size == 0):
        raise BuildError("initramfs", "%s is missing or empty" % initramfs)

    # = THE GUEST ITSELF, IN TWO HALVES THAT DO NOT OVERLAP ==============================
    #
    # `_alpine_guest_config` IS ALPINE'S OWN SHAPE and it stays here: busybox's inittab, the
    # `/sbin/autologin` it names, `/etc/network/interfaces` so the guest asks for a DHCP lease, and the
    # `growfs` hook. Those are how an ALPINE guest reaches a shell at all, and they are not facts about
    # a finished guest - they are the difference between a boot and a boot with a console.
    #
    # `configure_guest` IS THE TWELVE FACTS EVERY GUEST MUST HAVE, and it is shared with the arch,
    # debian and netbsd builders so a fix reaches all of them. On alpine it used to be absent: the
    # inittab autologin `exec`s `su - vmuser`, and `_alpine_guest_config` made that account - but with
    # `admin1`, not `vmpass`, no root password, no sudo, no locale, no UTC, no guest agent, no
    # hostname, and no empty homes.
    #
    # IT RUNS AFTER the builder's own shape, so the files it replaces (`/etc/resolv.conf`,
    # `/etc/hostname`) are written on top of what the shape put there rather than under it.
    if distro == "alpine":
        _alpine_guest_config(root)

    # THE FAMILY IS THE DISTRIBUTION'S OWN NAME, and `guestcfg` maps it to an init system. MEASURED
    # by reading its branches: passing the generic word "systemd" fell through every `family ==`
    # test and took the apt path, which on fedora runs `apt-get` on a machine that has `dnf`.
    #
    # A SPEC MAY NAME ITS OWN FAMILY when the directory name and the `guestcfg` key differ: opensuse's
    # directory is `opensuse` but its init shape is `leap` (`guestcfg` keys the systemd branch on
    # "arch", "debian", "fedora", "leap", and has no "opensuse"), and passing "opensuse" would fall
    # through every `family ==` test exactly as "systemd" did. `spec["family"]` is that override.
    family = spec.get("family") or ("alpine" if distro == "alpine" else distro)
    configure_guest(root, family=family, distro=prefix, session="0")

    # = 装 easyvm-agent + 文件系统工具（appliance 的全部意义） =========================
    # 构建期 chroot/离线完成：把 debian 的 e2fsprogs/xfsprogs/btrfs-progs 和 easyvm-agent 写进 tree，
    # 再 mke2fs 成盘。这样发布的 debian appliance 一开机就有 agent、就能改 ext4/xfs/btrfs。
    from .agent_inject import inject_debian
    inject_debian(root, work)

    raw = work / "rootfs.raw"
    # appliance 是“能启动的小系统”，几 GiB 足够；128 GiB 是目标盘的规格，不是 appliance 的。
    # MEASURED: 131072M 的 raw 在单 runner 上把磁盘撑爆（No space left on device）。appliance 用 8 GiB。
    mke2fs_image(root, raw, size_mb=int(os.environ.get("EASYFSMOD_APPLIANCE_MB", "8192")))
    to_qcow2(raw, work / (prefix + ".qcow2"))
    raw.unlink(missing_ok=True)

    # = ONLY THE FILES THIS BUILD ACTUALLY MADE =========================================
    #
    # `need_files` is the check that a build produced what its workflow's `assets` map names. For
    # alpine that is now the DISK ALONE - the kernel and initramfs come from the shared microvm build,
    # so naming them here would fail a correct build for a file this stage never makes.
    produced = [prefix + ".qcow2"]
    if spec.get("kernel_glob"):
        (work / (prefix + "-vmlinuz")).write_bytes(kernels[0].read_bytes())
        (work / (prefix + "-initramfs")).write_bytes(initramfs.read_bytes())
        produced += [prefix + "-vmlinuz", prefix + "-initramfs"]
    need_files(work, produced)


if __name__ == "__main__":
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    which = os.environ.get("DISTRO", "")
    if which not in DISTRIBUTIONS:
        print("::error::DISTRO must be one of %s, got %r"
              % (", ".join(DISTRIBUTIONS), which), file=sys.stderr)
        sys.exit(1)
    try:
        build(out, which)
    except BuildError as e:
        print("::error::%s" % e, file=sys.stderr)
        sys.exit(1)
    log("done: %s-vmlinuz, %s-initramfs, %s.qcow2" % (which, which, which))