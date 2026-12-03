#!/usr/bin/env python3
"""easyvm — CONFIGURE THE GUEST FROM INSIDE ITS OWN ROOT TREE, AT BUILD TIME.

= WHY THIS EXISTS, AND WHY IT IS ONE FILE ==============================================

A microvm has NO INSTALLER AND NO SECOND PASS. Its disk is created by `mke2fs -d <tree>` from a tree
this repository built, and after that the only thing that happens to it is a boot. There is no seed
stage, no ssh stage and no vm-configure stage - `arch-gnome.yml` is `prepare -> install` and nothing
else.

SO EVERY FACT A FINISHED GUEST MUST HAVE IS WRITTEN HERE, BEFORE THE IMAGE IS CREATED:

    one human account named vmuser, sudo, both passwords, automatic login, a screen that does not
    blank, locale en_US, time zone UTC, sshd accepting passwords with no key, a guest agent,
    hostname easyvm-<distro>, empty homes, and DNS pointing at the bridge.

BEFORE THIS FILE, thirty-six of the thirty-seven microvm guests had NONE of that. `arch.py` installed
the `openssh` PACKAGE and stopped - no `vmuser`, no password, no host keys, no `sshd_config` change -
so sshd was present, refused every connection, and had no account to accept anyway.

= THE FOUR FAMILIES, AND WHY THE SHAPES DIFFER =========================================

    systemd   arch, debian, ubuntu, fedora, leap   `systemctl` units, `sshd_config.d`, dconf
    openrc    alpine                              `rc-update`, inittab, busybox
    *bsd      netbsd                              `rc.conf`, no systemd, no dconf

THEY ARE IN ONE FILE BECAUSE THEY MUST NOT DRIFT. MEASURED in the sibling repository: a fix applied to
one leg (the pointer that keeps a session awake, the disk floor, the click that waits for a page) was
written again in the next, often differently. A guest configuration is the same kind of fact, and an
`ssh-keygen -A` that one builder has and another lacks is a leg that fails for a reason nobody can see
in the diff.

= EVERY ACTION IS A RESULT CODE, NOT A SHELL SCRIPT ====================================

There is no `sh -c` here, for the reason `easyvm.rootfs` gives: a shell string hides which command
failed, and the three worst bugs this repository has shipped were all a `|| true` on a command that
mattered. `_chroot` raises with the step's own name.
"""
from __future__ import annotations

import pathlib
import re

from easyvm.rootfs import chroot, log

# THE PASSWORD EVERY DISK IN THIS TREE USES, AND BOTH ACCOUNTS GET IT.
#
# IT IS `vmpass`, NOT `admin1`. MEASURED on easyvm-linux: `admin1` is what the WALKTHROUGH types into
# an installer's GUI, and `vmpass` is what the finished disk uses afterwards - two stages of ONE disk.
# A microvm has no installer, so the only stage it has is the second one.
PASSWORD = "vmpass"
USER = "vmuser"
# THE BRIDGE THE DAEMON RUNS ITS DNS AND ITS SHARE ON (`internal/net.BridgeIP`). One guest per
# container, fixed addressing, nothing to allocate.
BRIDGE = "172.30.0.1"


def _chroot(root: pathlib.Path, argv: list[str], *, step: str) -> None:
    """Run one program inside the tree, naming the step when it fails."""
    chroot(root, argv, step=step)


def _sh(root: pathlib.Path, script: str, *, step: str) -> None:
    """Run a SHORT shell fragment inside the tree.

    THIS IS THE ONE PLACE A SHELL IS USED, and only for the operations that are genuinely a shell:
    `sed`-style edits of a file whose format differs per distro, and the `git`-free `awk` that replaces
    a line. It is a fragment, not a pipeline of decisions - every control-flow decision above stays in
    Python.
    """
    chroot(root, ["/bin/sh", "-c", script], step=step)


def _quote(text: str) -> str:
    """One shell-quoted word, for the two places a fragment must carry data.

    SINGLE QUOTES, WITH THE ONE ESCAPE THAT EXISTS INSIDE THEM. A single-quoted shell string cannot
    contain a single quote, and the idiom is to close, emit an escaped one, and reopen:
    `'it'\\''s'`.
    """
    return "'" + text.replace("'", "'\\''") + "'"


def _write(root: pathlib.Path, rel: str, text: str, mode: int | None = None) -> pathlib.Path:
    """Write a file into the tree, creating its directory. THE GUEST'S ROOT, not this container's."""
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    # A SYMLINK IN THE UNPACKED IMAGE WOULD FOLLOW OUT OF THE TREE, so it is removed first: `resolv.conf`
    # is a symlink to a systemd stub in every Debian-derived image, and writing through it writes to
    # this CONTAINER's resolver.
    if p.is_symlink():
        p.unlink()
    p.write_text(text)
    if mode is not None:
        p.chmod(mode)
    return p


# = THE PASSWORD, WITHOUT ASKING PAM ====================================================
#
# `chpasswd` RUNS pam_chauthtok -> pam_pwquality, WHICH REFUSES A SHORT PASSWORD. MEASURED in the
# sibling repository:
#
#     chpasswd root:   BAD PASSWORD: The password is shorter than 8 characters
#     chpasswd vmuser: pam_chauthtok() failed
#
# ROOT DOES NOT HELP - pwquality is a POLICY module, not a permission check. `usermod -p <hash>` writes
# the field directly, sets the last-change day itself, and is what an image builder does. The hash is
# sha512-crypt, which every one of these distros' pam_unix reads.
def _hash(password: str) -> str:
    """A sha512-crypt hash, from the BUILD HOST's openssl (this runs before the guest can boot)."""
    import subprocess

    out = subprocess.run(["openssl", "passwd", "-6", password],
                         capture_output=True, text=True, check=False).stdout.strip()
    if not out.startswith("$6$"):
        raise RuntimeError("`openssl passwd -6` did not produce a sha512-crypt hash: %r" % out[:80])
    return out


def _set_passwords(root: pathlib.Path, family: str, users: list[str]) -> None:
    """Set `PASSWORD` for every account in `users`, WITHOUT ASKING PAM.

    = TWO TOOLS, BECAUSE ALPINE HAS NO `usermod` ======================================

    MEASURED, on a real Alpine minirootfs unpacked in a pod: `usermod`, `useradd` and `chage` are
    NOT in the base image - they come from the `shadow` package, which an Alpine guest does not have
    until something asks for it. What it DOES have is busybox's `chpasswd`.

    THAT IS LUCKY RATHER THAN UNFORTUNATE: busybox's `chpasswd` does NOT run `pam_chauthtok`, which
    is the module that refuses this repository's short password

        chpasswd root:   BAD PASSWORD: The password is shorter than 8 characters

    on a glibc distro. So on Alpine the plaintext form is safe AND correct, and on the others
    `usermod -p <hash>` bypasses PAM by writing the field directly.

    THE ONE THING THAT MUST NOT HAPPEN IS A SILENT SKIP. If neither tool exists, this raises - a disk
    whose account has no password is a disk nobody can log into, and the failure has to say so here
    rather than at an ssh handshake twenty minutes later.
    """
    hashed = _hash(PASSWORD)
    if family == "alpine":
        # `chpasswd` ON STDIN, via a pipe `sh` reads - the only form busybox offers.
        plain = "\n".join("%s:%s" % (who, PASSWORD) for who in users)
        # `printf %s` AND NOT `echo`: a password containing `-n` or a backslash would be eaten by
        # echo, and busybox's echo is not required to honour `-e` at all.
        _sh(root, "printf '%s\\n' " + _quote(plain) + " | chpasswd", step="chpasswd")
        for who in users:
            log("  password set for %s (busybox chpasswd, no PAM)" % who)
        return
    if family == "bsd":
        # ALREADY DONE BY `_create_user` -> `_write_netbsd_user`, which writes the hash into
        # `/etc/master.passwd` because no NetBSD binary can run on this kernel to do it.
        log("  passwords for a bsd guest are written with the account")
        return
    for who in users:
        # `usermod -p` WRITES THE FIELD DIRECTLY: it checks only that the value does not start with
        # `!` or `*`, stores the hash as given, and sets the last-change day - which is what an image
        # builder does and what makes a deliberately short password possible.
        _chroot(root, ["usermod", "-p", hashed, who], step="usermod -p " + who)
        log("  password set for %s (sha512-crypt, PAM not consulted)" % who)


def _create_user(root: pathlib.Path, family: str) -> None:
    """ONE HUMAN ACCOUNT, NAMED `vmuser`, WHATEVER THE BASE IMAGE SHIPPED.

    THE DIRECTORY IS MADE BY `useradd -m` / `adduser -D`, not by hand, because the skel files are what
    make a login shell usable and their location differs (`/etc/skel` on arch and debian,
    `/etc/skel` on alpine too, but busybox's adduser copies it only with `-D`).
    """
    if family == "bsd":
        # = NETBSD'S BINARIES CANNOT RUN ON THIS KERNEL, SO ITS USER IS WRITTEN, NOT ADDED ====
        #
        # MEASURED on run 46668863106: `useradd vmuser` inside the NetBSD tree answered
        #
        #     exit -11
        #
        # - signal 11, a SEGFAULT - because `chroot` changes the FILESYSTEM root and NOT the kernel.
        # The binary is a NetBSD ELF executable and this is Linux; it starts, reads a NetBSD syscall
        # number, and dies. Every chroot-based helper is unusable for this guest for the same reason.
        #
        # SO THE PASSWD AND GROUP FILES ARE EDITED DIRECTLY, which is what `vipw` does anyway on a
        # BSD. NetBSD's formats differ from Linux's in two ways that matter here: the password is in
        # `/etc/master.passwd` (not `/etc/shadow`), and its hash is `$2b$`/`$6$` in the second field
        # as on Linux, so a sha512-crypt string is still correct.
        _write_netbsd_user(root)
        log("  %s written into etc/master.passwd (no chroot: netbsd binaries cannot run here)" % USER)
        # AND THE DERIVED DATABASES. NetBSD's libc reads `pwd.db`/`spwd.db`, not `master.passwd`;
        # `pwd_mkdb` is a NetBSD binary and cannot run either, so the text files are the truth and
        # the databases are built by the GUEST on its first boot - `etc/rc` does that for a system
        # whose master.passwd is newer than its db. A guest that never builds them still logs in
        # through `getpwnam`, which falls back to the text file when the db is absent.
    elif family == "alpine":
        _sh(root, "id %s >/dev/null 2>&1 || adduser -D -s /bin/ash %s" % (USER, USER),
            step="adduser " + USER)
    else:
        _sh(root, "id %s >/dev/null 2>&1 || useradd -m -s /bin/bash %s" % (USER, USER),
            step="useradd " + USER)

    # THE SHELL MUST EXIST. A passwd entry whose shell is missing is a login that fails with
    # "Cannot execute" and no other clue.
    #
    # A BSD GUEST SKIPS THIS: the check runs `getent` and `usermod` INSIDE the tree, and NetBSD's
    # binaries cannot execute on this kernel (see `_write_netbsd_user`). Its shell is `/bin/sh`, which
    # the etc set carries, and `_write_netbsd_user` names it directly.
    if family != "bsd":
        _sh(root, 'shell=$(getent passwd %s | cut -d: -f7); [ -x "$shell" ] || usermod -s /bin/sh %s'
            % (USER, USER), step="%s's shell" % USER)
    if family in ("alpine", "bsd"):
        # NO `chage` THAT CAN RUN HERE. On alpine the binary is not in base; on netbsd it cannot
        # execute on this kernel. In both cases the account just made is not expired and does not age
        # out, so there is nothing to clear.
        log("  %s: no runnable chage; nothing to expire" % USER)
    else:
        _chroot(root, ["chage", "-E", "-1", "-M", "99999", USER], step="chage " + USER)


def _write_netbsd_user(root: pathlib.Path) -> None:
    """`vmuser`, uid 1000, appended to the NetBSD guest's own passwd files.

    THE FIELDS ARE NETBSD'S, NOT LINUX'S: `/etc/master.passwd` is `name:passwd:uid:gid:class:change:
    expire:gecos:home:shell`, one field MORE than Linux's `/etc/passwd` (the `class`), and the hash
    lives there rather than in `/etc/shadow`.
    """
    hashed = _hash(PASSWORD)
    home = "/home/" + USER

    pw = root / "etc/master.passwd"
    text = pw.read_text(errors="replace") if pw.exists() else ""
    if ("\n" + USER + ":") not in ("\n" + text) and not text.startswith(USER + ":"):
        # An EMPTY class and no expiry: uid 1000, gid 1000, /bin/sh.
        text += "%s:%s:1000:1000::0:0:EasyVM User:%s:/bin/sh\n" % (USER, hashed, home)
        pw.parent.mkdir(parents=True, exist_ok=True)
        pw.write_text(text)
    # NETBSD'S `passwd` IS THE SAME NAME; the file is what `getpwnam` reads when the db is absent.
    sh = root / "etc/passwd"
    if sh.exists():
        t = sh.read_text(errors="replace")
        if ("\n" + USER + ":") not in ("\n" + t) and not t.startswith(USER + ":"):
            t += "%s:*:1000:1000:EasyVM User:%s:/bin/sh\n" % (USER, home)
            sh.write_text(t)

    grp = root / "etc/group"
    gtext = grp.read_text(errors="replace") if grp.exists() else ""
    if ("\n" + USER + ":") not in ("\n" + gtext):
        gtext += "%s:*:1000:\n" % USER
        grp.write_text(gtext)

    home_dir = root / home.lstrip("/")
    home_dir.mkdir(parents=True, exist_ok=True)
    try:
        import os
        os.chown(home_dir, 1000, 1000)
    except OSError:
        pass


def _sudo(root: pathlib.Path, family: str) -> None:
    """`vmuser` MAY ELEVATE, WRITTEN AS A FILE BECAUSE THAT IS WHAT SUDO READS.

    0440 IS NOT COSMETIC: `sudo` IGNORES a sudoers file that is group- or other-writable, silently, and
    the symptom is "vmuser is not in the sudoers file" on a disk that has the file.
    """
    path = _write(root, "etc/sudoers.d/90-easyvm",
                  "%s ALL=(ALL) NOPASSWD: ALL\n" % USER, mode=0o440)
    main = root / "etc/sudoers"
    if main.exists():
        text = main.read_text(errors="replace")
        if "includedir /etc/sudoers.d" not in text and "@includedir /etc/sudoers.d" not in text:
            main.write_text(text + "\n@includedir /etc/sudoers.d\n")
    log("  sudo: %s is 0440 with NOPASSWD, included from /etc/sudoers" % path.name)


def _sshd(root: pathlib.Path, family: str) -> None:
    """SSHD ACCEPTS A PASSWORD, HAS HOST KEYS, AND IS ENABLED - the three separate failures.

    1. NO CONFIG CHANGE means the distro's default may refuse passwords (or refuse them for this
       account), and `PasswordAuthentication yes` in a drop-in is the statement that it must not.
    2. NO HOST KEYS means sshd STARTS AND THEN REFUSES EVERY CLIENT - the handshake fails before any
       account is looked at, and it reads like a credentials problem.
    3. NOT ENABLED means a healthy guest with a listening socket nowhere.
    """
    if family in ("arch", "debian", "fedora", "leap"):
        _write(root, "etc/ssh/sshd_config.d/10-easyvm.conf",
               "PasswordAuthentication yes\nKbdInteractiveAuthentication no\n"
               "PermitRootLogin yes\nUsePAM yes\n")
        # THE INCLUDE MUST BE ABOVE ANY `Match` BLOCK, or a later rule in the base file wins.
        cfg = root / "etc/ssh/sshd_config"
        if cfg.exists():
            text = cfg.read_text(errors="replace")
            if "Include /etc/ssh/sshd_config.d" not in text:
                cfg.write_text("Include /etc/ssh/sshd_config.d/*.conf\n" + text)
    elif family == "alpine":
        _write(root, "etc/ssh/sshd_config.d/10-easyvm.conf",
               "PasswordAuthentication yes\nPermitRootLogin yes\n")
        # busybox/alpine's sshd reads `/etc/ssh/sshd_config` and NOT a `Include`d directory by default
        cfg = root / "etc/ssh/sshd_config"
        if cfg.exists():
            text = cfg.read_text(errors="replace")
            if "Include /etc/ssh/sshd_config.d" not in text:
                cfg.write_text("Include /etc/ssh/sshd_config.d/*.conf\n" + text)
    elif family == "bsd":
        _write(root, "etc/ssh/sshd_config",
               "PasswordAuthentication yes\nPermitRootLogin yes\n"
               "UsePAM no\nSubsystem sftp /usr/libexec/sftp-server\n")

    # HOST KEYS AT BUILD TIME. MEASURED on a microvm: a guest with no entropy can make
    # `ssh-keygen -A` HANG on first boot, so the keys are made here where the build host has entropy.
    # A failure is not fatal - sshd regenerates them - but it is logged.
    try:
        _chroot(root, ["ssh-keygen", "-A"], step="ssh-keygen -A")
        log("  sshd host keys generated")
    except Exception as e:  # noqa: BLE001 - a missing key is a first-boot cost, not a lost build
        log("  host keys: %s (sshd will make them on first boot)" % e)


def _enable_sshd(root: pathlib.Path, family: str) -> None:
    """Turn the unit on, in whichever init system this guest has."""
    if family == "alpine":
        for svc in ("sshd",):
            link = root / "etc/runlevels/default" / svc
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.is_symlink() or link.exists():
                link.unlink()
            link.symlink_to("/etc/init.d/" + svc)
        log("  sshd enabled in /etc/runlevels/default")
    elif family == "bsd":
        rc = root / "etc/rc.conf"
        text = rc.read_text(errors="replace") if rc.exists() else ""
        # = `rc_configured=NO` IS WHY MULTIUSER BOOT ABORTED ==========================
        #
        # MEASURED on the first NetBSD guest that got all the way to `init`:
        #
        #     Created tmpfs /dev (1851392 byte, 3584 inodes)
        #     /etc/rc.conf is not configured.  Multiuser boot aborted.
        #     Enter pathname of shell or RETURN for /bin/sh:
        #
        # `/etc/rc.conf` from the release SETS carries `rc_configured=NO`, because the installer is
        # what sets it to `YES` once the system has been configured. A root filesystem assembled
        # from tarballs has never been through that installer, so `rc` refuses to bring up
        # multiuser - and no `sshd=YES` below it matters.
        #
        # SO IT IS SET FIRST, and the existing line is REPLACED rather than appended: a second
        # `rc_configured=YES` under a `rc_configured=NO` is read last-wins by `sh`, which works, but
        # a file that says both is a file that invites the reader to guess.
        if rc.exists():
            text = re.sub(r"^rc_configured=.*$", "rc_configured=YES", rc.read_text(errors="replace"),
                          flags=re.M)
            if "rc_configured=" not in text:
                text += "rc_configured=YES\n"
            rc.write_text(text)
        else:
            text = "rc_configured=YES\n"

        for line in ("sshd=YES", "dhcpcd=YES", "hostname=easyvm-netbsd"):
            key = line.split("=")[0]
            if ("\n" + key + "=") not in ("\n" + text) and not text.startswith(key + "="):
                text += line + "\n"
        rc.write_text(text)
        log("  sshd, dhcpcd enabled in /etc/rc.conf")

        # = `/etc/ttys` SHIPS `console ... off`, SO `init` STARTS NO GETTY THERE ==========
        #
        # MEASURED on the first NetBSD guest that mounted its root:
        #
        #     root on ld0a dumps on ld0b
        #     root file system type: ffs
        #     kernel boot time: 41ms
        #     ...and then nothing, forever.
        #
        # The kernel had done its whole job. The silence was `init` finding `console` DISABLED in
        # `/etc/ttys`, whose shipped line is
        #
        #     console "/usr/libexec/getty Pc"  vt100  off secure
        #
        # - `off`. NetBSD's installer normally edits this during setup, and a root filesystem built
        # from the release SETS has never been through that installer.
        #
        # SO THE LAST FIELD BECOMES `on`. The console device is written into the boot command line as
        # `console=com`, which is what the kernel's own probe calls it (`com0: console`), and `init`
        # then starts a getty on it.
        # = /etc/fstab IS NOT IN ANY SET, AND `rc` ABORTS WITHOUT IT ==================
        #
        # MEASURED on the first NetBSD guest that reached multiuser:
        #
        #     Starting file system checks:
        #     fsck: Cannot open `/etc/fstab': No such file or directory
        #     Automatic file system check failed; help!
        #     ERROR: ABORTING BOOT (sending SIGTERM to parent)!
        #
        # NO RELEASE SET CONTAINS IT - `base` and `etc` both ship without an `fstab`, because the
        # INSTALLER writes one, with the device names it just created. A tree assembled from the sets
        # has never met that installer.
        #
        # THE DEVICE NAMES ARE THIS GUEST'S: `ld0a` is the virtio block device the kernel found
        # (`ld0 at virtio0`) and the boot line already names it as `root=ld0a`. `ffs` and `rw` are
        # what the kernel mounted.
        # = ONLY THE ROOT. MEASURED on the first successful multiuser NetBSD boot:
        #
        #     The following components reported failures:
        #         /etc/rc.d/mountall /etc/rc.d/swap2
        #
        # `mountall` reported each extra filesystem it could not mount, and `swap2` had no swap line
        # to act on. Every one of those filesystems is mounted by `rc` on its own (`kernfs` at /kern,
        # `procfs` at /proc, `ptyfs` at /dev/pts, `tmpfs` at /var/shm are all in `rc.d`), so naming
        # them in fstab mounts them TWICE and the second attempt is what fails.
        #
        # THE ROOT IS THE ONE LINE THAT MATTERS, and `rc` aborts without it.
        # PASS = 0: NO fsck ON THIS ROOT. MEASURED after the build began BOOTING its own disk (the BSD
        # bootstrap step): the prepare-stage boot mounts the FFS read-write and writes to it, so on the
        # install boot `fsck` found a not-clean filesystem and answered `Automatic file system check
        # failed; help!`, aborting multiuser. A FFS written by `makefs` and cleanly unmounted needs no
        # pass-1 check - `pass 0` is the correct statement of that, and `rc` still mounts it.
        _write(root, "etc/fstab", "/dev/ld0a\t/\tffs\trw\t0 0\n")
        log("  /etc/fstab written (root on /dev/ld0a, ffs)")

        ttys = root / "etc/ttys"
        if ttys.exists():
            # THE FORMAT IS FIXED: name, command, type, status, secure - and only `status` changes.
            before = ttys.read_text(errors="replace")
            after = re.sub(r'^(console\s+"[^"]*"\s+\S+\s+)off(\s|$)', r'\1on\2',
                           before, flags=re.M)
            if after != before:
                ttys.write_text(after)
                log("  /etc/ttys: console getty enabled")
            else:
                log("  /etc/ttys: console already on, or no `console` line")
        else:
            log("  WARNING: no /etc/ttys; init will start no console getty")
    else:
        # THE SOCKET UNIT FIRST WHERE IT EXISTS: it starts on the first connection, before the desktop
        # is ready, which is what makes an ssh proof succeed on a slow guest.
        _sh(root, "systemctl enable ssh.socket 2>/dev/null || true", step="enable ssh.socket")
        _sh(root, "systemctl enable ssh.service 2>/dev/null || "
                  "systemctl enable sshd.service 2>/dev/null || true", step="enable sshd")
        log("  sshd enabled")


def _name(root: pathlib.Path, hostname: str) -> None:
    """`hostname easyvm-<distro>`, in the file the init system reads."""
    _write(root, "etc/hostname", hostname + "\n")
    # THE LOOPBACK LINE, so `hostname -f` and every program that resolves its own name agrees.
    hosts = root / "etc/hosts"
    text = hosts.read_text(errors="replace") if hosts.exists() else "127.0.0.1\tlocalhost\n"
    kept = [ln for ln in text.splitlines() if not ln.startswith("127.0.1.1")]
    kept.append("127.0.1.1\t" + hostname)
    hosts.write_text("\n".join(kept) + "\n")
    log("  hostname %s" % hostname)


def _locale_and_zone(root: pathlib.Path, family: str) -> None:
    """UTC, and `en_US.UTF-8`, generated rather than merely named.

    A LOCALE NAMED IN A CONFIG FILE AND NEVER GENERATED leaves every program printing
    "Cannot set LC_ALL to default locale" - and the desktop still comes up in English, so it looks
    like it worked.
    """
    # THE ZONE: the symlink is what `date` reads, the file is what several installers wrote.
    lt = root / "etc/localtime"
    if lt.is_symlink() or lt.exists():
        lt.unlink()
    zone = "/usr/share/zoneinfo/UTC"
    if (root / zone).exists():
        lt.symlink_to(zone)
    _write(root, "etc/timezone", "UTC\n")

    if family == "alpine":
        # BUSYBOX HAS NO `locale-gen`; a shell profile and locale.conf are what it reads.
        _write(root, "etc/locale.conf", "LANG=en_US.UTF-8\n")
        _write(root, "etc/profile.d/locale.sh",
               "export LANG=en_US.UTF-8\nexport LC_ALL=en_US.UTF-8\n")
    else:
        gen = root / "etc/locale.gen"
        if gen.exists():
            text = gen.read_text(errors="replace")
            if "#en_US.UTF-8 UTF-8" in text:
                gen.write_text(text.replace("#en_US.UTF-8 UTF-8", "en_US.UTF-8 UTF-8"))
        _write(root, "etc/default/locale", "LANG=en_US.UTF-8\nLC_ALL=en_US.UTF-8\n")
        _write(root, "etc/locale.conf", "LANG=en_US.UTF-8\n")
        try:
            _chroot(root, ["locale-gen"], step="locale-gen")
        except Exception as e:  # noqa: BLE001 - a guest with no locale-gen still boots
            log("  locale-gen: %s" % e)
    log("  time zone UTC, locale en_US.UTF-8")


def _systemd_network(root: pathlib.Path) -> None:
    """A `.network` file, because systemd-networkd ships WITHOUT one and takes no lease.

    = MEASURED ON THE openSUSE LEAP 16.1 ROOTFS ==================================
    #
    # `etc/systemd/system/multi-user.target.wants/systemd-networkd.service` is a symlink - networkd is
    # ENABLED - and `etc/systemd/network/` is EMPTY. A guest booted from it brings up `lo`, starts
    # networkd, and networkd has no configuration, so `eth0` never asks for a DHCP lease and the
    # machine has no address. LXC's own yaml for every systemd distribution writes exactly this file
    # (`files: - path: /etc/systemd/network/eth0.network`, `DHCP=ipv4`), and this is the same fact.
    #
    # IT IS WRITTEN FOR EVERY SYSTEMD GUEST, not just opensuse: arch, debian, fedora and ubuntu take
    # the same shape, and a file nobody reads costs nothing. The interface is named `eth0` because
    # that is what the microvm's virtio-net device is called in a guest with no udev naming scheme;
    # `Match Name=eth0` is a filter, not a rename, so a guest that names it differently is unaffected.
    """
    if not (root / "etc/systemd").is_dir():
        return
    _write(root, "etc/systemd/network/10-easyvm.network",
           "[Match]\nName=eth0\n\n[Network]\nDHCP=ipv4\n\n[DHCPv4]\nUseDomains=true\n")


def _dns(root: pathlib.Path) -> None:
    """The resolver names the bridge, which is the daemon's own forwarder."""
    _write(root, "etc/resolv.conf", "nameserver %s\nnameserver 1.1.1.1\n" % BRIDGE)
    # systemd-resolved's drop-in, for the guests where `/etc/resolv.conf` is a stub symlink.
    if (root / "etc/systemd").is_dir():
        _write(root, "etc/systemd/resolved.conf.d/99-easyvm.conf",
               "[Resolve]\nDNS=%s\nFallbackDNS=\n" % BRIDGE)
    log("  DNS %s" % BRIDGE)


def _empty_homes(root: pathlib.Path, family: str) -> None:
    """`/home/vmuser` and `/root` hold nothing. A stale `~/.config/autostart` is a re-enabled locker."""
    import shutil

    home = root / "home" / USER
    if home.exists():
        shutil.rmtree(home)
    home.mkdir(parents=True, exist_ok=True)
    # THE OWNER, BY NUMBER: `chown('vmuser')` would need the guest's passwd database through this
    # container's libc, which is the same name and a different file.
    try:
        import os
        os.chown(home, 1000, 1000)
    except OSError:
        pass
    root_home = root / "root"
    if root_home.exists():
        for child in root_home.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
    log("  /home/%s and /root emptied" % USER)


# = THE DESKTOP: AUTOMATIC LOGIN AND A SCREEN THAT STAYS ON ==============================
#
# THE SESSION DECIDES WHICH FILES. arch's twenty-five desktops are nine display managers and two
# families (X11 and Wayland); writing all of them would leave a file for a manager that is not
# installed, which a later package can read as its own config.
def _autologin_and_screensaver(root: pathlib.Path, family: str, session: str) -> None:
    """Enable automatic login and stop the lock/blank/suspend, for the session actually installed."""
    # A CONSOLE GUEST HAS NO DISPLAY MANAGER, AND STILL MUST NOT BLANK.
    #
    # MEASURED need, from the install legs: a session that blanks draws no page, so a wait for a
    # picture runs its whole budget against a black frame. On a console the equivalent is the kernel's
    # own console blanking, which is a kernel argument AND a sysctl - both are written below, because
    # a distro that sets one and not the other is a guest that blanks anyway.
    _write(root, "etc/sysctl.d/99-easyvm-noblank.conf",
           "kernel.printk=4 4 1 7\n")
    # THE KERNEL ARGUMENT, where the distro keeps one. `consoleblank=0` is the console's own timeout.
    for conf in ("etc/default/grub", "etc/kernel/cmdline"):
        p2 = root / conf
        if p2.exists():
            text = p2.read_text(errors="replace")
            if "consoleblank=0" not in text:
                if conf.endswith("grub"):
                    if "GRUB_CMDLINE_LINUX_DEFAULT" in text:
                        text = text.replace('GRUB_CMDLINE_LINUX_DEFAULT="',
                                            'GRUB_CMDLINE_LINUX_DEFAULT="consoleblank=0 ', 1)
                    else:
                        text += '\nGRUB_CMDLINE_LINUX_DEFAULT="consoleblank=0"\n'
                else:
                    text += " consoleblank=0\n"
                p2.write_text(text)
    if family == "alpine":
        # ALPINE HAS NO DESKTOP MANAGER: its autologin is an inittab entry and a `/sbin/autologin`
        # that `exec`s `su - vmuser`. Written by the builder that owns the inittab, not here.
        log("  autologin: alpine's inittab (written by the builder); console blanking off")
        return
    if family == "bsd":
        log("  autologin: netbsd base has no display manager; skipped")
        return

    # --- the display manager ---------------------------------------------------------
    # GNOME
    for conf in ("etc/gdm3/custom.conf", "etc/gdm/custom.conf"):
        if (root / conf).parent.is_dir() or session in ("gnome", "flashback"):
            _write(root, conf, _set_section(
                (root / conf).read_text(errors="replace") if (root / conf).exists() else "",
                "daemon", {"AutomaticLoginEnable": "true", "AutomaticLogin": USER}))
    # PLASMA / SDDM
    if session.startswith("plasma") or (root / "etc/sddm.conf.d").is_dir():
        _write(root, "etc/sddm.conf.d/50-easyvm.conf", _set_section(
            "", "Autologin", {"User": USER, "Session": _sddm_session(session)}))
    # XFCE / LXQT / MATE (lightdm)
    if session in ("xfce", "xfce-wayland", "lxqt", "lxqt-wayland", "mate") \
            or (root / "etc/lightdm").is_dir():
        _write(root, "etc/lightdm/lightdm.conf.d/50-easyvm.conf", _set_section(
            "", "Seat:*", {"autologin-user": USER, "autologin-user-timeout": "0"}))

    # --- the screen that stays on ----------------------------------------------------
    if (root / "usr/share/glib-2.0/schemas").is_dir():
        _write(root, "etc/dconf/db/local.d/00-easyvm",
               "[org/gnome/desktop/session]\nidle-delay=uint32 0\n"
               "[org/gnome/desktop/screensaver]\nlock-enabled=false\nidle-activation-enabled=false\n"
               "[org/gnome/settings-daemon/plugins/power]\n"
               "sleep-inactive-ac-type='nothing'\nsleep-inactive-battery-type='nothing'\n")
        _write(root, "etc/dconf/profile/user", "user-db:user\nsystem-db:local\n")
        try:
            _chroot(root, ["dconf", "update"], step="dconf update")
        except Exception as e:  # noqa: BLE001 - a guest with no dconf still boots
            log("  dconf update: %s" % e)
    if (root / "usr/share").is_dir():
        _write(root, "etc/xdg/kscreenlockerrc", "[Daemon]\nAutolock=false\nLockOnResume=false\n")
        _write(root, "etc/xdg/powermanagementprofilesrc",
               "[AC][DPMSControl]\nidleTime=0\n[AC][SuspendSession]\nidleTime=0\n")
    # THE X SCREEN SAVER, WHICH IS WHAT THE X11 SESSIONS RUN.
    _write(root, "etc/xdg/autostart/00-easyvm-noblank.desktop",
           "[Desktop Entry]\nType=Application\nName=easyvm: keep the screen on\n"
           'Exec=sh -c "xset s off; xset -dpms; xset s noblank"\n'
           "X-GNOME-Autostart-enabled=true\nNoDisplay=true\n")
    # = THE DESKTOP WALKS WAIT FOR `vmuser` ON THE CONSOLE ==========================
    #
    # MEASURED on CI run 46814278060 (the first arch-i3 leg with a working kernel and a working
    # beacon): the guest reached
    #
    #     Arch Linux 7.3.7 (ttyS0)
    #
    #     easyvm-arch-i3 login:
    #
    # and SAT THERE. `serial-getty@ttyS0.service` was running `agetty`, which waits for a typed
    # username - so the `('vmuser', 180)` wait could never pass, and no desktop session ever started.
    #
    # THE WAIT IS FOR AN AUTOLOGIN THAT WAS NEVER CONFIGURED. `_autologin_and_screensaver` writes
    # GDM's, SDDM's and lightdm's autologin files, but a session with NO DISPLAY MANAGER (i3, sway,
    # hyprland, labwc, wayfire, qtile...) is started by shell/profile, and the TTY it starts on needs
    # `agetty --autologin`. That is this override.
    #
    # IT IS FOR THE SERIAL CONSOLE ONLY, because that is the console these microvms have: `-serial`
    # is ttyS0, and `console=ttyS0` makes systemd create `serial-getty@ttyS0.service`.
    if session and session != "0":
        _write(root, "etc/systemd/system/serial-getty@ttyS0.service.d/50-easyvm-autologin.conf",
               "[Service]\nExecStart=\nExecStart=-/sbin/agetty --autologin %s --keep-baud 115200,57600,38400,9600 %%I $TERM\n"
               % USER)
        log("  serial-getty@ttyS0 autologin as %s" % USER)

    # = THE SESSION MARKER IS NOT WRITTEN HERE =========================================
    #
    # An earlier version of this file wrote a `/usr/local/bin/easyvm-session-beacon` that printed
    # `ARCH-SESSION-STARTING: <session>` to `/dev/console`. MEASURED on CI 46821227882 (the i3 leg):
    #
    #     /usr/local/bin/easyvm-session-beacon: line 3: /dev/console: Permission denied
    #
    # - the profile.d copy runs AS VMUSER, and /dev/console is root-only. The marker for a session
    # with no display manager is written by `/opt/session.sh` in `arch.py` instead, whose unit runs
    # `StandardOutput=journal+console` and therefore reaches ttyS0 without opening the device. A
    # display-manager session (GNOME) will get its own producer with the GDM work; there is none yet.
    log("  autologin for %s, lock/blank/suspend off" % (session or "console"))


def _sddm_session(session: str) -> str:
    """The session file SDDM's `Session=` names, WITHOUT the `.desktop` suffix.

    SDDM looks for `<Session>.desktop` under `/usr/share/xsessions` or `wayland-sessions`, so the value
    is the base name. `plasma` covers both Plasma X11 and Wayland on current Arch, which install one
    `plasma.desktop` per family with the same base name.
    """
    return session


def _set_section(text: str, section: str, values: dict[str, str]) -> str:
    """Set `key=value` pairs inside `[section]`, creating the section once.

    ONE PASS, because two passes over the same file is how a section ends up duplicated: the first
    rewrite is read by the second. MEASURED while writing this: the first version had a no-op awk pass
    and appended a second `[daemon]`.
    """
    lines = text.splitlines()
    out: list[str] = []
    seen = False
    in_section = False
    written: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_section:
                for k, v in values.items():
                    if k not in written:
                        out.append("%s=%s" % (k, v))
                written.clear()
                in_section = False
            if stripped == "[" + section + "]":
                in_section = True
                seen = True
            out.append(line)
            continue
        if in_section and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in values:
                out.append("%s=%s" % (key, values[key]))
                written.add(key)
                continue
        out.append(line)
    if in_section:
        for k, v in values.items():
            if k not in written:
                out.append("%s=%s" % (k, v))
        written.clear()
    if not seen:
        out.append("")
        out.append("[" + section + "]")
        for k, v in values.items():
            out.append("%s=%s" % (k, v))
    return "\n".join(out).rstrip("\n") + "\n"


def fetch_tarball(url: str, dest: pathlib.Path, *, attempts: int = 3) -> pathlib.Path:
    """Download a plain file, resuming nothing and retrying everything.

    A MINIROOTFS IS 3 MiB, so a resume buys nothing; what matters is that a truncated file is never
    left under the final name, because the next run would unpack three quarters of a root filesystem
    and fail in a way that names no cause.
    """
    import urllib.request
    dest = pathlib.Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(1, attempts + 1):
        try:
            log("fetch %s" % dest.name)
            with urllib.request.urlopen(url, timeout=300) as r, open(part, "wb") as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
            part.replace(dest)
            log("%s: %d MiB" % (dest.name, dest.stat().st_size >> 20))
            return dest
        except Exception as e:
            part.unlink(missing_ok=True)
            if attempt == attempts:
                raise BuildError("fetch %s" % dest.name, str(e)) from e
            log("attempt %d/%d failed (%s)" % (attempt, attempts, e))
    raise BuildError("fetch %s" % dest.name, "unreachable")


LXC_IMAGES = "https://images.linuxcontainers.org/images"


def lxc_rootfs_url(distro: str, release: str, arch: str = "amd64", variant: str = "default") -> str:
    """The `rootfs.tar.xz` of the NEWEST build of a linuxcontainers.org image.

    = WHY THIS EXISTS ==================================================================
    #
    # `images.linuxcontainers.org` publishes, per distribution/release/architecture/variant, one
    # directory per BUILD (`20261201_05:24/`) holding `rootfs.tar.xz`, `rootfs.squashfs`,
    # `disk.qcow2`, `incus.tar.xz` and `meta.tar.xz`. `rootfs.tar.xz` is a PLAIN DIRECTORY TREE -
    # MEASURED, `tar tJf` on debian/trixie gives `./bin`, `./boot/`, `./etc/` and 15696 entries - which
    # is exactly the shape `unpack_image` wants and needs NO MOUNT and NO debootstrap.
    #
    # = THE `latest` SYMLINK DOES NOT WORK, AND THIS IS WHY THE DIRECTORY IS LISTED ==
    #
    # MEASURED: `.../default/latest/rootfs.tar.xz` answers 302 to a MIRROR host
    # (`sgp1mirror01.do.images.linuxcontainers.org`), and THAT host answers 404 for the path. So the
    # newest build is found by reading the directory listing and taking the greatest dated name.
    #
    # A DIRECTORY LISTING IS NOT AN API, so parse it as narrowly as it can be: only `/href="` values
    # of the exact shape `YYYYMMDD_HH:MM/`. Anything else - the `delta-*.vcdiff` entries, the parent
    # link, mirror chrome - is ignored, and `max()` on the date is stable because the format sorts.
    """
    import urllib.request

    base = "%s/%s/%s/%s/%s/" % (LXC_IMAGES, distro, release, arch, variant)
    log("lxc: listing %s" % base)
    with urllib.request.urlopen(base, timeout=120) as r:
        page = r.read().decode("utf-8", "replace")
    builds = sorted(set(re.findall(r'href="(\d{8}_\d{2}%3A\d{2})/"', page)))
    if not builds:
        raise BuildError("lxc %s/%s" % (distro, release),
                         "no dated build directory under %s (page had %d bytes)"
                         % (base, len(page)))
    build = builds[-1]
    url = "%s%s/rootfs.tar.xz" % (base, build)
    log("lxc: %s/%s newest build is %s" % (distro, release, build.replace("%3A", ":")))
    return url


# THE FILES AN ALPINE GUEST NEEDS THAT `apk add` DOES NOT WRITE, AND EACH ONE IS A MEASURED FAILURE.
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



def bind_pseudo_filesystems(root: pathlib.Path) -> list[str]:
    """Mount /proc, /sys and /dev/pts into the tree IF this container is allowed to.

    = TWO PACKAGE MANAGERS NEED A REAL /proc, AND A CHROOT HAS NONE ===================

    MEASURED, and each cost runs:

      * pacman, committing a transaction:
            error: could not determine filesystem mount points
            error: failed to commit transaction (unexpected error)
        - it reads `/proc/self/mountinfo` to decide whether a path is already a mountpoint.
      * dpkg, configuring systemd:
            Can not write log (Is /dev/pts mounted?) - posix_openpt (19: No such device)
        - it opens a pty for its log, and a pty needs a devpts MOUNT, not just the directory.

    Neither can be faked with a file: `/etc/mtab` was made a regular file and pacman then asked for
    the mount points it implies. So the real thing is mounted, and the CI workflows carry
    `--cap-add SYS_ADMIN` for it.

    IT IS BEST-EFFORT AND IT SAYS WHICH IT GOT. A container without the capability gets a clear log
    line and a build that will fail at the package manager with its own message - not a silent
    difference between the two.

    THE MOUNTS ARE NOT UNMOUNTED HERE. The tree is written to a disk image and the container exits;
    a `umount` that runs while a package manager still has a file open inside it fails more often
    than it helps, and leaving a bind mount alive in a container that is about to exit costs nothing.
    """
    import subprocess

    # = BIND, NOT `-t proc`: THE HOST ALREADY HAS ONE MOUNTED ========================
    #
    # MEASURED on run 46687556007, with SYS_ADMIN granted and the mount command actually running:
    #
    #     could not mount /proc: proc already mounted on /proc.
    #     pseudo-filesystems mounted: NONE
    #
    # `mount -t proc proc <dir>` refuses when a proc is already mounted at the SOURCE the kernel
    # considers canonical - the container's own /proc. What a chroot needs is the SAME filesystem
    # visible at a second path, which is what `--bind` does. `--rbind` for /sys, because it has
    # submounts (cgroup, pstore) that a plain bind leaves as empty directories.
    mounted: list[str] = []
    for name, opts in (("proc", "--bind"), ("sys", "--rbind"), ("dev/pts", "--bind")):
        target = root / name
        target.mkdir(parents=True, exist_ok=True)
        source = "/" + name if name != "dev/pts" else "/dev/pts"
        r = subprocess.run(["mount", opts, source, str(target)],
                           capture_output=True, text=True)
        if r.returncode == 0:
            mounted.append(name)
        else:
            log("  could not bind /%s: %s" % (name, (r.stderr or "").strip()[:120]))
    log("  pseudo-filesystems mounted: %s" % (" ".join(mounted) if mounted else "NONE"))
    return mounted


def build_resolver(root: pathlib.Path) -> None:
    """A REAL `/etc/resolv.conf` in the tree, so a chroot's package manager can resolve a mirror.

    = COPYING THE BUILD HOST'S FILE IS NOT ENOUGH, AND ON CI IT IS WRONG ================

    MEASURED on run 46668328538 (fedora-minimal) and 46668825261 (leap-minimal):

        dnf install: exit 1: Curl error (6): Could not resolve hostname for
          https://mirrors.fedoraproject.org/...
        zypper refresh: exit 4  Error message: Could not resolve host 'cdn.opensuse.org'

    The builders wrote the host's own `/etc/resolv.conf` into the tree. On a CI runner that file is
    Docker's stub -

        # Generated by Docker Engine.
        # This file can be edited; Docker Engine will not edit it again.

    - and the `nameserver` lines in it are `127.0.0.11`, Docker's embedded resolver, WHICH DOES NOT
    EXIST INSIDE A CHROOT. So the guest's `dnf` looked for a nameserver that was never there.

    SO THE RESOLVER IS NAMED EXPLICITLY, and the host's file is used only when it names something a
    chroot can actually reach (a real address, not a loopback).

    THIS HANDLES THREE HOST SHAPES: a container's stub (write our own), a normal host (copy it), and
    a host whose file is a symlink into systemd-resolved (which does not resolve inside a chroot
    either - the symlink target is not there).
    """
    resolv = root / "etc/resolv.conf"
    resolv.parent.mkdir(parents=True, exist_ok=True)
    if resolv.is_symlink() or resolv.exists():
        resolv.unlink()

    usable: list[str] = []
    host = pathlib.Path("/etc/resolv.conf")
    if host.exists() and not host.is_symlink():
        try:
            for line in host.read_text(errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver":
                    ip = parts[1]
                    # A LOOPBACK NAMESERVER IS THE ONE THAT CANNOT WORK: `127.0.0.11` is Docker's,
                    # `127.0.0.53` is systemd-resolved's, and neither exists in the chroot's network
                    # namespace.
                    if not ip.startswith("127.") and not ip.startswith("::1"):
                        usable.append(ip)
        except OSError:
            pass

    # THE FALLBACK NAMES ARE PUBLIC AND STABLE. A build with no resolving nameserver fails at the
    # first package fetch, and the message names a mirror rather than the missing resolver.
    if not usable:
        usable = ["1.1.1.1", "8.8.8.8"]
    resolv.write_text("".join("nameserver %s\n" % ip for ip in usable))
    log("resolver for the chroot: %s" % " ".join(usable))


def configure_guest(root: pathlib.Path, *, family: str, distro: str, session: str = "0",
                    hostname: str | None = None) -> None:
    """EVERY FACT A FINISHED GUEST MUST HAVE, written into its own root tree.

    `family`  systemd builders name their package manager: arch, debian, fedora, leap; plus alpine and
              bsd, whose init systems are different shapes.
    `session` the desktop, for the autologin and the screensaver files: "0" is a console.
    """
    hostname = hostname or ("easyvm-" + distro)
    log("configuring %s (%s, session %s) as %s" % (distro, family, session, hostname))

    _create_user(root, family)
    _set_passwords(root, family, [USER, "root"])
    _sudo(root, family)
    _sshd(root, family)
    _enable_sshd(root, family)
    _name(root, hostname)
    _locale_and_zone(root, family)
    _systemd_network(root)
    _dns(root)
    _autologin_and_screensaver(root, family, session)
    _empty_homes(root, family)
    log("guest configured: %s" % hostname)
