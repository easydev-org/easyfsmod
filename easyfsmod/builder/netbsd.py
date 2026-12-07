"""easyfsmod — NETBSD APPLIANCE DISK (userland sets + makefs UFS2), built fully offline.

Blast-radius note: this mirrors `freebsd.py`'s structure (sets -> configure -> inject agent -> makefs
-> sparse -> zstd) but for NetBSD. The differences that matter:

  sets            NetBSD publishes `base.tar.xz` + `etc.tar.xz` in `.../sets/` (FreeBSD keeps the whole
                  userland in one `base.txz`); both must be unpacked or `init` finds no `/etc/rc.d`.
  device name     NetBSD's virtio-blk is `ld0` (appliance root) / `ld1` (the TARGET disk); `vfs` root is
                  `ld0a`. (FreeBSD: `vtbd0`/`vtbd1`; Linux: `vda`/`vdb`.)
  rc.conf/rc.d    NetBSD `rc` runs `/etc/rc.d/*` and the service is enabled with `easyvm_agent=YES`
                  (no FreeBSD `_enable` suffix) - see agent_inject.inject_netbsd.
  fs tools        NetBSD base ships `/sbin/newfs`, `/sbin/fsck_ffs`, `/sbin/dumpfs` - nothing to install.
  makefs          the same FreeBSD-toolchain `makefs` freebsd.py uses (writes UFS2 at SBLOCK_UFS2 that
                  NetBSD's kernel also understands).

NO BOOT, NO CHROOT: like the other appliances this only assembles a tree and runs makefs. The kernel
(`netbsd-MICROVM`) is a separate artifact built by `netbsd-kernel.py`.
"""
from __future__ import annotations

import os
import pathlib
import subprocess

PREFIX = "netbsd"
VERSION = os.environ.get("NETBSD_VERSION", "11.1")
MIRROR = os.environ.get("NETBSD_MIRROR", "https://ftp.netbsd.org/pub/NetBSD")

# base first, then etc: base carries /sbin/init and most of /etc; the etc set completes it.
SETS = ["base", "etc"]

MAKEFS_SIZE = "1g"   # system disk 1 GiB (tail is a sparse hole)
APPLIANCE_GIB = 1
MAKEFS_INODES = "80000"


def say(msg: str) -> None:
    print("netbsd: %s" % msg, flush=True)


def fetch(url: str, dest: pathlib.Path) -> pathlib.Path:
    if dest.exists() and dest.stat().st_size > 0:
        say("%s already present (%d MiB)" % (dest.name, dest.stat().st_size >> 20))
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    say("fetch %s" % url)
    import urllib.request
    with urllib.request.urlopen(url, timeout=1800) as r, open(part, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    part.rename(dest)
    say("%s: %d MiB" % (dest.name, dest.stat().st_size >> 20))
    return dest


def run(argv: list[str], *, step: str, cwd: pathlib.Path | None = None) -> None:
    say("$ %s" % " ".join(argv[:4]))
    r = subprocess.run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-12:]
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, "\n".join(tail)))


def _sparse_ufs(image: pathlib.Path, final_gib: int) -> None:
    """fallocate --dig-holes (makefs wrote zeros in full) + truncate to final_gib (a hole)."""
    subprocess.run(["fallocate", "--dig-holes", str(image)], capture_output=True, text=True)
    subprocess.run(["truncate", "-s", "%dg" % final_gib, str(image)], check=True)


def write(root: pathlib.Path, rel: str, text: str, mode: int | None = None) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    if mode is not None:
        p.chmod(mode)


def configure(root: pathlib.Path, hostname: str, user: str, password: str) -> None:
    """The facts a NetBSD guest must have, in NetBSD's own files. Mirrors freebsd.configure.

    The ones a NetBSD guest needs that matter here:
      /etc/fstab   not in any set; `rc` aborts without it, and the root is `ld0a` (root partition 'a').
      /etc/ttys    the serial console entry must be `on` (base ships it `off`), else no getty on tty00.
      /etc/rc.conf hostname, DHCP, sshd, and clearing the gates that abort multiuser boot.
    """
    say("configuring %s as %s" % (PREFIX, hostname))

    write(root, "etc/hostname", hostname + "\n")
    hosts = root / "etc/hosts"
    text = hosts.read_text(errors="replace") if hosts.exists() else "127.0.0.1\tlocalhost\n"
    kept = [ln for ln in text.splitlines() if not ln.startswith("127.0.1.1")]
    hosts.write_text("\n".join(kept + ["127.0.1.1\t" + hostname]) + "\n")

    # rc.conf: NetBSD's rc reads this. `rc_configured=YES` is REQUIRED or it aborts multi-user with
    # `/etc/rc.conf is not configured. Multiuser boot aborted.` (MEASURED by microvm's netbsd build).
    write(root, "etc/rc.conf", "\n".join([
        "rc_configured=YES",
        "hostname=\"%s\"" % hostname,
        "sshd=YES",
        "dhcpcd=YES",
        "ifconfig_DEFAULT=DHCP",
        "defaultroute=YES",
        "dumpdev=NO",
        "ntpd=NO",
        "sendmail=NO",
        "syslogd_flags=-ss",
        # the agent service (enabled by agent_inject.inject_netbsd as easyvm_agent=YES)
    ]) + "\n")

    # fstab: root is `ld0a` (partition 'a' of the first virtio-blk disk). devfs at /dev is mounted by
    # NetBSD's init itself, so it needs no line; procfs is useful for ps/sshd.
    write(root, "etc/fstab", "\n".join([
        "/dev/ld0a\t/\tffs\trw\t0 0",
        "kernfs\t/kern\tkernfs\trw\t0 0",
        "procfs\t/proc\tprocfs\trw\t0 0",
    ]) + "\n")

    # ttys: the serial console (tty00 = first 8250 uart, which is what `-serial` is) must be `on`,
    # else there is no getty on the line the microvm boots on. NetBSD's base ships `console` and
    # `tty00` entries; force both to `on`.
    ttys = root / "etc/ttys"
    if ttys.exists():
        import re
        text = ttys.read_text(errors="replace")
        out = []
        for ln in text.splitlines():
            f = ln.split()
            if f and f[0] in ("console", "tty00", "ttyE0"):
                # name  getty  term  status  [secure]  -> flip status to on
                if len(f) >= 4:
                    f[3] = "on"
                    ln = "\t".join(f)
            out.append(ln)
        ttys.write_text("\n".join(out) + "\n")
        say("  /etc/ttys: console/tty00 -> on")
    else:
        say("  WARNING: no /etc/ttys")

    # the account and the (root) password, written directly - NetBSD binaries cannot run on this
    # Linux host, exactly as FreeBSD's cannot. `pwd_mkdb` runs later inside the guest if needed; here
    # the appliance only needs root, and the agent runs as root, so a password is optional. We still
    # set root's hash so a manual console login works.
    import subprocess as _sub
    hashed = _sub.run(["openssl", "passwd", "-6", password],
                      capture_output=True, text=True, check=False).stdout.strip()
    if hashed.startswith("$6$"):
        mp = root / "etc/master.passwd"
        if mp.exists():
            lines = []
            for ln in mp.read_text(errors="replace").splitlines():
                f = ln.split(":")
                if f and f[0] == "root" and len(f) > 1:
                    f[1] = hashed
                    ln = ":".join(f)
                lines.append(ln)
            mp.write_text("\n".join(lines) + "\n")
            say("  root password set (sha512-crypt)")

    # time zone, locale, DNS (qemu user-net DNS at 10.0.2.3; 1.1.1.1 fallback)
    lt = root / "etc/localtime"
    if lt.is_symlink() or lt.exists():
        lt.unlink()
    tz = root / "usr/share/zoneinfo/UTC"
    if tz.exists():
        lt.symlink_to("/usr/share/zoneinfo/UTC")
    write(root, "etc/resolv.conf", "nameserver 10.0.2.3\nnameserver 1.1.1.1\n")


def build_rescue_appliance(work: pathlib.Path) -> pathlib.Path:
    """NetBSD rescue-only appliance: kernel + /rescue (crunchgen static multicall) + minimal /etc + agent.

    NetBSD publishes `rescue.tar.xz` — a crunchgen'd STATIC multicall binary set (~12 MiB) whose
    applets include newfs, mount, umount, fsck_ffs, disklabel, sh, init, tar, ifconfig. That is
    NetBSD's busybox. The full base+etc is ~154 MiB stripped; this is ~12 MiB.

    Same shape as FreeBSD's rescue builder: NO rc.subr/rc.d (we replace /etc/rc with a small script),
    static IP (qemu user-net fixed 10.0.2.15/gw 10.0.2.2) because dhcpcd is not in rescue and needs
    /etc/passwd users, and the agent dials the reverse channel.
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    root = work / "root-rescue"
    base = "%s/NetBSD-%s/amd64/binary" % (MIRROR, VERSION)
    rescue_tar = fetch("%s/sets/rescue.tar.xz" % base, work / "rescue.tar.xz")

    if not (root / "rescue").is_dir() or not any((root / "rescue").iterdir()):
        import shutil
        if root.exists():
            shutil.rmtree(root)
        for d in ("bin", "sbin", "usr/bin", "usr/sbin", "etc", "dev", "tmp", "var/run",
                  "var/log", "root", "kern", "proc", "usr/local/bin"):
            (root / d).mkdir(parents=True, exist_ok=True)
        say("unpacking rescue set")
        r = subprocess.run(["tar", "xJf", str(rescue_tar), "-C", str(root)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit("untar rescue: %s" % r.stderr[-400:])

    # convenience PATH: /bin /sbin entries -> the REAL applet under /rescue (NetBSD's rescue is a set
    # of HARD LINKS to one inode; there is NO `/rescue/rescue` name, unlike FreeBSD). Link to
    # `/rescue/<applet>` itself — which exists — not to a nonexistent `/rescue/rescue`.
    rescue_dir = root / "rescue"
    names = [p.name for p in rescue_dir.iterdir() if p.name not in ("init.bak", "oinit")]
    for a in names:
        for d in ("bin", "sbin", "usr/bin", "usr/sbin"):
            link = root / d / a
            if not link.exists() and not link.is_symlink():
                link.symlink_to("/rescue/" + a)

    # minimal /etc — NetBSD init runs /etc/rc; replace it (no rc.subr/rc.d needed).
    from .freebsd import _write_text
    _write_text(root / "etc/rc", "#!/bin/sh\n"
                "exec >/dev/console 2>&1\n"
                "echo '[efs] netbsd rc start'\n"
                "PATH=/rescue:/sbin:/bin:/usr/sbin:/usr/bin\nexport PATH\n"
                "# Device nodes (incl. /dev/ld0a and /dev/sd0*) are BAKED into the image at build time\n"
                "# (makefs preserves them), so root can be remounted rw directly and hot-plugged USB\n"
                "# sd disks already have nodes. /dev/console + /dev/null are baked too (init needs them).\n"
                "mount -u -w /dev/ld0a / 2>&1 || mount -u /dev/ld0a / 2>&1 || true\n"
                "mount -t kernfs kernfs /kern 2>/dev/null || true\n"
                "mkdir -p /var/log /tmp /var/run 2>/dev/null || true\n"
                "hostname easyfsmod-netbsd\n"
                "# qemu user-net fixed addressing (dhcpcd not in rescue; needs /etc/passwd users).\n"
                "ifconfig vioif0 inet 10.0.2.15 netmask 255.255.255.0 up 2>&1 || true\n"
                "route add default 10.0.2.2 2>&1 || true\n"
                "echo '[efs] starting agent'\n"
                "/usr/local/bin/easyvm-agent -connect 10.0.2.2:47590 "
                ">/var/log/easyvm-agent.log 2>&1 &\n"
                "sleep 2; echo '[efs] agent log:'; cat /var/log/easyvm-agent.log 2>/dev/null\n"
                "echo '[efs] rc done'\n", mode=0o755)
    # NO root line: the kernel's own root mount is what `mount -u /` updates; a `/dev/ld0a` line
    # would make mount(8) stat a device node that cannot exist on the read-only /dev.
    _write_text(root / "etc/fstab", "kernfs\t/kern\tkernfs\trw\t0 0\n")
    _write_text(root / "etc/rc.conf", 'hostname="easyfsmod-netbsd"\n')
    # NO console getty: the rescue set has no getty(8); the agent is started by /etc/rc (which echoes
    # to /dev/console). A `console` line pointing at a missing getty makes init respawn-fail in a loop.
    _write_text(root / "etc/ttys", "")

    from .agent_inject import fetch_agent
    agent = fetch_agent(work, "netbsd")
    (root / "usr/local/bin/easyvm-agent").write_bytes(agent.read_bytes())
    (root / "usr/local/bin/easyvm-agent").chmod(0o755)

    # init opens /dev/console (and friends) BEFORE /etc/rc runs, so these must exist as device nodes in
    # the tree (makefs preserves them). NetBSD majors: 0=console/null (cty), 1=mem (null 1,3 etc).
    import os as _os
    # CORRECT NetBSD amd64 majors (sys/arch/amd64/conf/majors.amd64):
    #   cons char 0, mem char 2 (null=2, zero=12), rnd char 46, log char 7, ctty char 1.
    # (previous values were bogus -> `open /dev/null: device not configured` killed the agent.)
    devs = {
        "console": (0, 0), "null": (2, 2), "zero": (2, 12), "random": (46, 0),
        "urandom": (46, 1), "klog": (7, 0), "tty": (1, 0),
    }
    for name, (maj, minr) in devs.items():
        p = root / "dev" / name
        if not p.exists():
            try:
                _os.mknod(str(p), 0o666 | 0o020000, _os.makedev(maj, minr))
            except OSError as e:
                say("WARNING: mknod /dev/%s: %s (build container needs MKNOD)" % (name, e))

    # Bake the DISK device nodes so no runtime mknod is needed (root boots READ-ONLY; the hot-plugged
    # USB disk has no devfs to auto-create nodes). makefs preserves device nodes.
    #   ld0(a)  — appliance root (virtio-blk `ld`: block 19, char 69), so `mount -u -w` can remount rw.
    #   sdNu/rsdNu + 16 partitions — hot-plugged USB disks (`umass` -> `sd`: block 4, char 13).
    # NetBSD amd64 MAXPARTITIONS=16 => minor = unit*16 + part; whole disk = RAW_PART (3).
    import stat as _stat
    LD_BLK, LD_CHR = 19, 69
    SD_BLK, SD_CHR = 4, 13
    PARTS = "abcdefghijklmnop"

    def _mknod(name: str, kind: int, major: int, minor: int) -> None:
        p = root / "dev" / name
        if p.exists():
            return
        try:
            _os.mknod(str(p), 0o660 | kind, _os.makedev(major, minor))
        except OSError as e:
            say("WARNING: mknod /dev/%s: %s" % (name, e))

    _mknod("ld0", _stat.S_IFBLK, LD_BLK, 3)
    _mknod("rld0", _stat.S_IFCHR, LD_CHR, 3)
    _mknod("ld0a", _stat.S_IFBLK, LD_BLK, 0)
    _mknod("rld0a", _stat.S_IFCHR, LD_CHR, 0)
    for u in range(8):
        _mknod("sd%d" % u, _stat.S_IFBLK, SD_BLK, u * 16 + 3)
        _mknod("rsd%d" % u, _stat.S_IFCHR, SD_CHR, u * 16 + 3)
        for i, c in enumerate(PARTS):
            _mknod("sd%d%s" % (u, c), _stat.S_IFBLK, SD_BLK, u * 16 + i)
            _mknod("rsd%d%s" % (u, c), _stat.S_IFCHR, SD_CHR, u * 16 + i)

    for name, (maj, minr) in devs.items():
        p = root / "dev" / name
        if not p.exists():
            try:
                _os.mknod(str(p), 0o666 | 0o020000, _os.makedev(maj, minr))
            except OSError as e:
                say("WARNING: mknod /dev/%s: %s (build container needs MKNOD)" % (name, e))

    from .freebsd import _freebsd_makefs, _check_ufs2_superblock
    makefs = _freebsd_makefs(work)
    if makefs is None:
        raise SystemExit("no FreeBSD toolchain makefs")
    raw = work / "netbsd.raw"
    run([makefs, "-t", "ffs", "-s", "256m", "-f", "20000", "-o", "version=2",
         str(raw), str(root)], step="makefs (UFS2, rescue-only)")
    _check_ufs2_superblock(raw)
    packed = raw.with_name(raw.name + ".zst")
    run(["zstd", "-T0", "-19", "-q", "-f", "-o", str(packed), str(raw)], step="zstd")
    raw.unlink(missing_ok=True)
    say("done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed


def build_appliance(work: pathlib.Path) -> pathlib.Path:
    """Build easyfsmod's netbsd appliance disk: sets -> configure -> inject agent -> makefs -> zstd.

    NO boot, NO chroot - offline, like the freebsd/debian appliance builders.
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    root = work / "root"
    root.mkdir(parents=True, exist_ok=True)

    if not (root / "sbin/init").exists():
        base = "%s/NetBSD-%s/amd64/binary" % (MIRROR, VERSION)
        for name in SETS:
            tar = fetch("%s/sets/%s.tar.xz" % (base, name), work / (name + ".tar.xz"))
            say("unpacking %s" % tar.name)
            # `tar`, not tarfile: these sets carry `./etc/...` paths and tarfile mis-places them
            # (MEASURED in microvm: init then finds no /etc/rc.d). `tar -xJf` lays them correctly.
            r = subprocess.run(["tar", "xJf", str(tar), "-C", str(root)],
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise SystemExit("untar %s: %s" % (name, r.stderr[-400:]))
        if not (root / "etc/rc.d").is_dir():
            raise SystemExit("etc/rc.d missing after unpack - the sets did not unpack")
    else:
        say("root tree already unpacked")

    configure(root, hostname=os.environ.get("EASYVM_HOSTNAME", "easyfsmod-netbsd"),
              user=os.environ.get("EASYVM_USER", "vmuser"),
              password=os.environ.get("EASYVM_PASSWORD", "vmpass"))
    from .agent_inject import inject_netbsd
    inject_netbsd(root, work)


    # the FreeBSD toolchain's makefs (UFS2 at SBLOCK_UFS2; NetBSD's kernel understands it).
    from .freebsd import _freebsd_makefs, _check_ufs2_superblock
    makefs = _freebsd_makefs(work)
    if makefs is None:
        raise SystemExit("no FreeBSD toolchain makefs under %s/freebsd-obj/**/legacy/bin/makefs" % work)
    raw = work / "netbsd.raw"
    run([makefs, "-t", "ffs", "-s", MAKEFS_SIZE, "-f", MAKEFS_INODES, "-o", "version=2",
         str(raw), str(root)], step="makefs (UFS2)")
    _check_ufs2_superblock(raw)  # NetBSD boots UFS2 the same; UFS1 would cap at 2 GiB / 2038
    # appliance system disk 8 GiB, hole-digged sparse (not the 128 GiB target disk).
    _sparse_ufs(raw, APPLIANCE_GIB)
    say("compressing %s -> .zst" % raw.name)
    packed = raw.with_name(raw.name + ".zst")
    run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(raw)], step="zstd")
    raw.unlink(missing_ok=True)
    say("done: %s (%d MiB on the wire)" % (packed.name, packed.stat().st_size >> 20))
    return packed


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="netbsd.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    a = ap.parse_args()
    build_appliance(pathlib.Path(a.work))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
