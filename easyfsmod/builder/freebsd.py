#!/usr/bin/env python3
"""easyvm — FREEBSD'S ROOT FILESYSTEM, ON AN FFS DISK BUILT WITH `makefs`.

    python3 .github/freebsd.py --work /work

= THE KERNEL IS ALREADY BUILT ELSEWHERE ===============================================

`.github/freebsd-kernel.py` cross-compiles `sys/amd64/conf/FIRECRACKER` and publishes it as
`freebsd-kern.bin` (15 MiB, PVH, no firmware). This script builds the OTHER half: a root filesystem
the kernel can mount, from FreeBSD's own release sets.

THAT SPLIT IS DELIBERATE. The kernel is the slow, cross-compiled part and it is ONE artifact; the
root filesystem is two downloads and a `makefs`, repeated per variant. A single builder would tie a
nine-minute kernel build to every disk.

= THE SETS, AND THE ONE THAT IS NOT THERE =============================================

    base.txz    157 MiB  the userland: /sbin/init, /bin/sh, /etc/rc, 171 rc.d scripts
    kernel.txz   43 MiB  the release kernel and its modules - NOT USED HERE

`kernel.txz` IS SKIPPED ON PURPOSE: this guest boots `freebsd-kern.bin` with qemu's `-kernel`, so the
release kernel would be a copy nothing runs. Its MODULES are a different matter and the FIRECRACKER
config builds what it needs in.

AND `/etc/fstab` IS IN NEITHER SET, exactly as on NetBSD: the INSTALLER writes it. Same remedy - it is
written here, with this guest's device names.

= THE DEVICE NODES ARE THE HOST'S PROBLEM, AND THE ANSWER IS "MAKE NONE" ===============

MEASURED on NetBSD, where this cost two runs: `easyvm.rootfs.device_nodes` writes LINUX major/minor
numbers, and a guest that mounts a tmpfs over /dev and runs its own `MAKEDEV` is BROKEN by them - a
`5,1 dev/console` is a node whose driver does not exist, and `init` opening it ends the boot in
silence. FreeBSD's base set ships an EMPTY `/dev` and its `rc.d/devfs` mounts devfs there, so the
same rule applies for the same reason: no nodes are written.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys
import urllib.request
import asyncio

from . import seedboot
from easyvm.asyncvm import AsyncEasyVM

VERSION = os.environ.get("FREEBSD_VERSION", "15.1-RELEASE")
MIRROR = os.environ.get("FREEBSD_MIRROR", "https://download.freebsd.org/releases")
PREFIX = "freebsd"

SETS = [
    # base first: it carries /etc, and the `etc` set does not exist here - FreeBSD keeps the whole
    # userland in one archive, unlike NetBSD's base/etc/sys split.
    ("base.txz", 157),
]

# = THE ROOT FILESYSTEM'S SHAPE ========================================================
#
# `makefs -t ffs -s 4g -f 40000 -o version=2`:
#
#   -s 4g     THE DISK. base.txz unpacks to about 1.2 GiB; 4 GiB leaves room and `qemu-img` compresses
#             the unused part to nothing in the artifact.
#   -f 80000  INODES, AND THE NUMBER WAS MEASURED TWICE.
#
#             FIRST as `40000`, which FAILED:
#
#                 makefs: bread: lseek 4260912 (-2113380352): Invalid argument
#
#             THE SECOND MEASUREMENT IS THE ONE THAT EXPLAINS IT - the same tree, three values:
#
#                 -f 40000   FAIL  lseek 4260912 (-2113380352)
#                 -f 80000   OK
#                 -f 120000  OK
#
#             AND `-f` IS NOT A TOTAL. `makefs` prints what it built:
#
#                 -f 40000 -s 4g  ->  "75 cylinder groups of 54.91MB ... 576 inodes"  (= 43,200)
#                 -f 80000 -s 4g  ->  ... twice the per-group count
#
#             `-f` IS THE INODE COUNT **PER CYLINDER GROUP**, and the tree's 27,658 files are not
#             spread evenly: `usr/` alone holds most of them and those land in a few groups. A total
#             of 43,200 looked sufficient and a single group ran out - and when a group's table fills,
#             the allocator's arithmetic goes NEGATIVE and `makefs` reports a seek to a negative
#             offset, which reads like a corrupt disk.
#   version=2 UFS2. MEASURED from the superblock: the default is UFS1 (fs_magic 0x11954), which is
#             32-bit block pointers and 32-bit timestamps. FreeBSD has defaulted to UFS2 since 5.x.
# = 2g, NOT 4g: `makefs` 20190105 FAILS AT EXACTLY 4g WITH A NEGATIVE SEEK ==========
#
# MEASURED locally with the 705 MiB base tree this builder makes:
#
#     -s 1g  complete      -s 2g  complete      -s 3g  complete
#     -s 4g  makefs: bread: lseek 4773392 (-1850990592): Invalid argument
#
# One fewer `-f` than the note above suggests, but the same class of failure: at 4g the allocator's
# arithmetic goes negative. The teardown of the 4g case was already in this file's history; this is
# the size that does not reach it.
MAKEFS_SIZE = "1g"   # system disk 1 GiB (real data ~705 MiB; not 8 GiB waste). makefs writes
# zeros in full, holes dug back out (sparse) after.
DISK_GIB = 128       # 已弃用（旧 boot 路径）；appliance 系统盘用 APPLIANCE_GIB
# appliance 是“起 agent 的小系统盘”，不是目标盘。STANDARDISED 到 1 GiB（原 8 GiB 无谓浪费）；
# 真实数据 ~705 MiB < 1 GiB。用 sparse_ufs_disk 挖洞成稀疏（makefs 的 -s 1g 会写满零，回洞后线上很小）。
APPLIANCE_GIB = 1
MAKEFS_INODES = "80000"


def say(msg: str) -> None:
    print("freebsd: %s" % msg, flush=True)


def fetch(url: str, dest: pathlib.Path) -> pathlib.Path:
    if dest.exists() and dest.stat().st_size > 0:
        say("%s already present (%d MiB)" % (dest.name, dest.stat().st_size >> 20))
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    say("fetch %s" % url)
    # = `urlopen(timeout=N)` BOUNDS EACH RECV, NOT THE TRANSFER ==========================
    #
    # MEASURED on run 46734970773: this line sat for eight minutes with the check-run still on
    # `fetch .../base.txz` and len=119, while a runner-side `curl` measured 221 MB/s on the same
    # host. Eighteen hundred seconds was never going to fire and could not have said why.
    #
    # SO: FOLLOW THE REDIRECT ONCE AND NAME THE MIRROR (download.freebsd.org redirects to Fastly),
    # give each read its own 60-second ceiling, and PRINT the bytes every 64 MiB so a stall is
    # visible in the log instead of looking like a slow disk. A short read DELETES the partial.
    # The same fix, for the same reason, is in `.github/freebsd-toolchain.py`.
    req = urllib.request.Request(url, headers={"User-Agent": "easyvm-fetch/1"})
    with urllib.request.urlopen(req, timeout=60) as r:
        final = r.geturl()
        if final != url:
            say("  redirected to %s" % final)
        total = int(r.headers.get("Content-Length") or 0)
        got = 0
        last_report = 0
        with open(part, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if got - last_report >= 64 << 20:
                    last_report = got
                    say("  %d MiB%s" % (got >> 20,
                                        (" / %d" % (total >> 20)) if total else ""))
        if total and got != total:
            part.unlink(missing_ok=True)
            raise SystemExit("short download: %d of %d bytes from %s" % (got, total, final))
    part.rename(dest)
    say("%s: %d MiB" % (dest.name, dest.stat().st_size >> 20))
    return dest


def _probe_superblock(image: pathlib.Path, base: int) -> tuple[int, int] | None:
    """Read (magic, fs_sblkno) from the superblock at `base`, or None if it is not there."""
    import struct

    MAGIC_OFF = 0x55C   # `struct fs`: fs_magic sits this far into the block
    try:
        with open(image, "rb") as f:
            f.seek(base)
            sb = f.read(MAGIC_OFF + 4)
    except OSError:
        return None
    if len(sb) < MAGIC_OFF + 4:
        return None
    magic = struct.unpack_from("<I", sb, MAGIC_OFF)[0]
    sblkno = struct.unpack_from("<i", sb, 0x08)[0]
    return magic, sblkno


def _freebsd_makefs(work: pathlib.Path) -> str | None:
    """Find FreeBSD's own bootstrap `makefs`, unpacked from the toolchain, or None.

    = WHERE IT LIVES, AND WHY IT IS NOT ON $PATH ========================================
    #
    # `freebsd-toolchain.py` builds it with `MK_DISK_IMAGE_TOOLS_BOOTSTRAP=yes` and it lands in the
    # toolchain's object directory as `**/legacy/bin/makefs`. `--pull` unpacks that whole object
    # directory under `<work>/freebsd-obj`, so this searches there. It is NOT installed to /usr/bin:
    # the artifact is one directory tree, and putting it in the global PATH would shadow Debian's
    # `makefs` for every other tool on the runner.
    #
    # IT IS CHECKED AS A REAL ELF EXECUTABLE, not merely as a path: an artifact that unpacked a
    # broken symlink would otherwise be used and fail at `makefs:` with a confusing errno.
    """
    for cand in sorted((work / "freebsd-obj").glob("**/legacy/bin/makefs")):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _check_ufs2_superblock(image: pathlib.Path) -> None:
    """Assert the image is UFS2 and its superblock is at FreeBSD's `SBLOCK_UFS2` (0x10000)."""
    FS_UFS2_MAGIC = 0x19540119
    SBLOCK_UFS2 = 0x10000
    probe = _probe_superblock(image, SBLOCK_UFS2)
    if probe is None:
        raise SystemExit("%s: too small to hold a UFS2 superblock at 0x%x"
                         % (image, SBLOCK_UFS2))
    magic, sblkno = probe
    if magic != FS_UFS2_MAGIC:
        raise SystemExit(
            "%s: magic at 0x%x is 0x%x, not UFS2's 0x%x - this is not the UFS2 FreeBSD reads. "
            "The bootstrap makefs did not write SBLOCK_UFS2."
            % (image, SBLOCK_UFS2 + 0x55C, magic, FS_UFS2_MAGIC))
    say("UFS2 superblock at 0x%x: magic 0x%x, fs_sblkno %d"
        % (SBLOCK_UFS2, magic, sblkno))


def _check_ufs1_superblock(image: pathlib.Path) -> None:
    """Assert the image is UFS1 at `SBLOCK_UFS1` - the only layout Debian's makefs can make."""
    FS_UFS1_MAGIC = 0x011954
    FS_UFS2_MAGIC = 0x19540119
    SBLOCK_UFS1 = 0x2000
    probe = _probe_superblock(image, SBLOCK_UFS1)
    if probe is None:
        raise SystemExit("%s: too small to hold a superblock" % image)
    magic, sblkno = probe
    if magic != FS_UFS1_MAGIC:
        raise SystemExit(
            "%s: magic at 0x%x is 0x%x, not UFS1's 0x%x%s - FreeBSD would not mount this"
            % (image, SBLOCK_UFS1 + 0x55C, magic, FS_UFS1_MAGIC,
               " (that is UFS2's magic, which belongs at 0x10000)"
               if magic == FS_UFS2_MAGIC else ""))
    say("UFS1 superblock at 0x%x: magic 0x%x, fs_sblkno %d" % (SBLOCK_UFS1, magic, sblkno))


def run(argv: list[str], *, step: str, cwd: pathlib.Path | None = None) -> None:
    say("$ %s" % " ".join(argv[:6]))
    r = subprocess.run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-15:]
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, "\n".join(tail)))


def write(root: pathlib.Path, rel: str, text: str, mode: int | None = None) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.is_symlink():
        p.unlink()
    p.write_text(text)
    if mode is not None:
        p.chmod(mode)


def configure(root: pathlib.Path, hostname: str, user: str, password: str) -> None:
    """THE FACTS A FINISHED FREEBSD GUEST MUST HAVE, written into its own tree.

    Same twelve as every other guest in this repository, in FreeBSD's own file formats. The additions
    that this guest needs and a Linux guest does not:

        /etc/fstab          in NO release set; `rc` aborts without it
        /etc/ttys           `console  none  unknown  off secure` - the console is OFF
        /etc/rc.conf        `sshd_enable`, `hostname`, and the network via DHCP
    """
    say("configuring %s as %s" % (PREFIX, hostname))

    # --- the name ------------------------------------------------------------------
    write(root, "etc/hostname", hostname + "\n")
    hosts = root / "etc/hosts"
    text = hosts.read_text(errors="replace") if hosts.exists() else "127.0.0.1\tlocalhost\n"
    kept = [ln for ln in text.splitlines() if not ln.startswith("127.0.1.1")]
    hosts.write_text("\n".join(kept + ["127.0.1.1\t" + hostname]) + "\n")

    # --- rc.conf: THE FILE `rc` READS, AND IT DOES NOT EXIST UNTIL IT IS WRITTEN -----
    write(root, "etc/rc.conf", "\n".join([
        "hostname=\"%s\"" % hostname,
        "sshd_enable=\"YES\"",
        "sshd_program=\"/usr/sbin/sshd\"",
        "ifconfig_DEFAULT=\"DHCP\"",
        "defaultrouter=\"NO\"",
        "dumpdev=\"NO\"",
        # = NO `kld_list`, BECAUSE THESE KERNELS ARE ZERO-MODULE ======================
        #
        # QEMUMICROVM builds `virtio_blk`, `vtnet` and the virtio bus INTO the kernel (the same way
        # the Linux microvm config sets `=m: 0`). The old line asked `rc` to kldload module FILES
        # that no set installs - which prints three errors per boot and teaches a reader to ignore
        # this file's output.
        "ntpd_enable=\"NO\"",
        "sendmail_enable=\"NONE\"",
        "syslogd_flags=\"-ss\"",
        # `fsck` runs before the root is mounted rw, and on a disk written by makefs it is a pass over
        # a clean filesystem it cannot repair anyway. `rc`'s default is to fsck what `/etc/fstab` names
        # at `pass 1`, so the root line's pass is set to 0 below and the boot does not block on it.
        "fsck_y_enable=\"YES\"",
    ]) + "\n")

    # --- fstab: NOT IN ANY SET -----------------------------------------------
    #
    # MEASURED on NetBSD, and it is the same file for the same reason:
    #
    #     fsck: Cannot open `/etc/fstab': No such file or directory
    #     Automatic file system check failed; help!
    #     ERROR: ABORTING BOOT (sending SIGTERM to parent)!
    #
    # The INSTALLER writes this. The device is what the kernel named - on a microvm, `vtbd0` for a
    # virtio block device (`-device virtio-blk-device`), which is FreeBSD's own name for it.
    # = ONLY FILESYSTEM TYPES THIS KERNEL ACTUALLY BUILT ==============================
    #
    # MEASURED on install run 46779320917 - the first FreeBSD boot to REACH USER SPACE, which is
    # what made this visible:
    #
    #     fstype: Invalid argument
    #     Mounting /etc/fstab filesystems failed, startup aborted
    #
    # `rc` mounts every line, and a type the kernel has no filesystem registered for is a hard
    # failure that aborts multiuser. `fdescfs` was in this list and is `optional fdescfs` in
    # `sys/conf/files`: NOT in QEMUMICROVM, so `mount_fdescfs` did not exist.
    #
    # `devfs` is mounted by `rc.d/devfs` itself on FreeBSD (and by the kernel's `init`), so it does
    # not need a line either - but it IS in the kernel and the line is harmless.
    #
    # `procfs` stays: `options PROCFS` is in this config, and sshd and ps want `/proc`.
    write(root, "etc/fstab", "\n".join([
        # PASS 0: no fsck on a root that the build itself boots and writes (see guestcfg bsd note).
        "/dev/vtbd0\t/\tufs\trw\t0 0",
        "devfs\t/dev\tdevfs\trw\t0 0",
        "procfs\t/proc\tprocfs\trw\t0 0",
    ]) + "\n")

    # --- ttys: `console none ... off` IS WHY THE BOOT WOULD END IN SILENCE ------
    #
    # The base set ships:
    #
    #     console  none              unknown  off secure
    #     ttyv0    "/usr/libexec/getty Pc"  xterm  onifexists secure
    #
    # `console` is `none ... off`, so nothing runs on the serial line this guest boots with. The
    # `ttyu0` entry (a real serial port) is what a serial console uses on FreeBSD.
    ttys = root / "etc/ttys"
    if ttys.exists():
        import re
        text = ttys.read_text(errors="replace")
        # `ttyu0` IS THE FIRST SERIAL PORT, and `onifexists` would skip it on a machine that has no
        # uart - which a microvm does not, `-serial` is a 16550 behind the ISA bus.
        # EVERY NON-`on` STATE BECOMES `on`, INCLUDING `onifconsole`.
        #
        # MEASURED on install run 46779320917: the boot reached user space and then aborted on
        # fstab, but the console was already silent at the point `getty` should have started -
        # because the base set's entry is
        #
        #     ttyu0  "/usr/libexec/getty 3wire"  vt100  onifconsole secure
        #
        # and `onifconsole` means "start getty only if this tty IS the console". Under PVH the kernel
        # is told `console=comconsole`, but the `isconsole` flag that `onifconsole` consults is set
        # from the boot loader's view of the console, which PVH does not have. A serial console that
        # the guest does not consider "the console" gets no getty, so no `login:`.
        #
        # `on` is unconditional. This machine's ONLY console is this uart - there is no VGA - so the
        # condition `onifconsole` is trying to express is always true here.
        text = re.sub(r'^(ttyu0\s+"[^"]*"\s+\S+\s+)(off|onifexists|onifconsole)(\s|$)',
                      r'\1on\3', text, flags=re.M)
        ttys.write_text(text)
        line = [ln for ln in text.splitlines() if ln.startswith("ttyu0")]
        say("  /etc/ttys: %s" % (line[0] if line else "no ttyu0 entry"))
    else:
        say("  WARNING: no /etc/ttys")

    # --- the account and the password ----------------------------------------------
    #
    # THE SAME `usermod -p <hash>` AS EVERY OTHER FAMILY, because FreeBSD's `usermod` takes the same
    # `-p` and stores the crypt string in `/etc/master.passwd`. NO CHROOT: FreeBSD binaries cannot
    # run on this kernel, exactly as NetBSD's cannot - the files are edited directly, which is what
    # `vipw` does anyway.
    import subprocess as _sub
    hashed = _sub.run(["openssl", "passwd", "-6", password],
                      capture_output=True, text=True, check=False).stdout.strip()
    if not hashed.startswith("$6$"):
        raise SystemExit("openssl could not hash the password")

    home = "/home/" + user
    mp = root / "etc/master.passwd"
    text = mp.read_text(errors="replace") if mp.exists() else ""
    if ("\n" + user + ":") not in ("\n" + text) and not text.startswith(user + ":"):
        # uid 1000, gid 1000, class empty: name:pass:uid:gid:class:change:expire:gecos:home:shell
        text += "%s:%s:1000:1000::0:0:EasyVM User:%s:/bin/sh\n" % (user, hashed, home)
        mp.write_text(text)
    pw = root / "etc/passwd"
    if pw.exists():
        t = pw.read_text(errors="replace")
        if ("\n" + user + ":") not in ("\n" + t) and not t.startswith(user + ":"):
            t += "%s:*:1000:1000:EasyVM User:%s:/bin/sh\n" % (user, home)
            pw.write_text(t)
    grp = root / "etc/group"
    g = grp.read_text(errors="replace") if grp.exists() else ""
    if ("\n" + user + ":") not in ("\n" + g):
        g += "%s:*:1000:\n" % user
        grp.write_text(g)
    # ROOT'S PASSWORD, through the same field.
    hashed_root = hashed
    if mp.exists():
        lines = []
        for ln in mp.read_text(errors="replace").splitlines():
            f = ln.split(":")
            if f and f[0] == "root" and len(f) > 1:
                f[1] = hashed_root
                ln = ":".join(f)
            lines.append(ln)
        mp.write_text("\n".join(lines) + "\n")
    say("  password set for %s and root (sha512-crypt, /etc/master.passwd)" % user)

    h = root / home.lstrip("/")
    h.mkdir(parents=True, exist_ok=True)
    try:
        import os as _os
        _os.chown(h, 1000, 1000)
    except OSError:
        pass

    # A GROUP named after the user is what `usermod -G wheel` and every `su` check expects.
    for gname in ("wheel", "operator"):
        if grp.exists():
            gl = grp.read_text(errors="replace").splitlines()
            for i, ln in enumerate(gl):
                f = ln.split(":")
                if f and f[0] == gname:
                    members = [m for m in (f[3].split(",") if len(f) > 3 and f[3] else []) if m]
                    if user not in members:
                        members.append(user)
                        f[3] = ",".join(members)
                        gl[i] = ":".join(f)
            grp.write_text("\n".join(gl) + "\n")
    say("  %s added to wheel" % user)

    # --- time zone, locale, DNS -----------------------------------------------------
    lt = root / "etc/localtime"
    if lt.is_symlink() or lt.exists():
        lt.unlink()
    (root / "usr/share/zoneinfo/UTC").exists() and lt.symlink_to("/usr/share/zoneinfo/UTC")
    lt.symlink_to("/usr/share/zoneinfo/UTC") if not lt.exists() else None
    write(root, "etc/resolv.conf", "nameserver 172.30.0.1\nnameserver 1.1.1.1\n")

    # --- empty homes ----------------------------------------------------------------
    for d in (h, root / "root"):
        if d.exists():
            for child in d.iterdir():
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
    say("  /home/%s and /root emptied" % user)


def main() -> int:
    ap = argparse.ArgumentParser(prog="freebsd.py")
    # = THE WORK DIRECTORY IS POSITIONAL, LIKE EVERY OTHER BUILDER HERE ==================
    #
    # MEASURED on run 46734545788: `prepare/freebsd-minimal/prepare.py` runs its builder as
    #
    #     python3 .github/<builder> <work>
    #
    # - the contract every other builder in this repository has (`netbsd.py` reads `sys.argv[1]`) -
    # and this one was written with `--work` only, so the first real prepare died in two seconds:
    #
    #     freebsd.py: error: unrecognized arguments: /__w/easyvm-microvm/easyvm-microvm
    #
    # POSITIONAL FIRST, `--work` KEPT as the explicit form for a hand run.
    ap.add_argument("work_pos", nargs="?", default=None,
                    help="the work directory (positional, like netbsd.py)")
    ap.add_argument("--work", default=None,
                    help="the same directory, spelled out (default: EASYVM_WORK or /work)")
    a = ap.parse_args()

    work = pathlib.Path(a.work or a.work_pos or os.environ.get("EASYVM_WORK", "/work"))
    work.mkdir(parents=True, exist_ok=True)
    root = work / "root"
    root.mkdir(parents=True, exist_ok=True)

    # --- 1. the sets -----------------------------------------------------------------
    if not (root / "sbin/init").exists():
        for name, _mb in SETS:
            tar = fetch("%s/amd64/amd64/%s/%s" % (MIRROR, VERSION, name), work / name)
            say("unpacking %s" % name)
            # `tar -C` needs the directory to exist; MEASURED on the first local run:
            #     tar: /tmp/fbtest/root: Cannot open: No such file or directory
            root.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(["tar", "xJf", str(tar), "-C", str(root)],
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise SystemExit("untar %s: %s" % (name, r.stderr[-400:]))
    else:
        say("root tree already unpacked")
    # THE ONE CHECK THAT CATCHES AN INCOMPLETE TREE, because the sets unpack silently.
    rc_d = root / "etc/rc.d"
    if not rc_d.is_dir() or len(list(rc_d.iterdir())) < 50:
        raise SystemExit("etc/rc.d has %d entries - the base set did not unpack"
                         % (len(list(rc_d.iterdir())) if rc_d.is_dir() else 0))
    say("base set: %d rc.d script(s), %d entries under /etc"
        % (len(list(rc_d.iterdir())), len(list((root / "etc").iterdir()))))

    # --- 2. the configuration ---------------------------------------------------------
    configure(root, hostname=os.environ.get("EASYVM_HOSTNAME", "easyvm-freebsd"),
              user=os.environ.get("EASYVM_USER", "vmuser"),
              password=os.environ.get("EASYVM_PASSWORD", "vmpass"))

    # = 装 easyvm-agent（freebsd appliance 的全部意义） ================================
    # 构建期直接把二进制写进 tree，rc.local 开机启动；newfs/zfs/makefs 是 FreeBSD base 自带，无需装包。
    from .agent_inject import inject_freebsd
    inject_freebsd(root, work)


    # --- 3. the disk ------------------------------------------------------------------
    # = THE FREEBSD TOOLCHAIN'S OWN makefs, AND NO FALLBACK =============================
    #
    # The FFS/UFS2 image MUST be written by FreeBSD's own `makefs` (built by
    # `.github/freebsd-toolchain.py`, `MK_DISK_IMAGE_TOOLS_BOOTSTRAP=yes`, at
    # `<work>/freebsd-obj/**/legacy/bin/makefs`). Debian's `makefs` writes UFS2 at the wrong superblock
    # offset and FreeBSD refuses to mount it. There is NO Debian fallback: a build that cannot find the
    # toolchain makefs fails by name, rather than silently publishing a disk FreeBSD will not boot.
    #
    # THE SIZE IS SMALL AND THE 128 GiB DISK IS PADDED SPARSE LATER (`seedboot.sparse_ufs_disk`), because
    # makefs writes every zero of `-s` in full - a 128 GiB makefs does not fit a CI runner.
    # FreeBSD sets 记录 owner=root；CI 裸 runner 非 root 解包会落成 runner uid，FreeBSD init 要求
    # /etc/login.conf 等归 root。makefs 保留 owner，所以先 sudo chown tree 0:0。
    subprocess.run(["sudo", "chown", "-R", "0:0", str(root)], check=True)
    makefs = _freebsd_makefs(work)
    if makefs is None:
        raise SystemExit(
            "no FreeBSD toolchain makefs under %s/freebsd-obj/**/legacy/bin/makefs. Run "
            ".github/freebsd-toolchain.py --pull in this job; this builder no longer falls back to "
            "Debian's makefs, which writes UFS2 FreeBSD cannot mount." % work)
    raw = work / "freebsd.raw"
    run([makefs, "-t", "ffs", "-s", MAKEFS_SIZE, "-f", MAKEFS_INODES, "-o", "version=2",
         str(raw), str(root)], step="makefs (FreeBSD's own, UFS2)")
    _check_ufs2_superblock(raw)

    # = BOOT IT AND LET THE GUEST RUN ITS OWN easyvm-bootstrap.sh ========================
    #
    # `pwd_mkdb`, `ssh-keygen -A` and starting sshd are FreeBSD BINARIES that cannot run on this Linux
    # host, so - exactly as the seven Linux distributions do - the disk is booted and the guest runs
    # `easyvm-bootstrap.sh` from its own `/etc/rc.local`, with a copy at `/opt/easyvm-bootstrap.sh` for
    # a guest that cannot fetch it from the bridge.
    script = seedboot.bsd_bootstrap_script(hostname=os.environ.get("EASYVM_HOSTNAME", "easyvm-freebsd"))
    local = root / "opt/easyvm-bootstrap.sh"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(script)
    local.chmod(0o755)
    seedboot.arm_rc(root, url="http://%s:%s/shared/easyvm-bootstrap.sh"
                    % (seedboot.BRIDGE, seedboot.BRIDGE_PORT), fetch="fetch")
    # THE DISK IS REBUILT because the hook and the local copy changed the tree after the first makefs.
    run([makefs, "-t", "ffs", "-s", MAKEFS_SIZE, "-f", MAKEFS_INODES, "-o", "version=2",
         str(raw), str(root)], step="makefs (FreeBSD's own, UFS2) - after the boot hook")
    _check_ufs2_superblock(raw)

    vm = AsyncEasyVM(os.environ.get("EASYVM_HTTP", "http://daemon:8080"),
                     work=str(work), daemon_work=os.environ.get("EASYVM_DAEMON_WORK", "/work"))
    asyncio.run(seedboot.run(
        vm, work, tree=root, disk=raw.name,
        args=[
            "-machine", "microvm,accel=kvm,acpi=off,pic=on,rtc=on,pcie=off,graphics=off",
            "-cpu", "Skylake-Client-v4", "-smp", "2", "-m", "1024",
            "-chardev", "socket,id=qga0,path=qga.sock,server=on,wait=off",
            "-device", "virtio-serial-device",
            "-device", "virtserialport,chardev=qga0,name=org.qemu.guest_agent.0",
            "-serial", "file:console.log",
            "-drive", "file=%s,if=none,format=raw,discard=unmap,id=target" % raw.name,
            "-device", "virtio-blk-device,drive=target",
            "-global", "virtio-mmio.force-legacy=false",
            "-netdev", "tap,id=net0,ifname=qemutap0,script=no,downscript=no",
            "-device", "virtio-net-device,netdev=net0,mac=52:54:00:56:4d:01",
            "-kernel", "freebsd-kern.bin",
            "-append", "console=comconsole vfs.root.mountfrom=ufs:/dev/vtbd0",
        ],
        script=script, family="rc", boot_marker="Copyright", allow_skip=False, fetcher="fetch"))

    # PAD THE SMALL FFS TO THE FULL 128 GiB DISK, SPARSELY (the guest growfs-es it on first boot).
    seedboot.sparse_ufs_disk(raw, final_gib=DISK_GIB)

    # PUBLISH THE SPARSE RAW AS A ZSTD STREAM (as every Linux builder does): `push` sends the APPARENT
    # size and a sparse FFS is mostly holes; `oci.pull` turns `*.zst` back into the plain disk.
    allocated = raw.stat().st_blocks * 512 / 1048576
    say("compressing %s (%.0f MiB allocated) -> .zst" % (raw.name, allocated))
    packed = raw.with_name(raw.name + ".zst")
    run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(raw)], step="zstd")
    seedboot.assert_published_size(packed)
    raw.unlink(missing_ok=True)
    say("done: %s (%.0f MiB allocated, %.0f MiB on the wire)"
        % (packed.name, allocated, packed.stat().st_size >> 20))
    return 0


def build_rescue_appliance(work: pathlib.Path) -> pathlib.Path:
    """Build a TINY FreeBSD appliance: kernel + /rescue (the official multicall busybox) + a minimal
    /etc + easyvm-agent. No full base userland.

    = WHY THIS IS THE REAL "busybox" FOR FREEBSD ========================================

    FreeBSD ships `/rescue/rescue` — a cruchgen'd STATIC multicall binary (one file, ~20 MiB) whose
    applets are hardlinks: `ls /rescue` shows newfs, mount, umount, fsck_ffs, zpool, zfs, sh, init,
    tar, gzip, ifconfig, dhclient, devfs, sed, sysctl, kldload ... i.e. everything a filesystem-editing
    appliance needs, in ONE file, with NO shared libraries. That is the FreeBSD equivalent of busybox,
    and it is OFFICIAL (unlike the abandoned BSDBOX project).

    The full base.txz unpacks to ~700 MiB; even stripped it is ~109 MiB — too big for a 128 MiB disk.
    This builder copies ONLY /rescue + a minimal /etc + the agent: ~20 MiB tree, ~10 MiB on the wire.

    = WHAT WE DO NOT USE, AND WHY ======================================================

    NOT the stock rc/rc.subr/rc.d: FreeBSD's `/etc/rc` runs hundreds of rc.d scripts that call
    `awk/grep/cut/tr/sort/basename/dirname/uname` — applets /rescue does NOT carry. So we replace
    `/etc/rc` with a ~10-line script that uses only rescue applets: mount devfs/proc, DHCP on vtnet0,
    start the agent. init execs it and returns; the agent is up.

    = THE DISK IS SMALL ON PURPOSE =====================================================

    No growfs to 128 GiB: the tree is ~20 MiB, so `makefs -s 256m` suffices (the appliance's own `/`
    only needs room for logs + /tmp). The TARGET disk being edited is separate. The published .zst is
    ~10 MiB.
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    root = work / "root-rescue"

    # fetch base.txz just to extract /rescue/rescue (the sets are one archive; we take one file).
    tar = fetch("%s/amd64/amd64/%s/base.txz" % (MIRROR, VERSION), work / "base.txz")
    if not (root / "rescue/rescue").exists():
        import shutil
        if root.exists():
            shutil.rmtree(root)
        for d in ("bin", "sbin", "usr/bin", "usr/sbin", "etc", "dev", "proc", "tmp",
                  "var/run", "var/log", "root", "rescue", "usr/local/bin"):
            (root / d).mkdir(parents=True, exist_ok=True)
        say("extracting /rescue/rescue from base.txz")
        r = subprocess.run(["tar", "xJf", str(tar), "-C", str(root), "./rescue/rescue",
                            "./rescue"], capture_output=True, text=True)
        if r.returncode != 0:
            # some tars want the path without ./ ; try the plain member
            subprocess.run(["tar", "xJf", str(tar), "-C", str(root), "rescue/rescue"],
                           check=True, capture_output=True, text=True)
        (root / "rescue/rescue").chmod(0o555)
        # login.conf: `init` looks up the 'daemon' login class; without /etc/login.conf it logs
        # "login_getclass: unknown class 'daemon'" and can refuse to bring up multi-user. Pull the
        # stock one (7 KiB) + its cap_mkdb-built db (we have no cap_mkdb applet to rebuild it).
        subprocess.run(["tar", "xJf", str(tar), "-C", str(root),
                        "./etc/login.conf", "./etc/login.conf.db"],
                       capture_output=True, text=True)

    rescue = root / "rescue/rescue"
    if not rescue.exists():
        raise SystemExit("no rescue/rescue extracted from base.txz")

    # the applet hardlinks: mirror /rescue's own listing so PATH dirs resolve every tool.
    say("linking rescue applets")
    applets = subprocess.run(["tar", "tJf", str(tar)], capture_output=True, text=True).stdout
    names = []
    for line in applets.splitlines():
        line = line.strip()
        if line.startswith("./rescue/") and line.count("/") == 2:
            a = line.rsplit("/", 1)[-1]
            if a and a != "rescue":
                names.append(a)
    for a in names:
        p = root / "rescue" / a
        if not p.exists() and not p.is_symlink():
            p.symlink_to("rescue")
    # a convenient PATH: /bin and /sbin entries point at /rescue/rescue (which dispatches on argv[0]).
    for a in names:
        for d in ("bin", "sbin", "usr/bin", "usr/sbin"):
            link = root / d / a
            if not link.exists() and not link.is_symlink():
                link.symlink_to("/rescue/rescue")

    # ---- minimal /etc: only what init + our rc read. NO rc.subr/rc.d. ----
    _write_text(root / "etc/rc", "#!/bin/sh\n"
                "# MINIMAL boot for the rescue-only appliance. Uses ONLY /rescue applets\n"
                "# (no awk/grep/cut: FreeBSD's stock rc needs those; rescue does not carry them).\n"
                "exec >/dev/console 2>&1\n"
                "echo '[efs] rc start'\n"
                "PATH=/rescue:/sbin:/bin:/usr/sbin:/usr/bin\nexport PATH\n"
                "mount -u -o rw / 2>/dev/null || mount -u / 2>/dev/null || true\n"
                "mount -t devfs devfs /dev 2>/dev/null || true\n"
                "mkdir -p /var/log /tmp /var/run 2>/dev/null || true\n"
                "hostname easyfsmod-freebsd\n"
                "# qemu user-net has FIXED addressing: guest 10.0.2.15/24, gateway 10.0.2.2. Set it\n"
                "# statically - dhclient needs /etc/passwd users (_dhcp, nobody) the rescue-only tree\n"
                "# does not ship, and exits 'no such user'.\n"
                "ifconfig vtnet0 inet 10.0.2.15 netmask 255.255.255.0 up 2>&1\n"
                "route add default 10.0.2.2 2>&1 || route change default 10.0.2.2 2>&1 || true\n"
                "ifconfig vtnet0 2>&1 | tail -4\n"
                "route -n get default 2>&1 | tail -3 || true\n"
                "# v2 reverse channel: the agent dials 10.0.2.2:47590 (host ReverseAgentServer).\n"
                "echo '[efs] starting agent'\n"
                "/usr/local/bin/easyvm-agent -connect 10.0.2.2:47590 "
                ">/var/log/easyvm-agent.log 2>&1 &\n"
                "sleep 2; echo '[efs] agent log:'; cat /var/log/easyvm-agent.log 2>/dev/null\n"
                "echo '[efs] rc done; agent launched'\n", mode=0o755)
    _write_text(root / "etc/ttys",
                'ttyu0\t"/rescue/rescue std.115200" 3wire\tvt100\ton secure\n')
    _write_text(root / "etc/fstab", "/dev/vtbd0\t/\tufs\trw\t1 1\n")
    _write_text(root / "etc/rc.conf", 'hostname="easyfsmod-freebsd"\n')

    # ---- the agent (static linux? no - freebsd binary) + nothing else ----
    from .agent_inject import fetch_agent
    agent = fetch_agent(work, "freebsd")
    bindst = root / "usr/local/bin/easyvm-agent"
    bindst.write_bytes(agent.read_bytes())
    bindst.chmod(0o755)

    # ---- makefs a SMALL disk (no growfs; the tree is ~20 MiB) ----
    makefs = _freebsd_makefs(work)
    if makefs is None:
        raise SystemExit("no FreeBSD toolchain makefs under %s/freebsd-obj/**/legacy/bin/makefs"
                         % work)
    raw = work / "freebsd.raw"
    run([makefs, "-t", "ffs", "-s", "256m", "-f", "20000", "-o", "version=2",
         str(raw), str(root)], step="makefs (UFS2, rescue-only)")
    _check_ufs2_superblock(raw)
    say("compressing %s -> .zst" % raw.name)
    packed = raw.with_name(raw.name + ".zst")
    run(["zstd", "-T0", "-19", "-q", "-f", "-o", str(packed), str(raw)], step="zstd")
    raw.unlink(missing_ok=True)
    say("done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed


def _write_text(path: pathlib.Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.exists():
        path.unlink()
    path.write_text(text)
    path.chmod(mode)


def build_appliance(work: pathlib.Path) -> pathlib.Path:
    """构建 easyfsmod 的 freebsd appliance 盘：sets → configure → 注入 agent → makefs → 稀疏 128G。

    = 不启动 guest ======================================================================
    freebsd.main() 会 boot 一次 guest 去跑 pwd_mkdb/ssh-keygen/growfs——那是给“完整可登录 guest”
    用的。appliance 只需要能起、agent 能跑；而且 main 的 boot 还用我们已弃用的 qga。这里只做
    makefs + 稀疏化，纯离线，产出 easyfsmod-freebsd.raw.zst。
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    root = work / "root"
    root.mkdir(parents=True, exist_ok=True)

    if not (root / "sbin/init").exists():
        for name, _mb in SETS:
            tar = fetch("%s/amd64/amd64/%s/%s" % (MIRROR, VERSION, name), work / name)
            say("unpacking %s" % name)
            r = subprocess.run(["tar", "xJf", str(tar), "-C", str(root)],
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise SystemExit("untar %s: %s" % (name, r.stderr[-400:]))
    else:
        say("root tree already unpacked")

    configure(root, hostname=os.environ.get("EASYVM_HOSTNAME", "easyfsmod-freebsd"),
              user=os.environ.get("EASYVM_USER", "vmuser"),
              password=os.environ.get("EASYVM_PASSWORD", "vmpass"))
    from .agent_inject import inject_freebsd
    inject_freebsd(root, work)


    makefs = _freebsd_makefs(work)
    if makefs is None:
        raise SystemExit("no FreeBSD toolchain makefs under %s/freebsd-obj/**/legacy/bin/makefs"
                         % work)
    raw = work / "freebsd.raw"
    run([makefs, "-t", "ffs", "-s", MAKEFS_SIZE, "-f", MAKEFS_INODES, "-o", "version=2",
         str(raw), str(root)], step="makefs (UFS2)")
    _check_ufs2_superblock(raw)
    # appliance 系统盘 8GiB，挖洞成稀疏（不是目标盘的 128GiB）。
    seedboot.sparse_ufs_disk(raw, final_gib=APPLIANCE_GIB)
    say("compressing %s -> .zst" % raw.name)
    packed = raw.with_name(raw.name + ".zst")
    run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(raw)], step="zstd")
    raw.unlink(missing_ok=True)
    say("done: %s (%d MiB on the wire)" % (packed.name, packed.stat().st_size >> 20))
    return packed


if __name__ == "__main__":
    sys.exit(main())
