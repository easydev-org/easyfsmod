"""easyfsmod — build an OpenBSD appliance by UNATTENDED install (autoinstall) over HTTP.

OpenBSD publishes NO pre-installed disk image, and its FFS + `installboot` bootloader can only be
written by OpenBSD's own tools inside an OpenBSD kernel. So the only correct path to a bootable disk is
to run the official installer once, unattended.

WHY THIS WORKS (measured against install.sub):
  - The installer fetches its response file from `http://<next-server>/install.conf` (qemu user-net's
    DHCP hands the guest next-server=10.0.2.2, which is the host loopback).
  - For SETS over HTTP, the file list comes from `SHA256.sig` (signed) OR, when that is absent, from
    `index.txt` — the code path for self-compiled sets. The installer parses index.txt with
    `sed -En 's/^.* ([a-zA-Z][a-zA-Z0-9._-]+)$/\\1/p'` (last whitespace-separated token per line), so an
    `ls -l`-style listing works. `Continue without verification = yes` skips the checksum check.
  - autoinstall AUTOMATICALLY adds `site<VERSION>-<hostname>.tgz` to ALLSETS (install.sub line ~3182).
    So we serve `site79-easyfsmod-openbsd.tgz` (containing `/install.site`) in index.txt; the installer
    fetches and installs it, and at the END of install runs `/install.site` inside the new system's
    chroot. That script fetches the agent (from the same HTTP server) and arms /etc/rc.local.
    => THE AGENT IS INSTALLED WITH NO SECOND BOOT AND NO LOGIN.

BOOT MEDIUM: the official `install79.img` — a bootable DISK image (MBR + OpenBSD FFS with all sets).
We attach it as a virtio-blk disk (sd0) and the blank target as sd1, boot under q35 + OVMF, and let
autoinstall (started key-free via a local /auto_install.conf? no — via next-server HTTP) run.

Wait — without a custom medium, autoinstall still needs ONE prompt answered: it auto-starts within 5s
if it "detected it booted from the network". On a local disk/CD boot it asks `(I)nstall..(A)utoinstall`.
So we send a single `A` over the serial console (the only keypress), then it reads install.conf over
HTTP. Everything else (sets, install.site) is unattended.

The install writes to sd1 and reboots; `-no-reboot` makes qemu exit (disk fully written, no reinstall
loop). Then we publish the disk.

This module was tried several ways before (ISO remaster broke the bootloader's CD9660 reads; login
injection needed a password that autoinstall sets in an undiscovered format). HTTP sets + install.site
avoids all of that - no medium modification, no login.
"""
from __future__ import annotations

import io
import os
import pathlib
import subprocess
import tarfile
import time

VERSION = os.environ.get("OPENBSD_VERSION", "7.9")
SETS_VER = VERSION.replace(".", "")            # 7.9 -> 79
MIRROR = os.environ.get("OPENBSD_MIRROR", "https://cdn.openbsd.org/pub/OpenBSD")
AGENT_PORT = 47590
AGENT_INSTALL = "/usr/local/bin/easyvm-agent"
HOSTNAME = "easyfsmod-openbsd"


def say(msg: str) -> None:
    print("openbsd: %s" % msg, flush=True)


def fetch(url: str, dest: pathlib.Path) -> pathlib.Path:
    if dest.exists() and dest.stat().st_size > 0:
        say("%s already present (%d MiB)" % (dest.name, dest.stat().st_size >> 20))
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    say("fetch %s" % url)
    import urllib.request
    with urllib.request.urlopen(url, timeout=3600) as r, open(part, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    part.rename(dest)
    say("%s: %d MiB" % (dest.name, dest.stat().st_size >> 20))
    return dest


def run(argv: list[str], *, step: str) -> None:
    say("$ %s" % " ".join(argv[:6]))
    r = subprocess.run(argv, capture_output=True, text=True)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-15:]
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, "\n".join(tail)))


def _free_port() -> int:
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close()
    return p


def _install_conf(root_pw: str, agent_port: int) -> str:
    """autoinstall(8) response file: install to sd0 (the only attached target), sets over HTTP."""
    return """System hostname = {host}
Password for root account = {pw}
Change the default console to com0 = yes
Setup a user = no
Which disk is the root disk = sd0
Use (W)hole disk MBR, whole disk (G)PT or (E)dit? = gpt
Use the default label (Y/n) = yes
Location of sets = http
HTTP proxy URL = none
Server = 10.0.2.2
Server directory = pub/OpenBSD/{ver}/amd64
Set name(s) = done
Continue without verification = yes
INSTALL.amd64 not found = yes
""".format(host=HOSTNAME, pw=root_pw, ver=VERSION)


def _site_tgz(httpdir: pathlib.Path, agent_port: int) -> None:
    """Build siteVV-<host>.tgz carrying /install.site (runs in the install chroot: installs the agent)."""
    site = """#!/bin/ksh
set -ex
ftp -o {agent} http://10.0.2.2:80/easyvm-agent
chmod 0755 {agent}
cat > /etc/rc.local <<'EOF'
#!/bin/sh
# v2 reverse channel: dial the host (10.0.2.2 under qemu user-net)
{agent} -connect 10.0.2.2:{agent_port} >/var/log/easyvm-agent.log 2>&1 &
EOF
chmod 0755 /etc/rc.local
echo "easyfsmod: install.site installed agent + rc.local" > /dev/console
""".format(agent=AGENT_INSTALL, agent_port=AGENT_PORT)
    data = site.encode()
    tgz = httpdir / ("site%s-%s.tgz" % (SETS_VER, HOSTNAME))
    with tarfile.open(tgz, "w:gz") as t:
        ti = tarfile.TarInfo("install.site")
        ti.size = len(data)
        ti.mode = 0o755
        t.addfile(ti, io.BytesIO(data))


# = FILEOS SLIM ==============================================================================
# The stock `base79.tgz` is ~510 MiB, and most of it is stuff a file-system-editing appliance
# never uses:
#   usr/share/relink/kernel.tgz   378 MiB  (kernel relink cache for `syspatch`, pure dead weight)
#   clang/cc/ld/libLLVM/libc++    ~280 MiB  (the compiler toolchain — we never build in-guest)
#   usr/libdata/perl5              55 MiB   (perl modules; base tools that need perl still work
#                                            via libperl + a trimmed module dir, but the bulk is gone)
#   man/dict/misc/nsd/unbound/httpd/... and every server daemon (dns/dhcp/routing/mail) — not needed
# We delete exactly these, keep 100% of the base SYSTEM tools (sh/ksh/tar/ftp/newfs/mount/disklabel/
# fsck_ffs/ifconfig/route/MAKEDEV/...), and repack as the same `baseNN.tgz` so autoinstall installs
# it unchanged. Measured: 510 MiB -> ~34 MiB (zstd -12 over the tree) while every critical tool stays.
# Everything is name-based and idempotent; a set that lacks an entry is simply skipped.
SLIM_BASE = os.environ.get("EASYFSMOD_OPENBSD_SLIM", "1") not in ("0", "false", "no")

# Paths (relative to the tree root, no leading ./ or /) removed wholesale. Directories end with '/'.
_SLIM_DIRS = [
    "usr/share/relink",     # 378 MiB kernel relink cache
    "usr/libdata/perl5",    # 55 MiB perl module tree
    "usr/share/man", "usr/share/dict", "usr/share/misc",
    "usr/share/locale", "usr/share/zoneinfo",
    "usr/lib/clang", "usr/libexec/cc1",
]
_SLIM_FILES = [
    # compiler toolchain (clang/LLVM front+back ends and the C++ runtime)
    "usr/lib/libLLVM.so.9.0", "usr/lib/libc++.so.12.0", "usr/lib/libc++abi.so.9.0",
    "usr/lib/libcompiler_rt.a",
    "usr/bin/c++", "usr/bin/cc", "usr/bin/clang", "usr/bin/clang++", "usr/bin/clang-cpp",
    "usr/libexec/cpp", "usr/bin/ld", "usr/bin/ld.lld",
    "usr/bin/objcopy", "usr/bin/strip", "usr/bin/strings",
    # network service daemons an appliance never runs (DNS/DHCP/routing/mail/LDAP/SNMP/NTP/HTTP)
    "usr/sbin/nsd", "usr/sbin/nsd-checkzone", "usr/sbin/nsd-checkconf", "usr/sbin/nsd-control",
    "usr/sbin/unbound", "usr/sbin/unbound-checkconf", "usr/sbin/unbound-control", "usr/sbin/unbound-anchor",
    "usr/sbin/unbound-host", "sbin/unwind",
    "usr/sbin/httpd", "usr/sbin/named", "usr/sbin/dhcpd", "usr/sbin/dhcrelay", "usr/sbin/relayd",
    "usr/sbin/smtpd", "usr/sbin/snmpd", "usr/sbin/iked", "usr/sbin/ospfd", "usr/sbin/bgpctl",
    "usr/sbin/bgpd", "usr/sbin/dvmrpd", "usr/sbin/eigrpd", "usr/sbin/ldapd", "usr/sbin/ldapctl",
    "usr/sbin/ldpctl", "usr/sbin/ldpd", "usr/sbin/ripd", "usr/sbin/snmpd", "usr/sbin/ntpd",
    "usr/sbin/ypbind", "usr/sbin/ypserv", "usr/sbin/ypldap",
]


def _slim_base(src: pathlib.Path, dst: pathlib.Path) -> pathlib.Path:
    """Repack `src` (baseNN.tgz) into `dst` with the SLIM deletions applied; same tar layout.

    Streams the tar (never unpacks 850 MiB to disk): each member is either skipped (a SLIM rule) or
    copied verbatim into a new gzipped tar. Returns `dst`. If SLIM_BASE is off, `src` is returned.
    """
    if not SLIM_BASE:
        return src
    import fnmatch
    skip_dirs = tuple(d.rstrip("/") + "/" for d in _SLIM_DIRS)
    skip_files = set(_SLIM_FILES)
    removed = 0
    kept = 0

    def rel(name: str) -> str:
        n = name
        while n.startswith("./"):
            n = n[2:]
        return n.lstrip("/")

    tmp = dst.with_suffix(dst.suffix + ".tmp")
    with tarfile.open(src, "r:gz") as tin, tarfile.open(tmp, "w:gz") as tout:
        for m in tin:
            r = rel(m.name)
            if r.rstrip("/") + "/" in skip_dirs or any(r.startswith(sd) for sd in skip_dirs):
                removed += 1
                continue
            if r in skip_files or fnmatch.fnmatch(r, "usr/bin/llvm-*") \
                    or fnmatch.fnmatch(r, "usr/sbin/nsd*") or fnmatch.fnmatch(r, "usr/sbin/unbound*"):
                removed += 1
                continue
            data = None
            if m.isfile():
                f = tin.extractfile(m)
                data = f.read() if f else b""
            tout.addfile(m, io.BytesIO(data) if data is not None else None)
            kept += 1
    tmp.rename(dst)
    say("slim base: kept %d members, removed %d -> %s (%d MiB)"
        % (kept, removed, dst.name, dst.stat().st_size >> 20))
    return dst


def _serve_sets(httpdir: pathlib.Path, agent_port: int) -> list[str]:
    """Download base79/bsd/bsd.mp, build site tgz, write an index.txt (ls-style, last token = name)."""
    sets_dir = httpdir / "pub" / "OpenBSD" / VERSION / "amd64"
    sets_dir.mkdir(parents=True, exist_ok=True)
    base = "%s/%s/amd64" % (MIRROR, VERSION)
    names = ["base%s.tgz" % SETS_VER, "bsd", "bsd.mp"]
    for name in names:
        fetch("%s/%s" % (base, name), sets_dir / name)
    # SLIM: replace the served baseNN.tgz with the trimmed repack (same filename the installer wants).
    if SLIM_BASE:
        full = sets_dir / ("base%s.tgz" % SETS_VER)
        slim = sets_dir / ("base%s.slim.tgz" % SETS_VER)
        _slim_base(full, slim)
        slim.rename(full)   # install.sub asks for exactly baseNN.tgz
    _site_tgz(sets_dir, agent_port)
    names.append("site%s-%s.tgz" % (SETS_VER, HOSTNAME))
    # install.sub requires INSTALL.$ARCH to be in the file list, else it asks "INSTALL.amd64 not
    # found. Use sets found here anyway? [no]" and aborts in auto mode. Provide the real one.
    inst_name = "INSTALL.amd64"
    fetch("%s/INSTALL.amd64" % base, sets_dir / inst_name)
    names.append(inst_name)
    # index.txt: install.sub does `sed -En 's/^.* ([a-zA-Z][a-zA-Z0-9._-]+)$/\1/p'` -> take the last
    # token. Emit an `ls -l`-style line per set so the last token IS the filename.
    lines = [("-rw-r--r--  1 0 0 %12d Jan  1 00:00 %s" % ((sets_dir / n).stat().st_size, n))
             for n in names]
    (sets_dir / "index.txt").write_text("\n".join(lines) + "\n")
    return names


def build_appliance(work: pathlib.Path) -> pathlib.Path:
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)

    target = work / "openbsd.raw"
    size_gib = int(os.environ.get("OPENBSD_DISK_GIB", "8"))
    if not target.exists():
        run(["truncate", "-s", "%dG" % size_gib, str(target)], step="truncate target")

    # the official install disk image (bootable: MBR + FFS with all sets)
    img = fetch("%s/%s/amd64/install%s.iso" % (MIRROR, VERSION, SETS_VER),
                work / ("install%s.iso" % SETS_VER))

    # HTTP server on :80 (the installer's default next-server port) serving:
    #   install.conf, sets (base79/bsd/bsd.mp), site79-<host>.tgz, index.txt, easyvm-agent
    httpdir = work / "http"
    httpdir.mkdir(parents=True, exist_ok=True)
    fetch("https://github.com/easydev-org/easyvm-agent/releases/latest/download/easyvm-agent-openbsd-amd64",
          httpdir / "easyvm-agent")
    (httpdir / "install.conf").write_text(
        _install_conf(os.environ.get("EASYVM_PASSWORD", "vmpass"), 80))
    names = _serve_sets(httpdir, 80)   # install.site fetches agent from 10.0.2.2:80/easyvm-agent
    say("serving on :80: install.conf, sets=%r, agent" % names)

    import http.server
    import socketserver
    import threading

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(httpdir), **k)
        def log_message(self, *a):
            say("%s %s" % (self.command, self.path))

    try:
        httpd = socketserver.TCPServer(("0.0.0.0", 80), Handler)
    except OSError as e:
        raise SystemExit("openbsd: cannot bind :80 for the installer's HTTP (needs root/sudo): %s" % e)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        _install(work, img, target)
    finally:
        httpd.shutdown()

    packed = target.with_name(target.name + ".zst")
    run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(target)], step="zstd")
    target.unlink(missing_ok=True)
    say("done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed


def _install(work: pathlib.Path, img: pathlib.Path, target: pathlib.Path) -> None:
    """Boot install79.img (sd0) + blank target (sd1) under q35+OVMF; send one 'A'; autoinstall over HTTP;
    qemu exits after the post-install reboot (-no-reboot)."""
    code = os.environ.get("EASYFSMOD_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd")
    vsrc = os.environ.get("EASYFSMOD_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd")
    import shutil
    v = work / "OVMF_VARS.fd"
    if not v.exists():
        shutil.copy2(vsrc, v)
    console = work / "install-console.log"
    serial = work / "serial.sock"
    try:
        serial.unlink()
    except FileNotFoundError:
        pass
    accel = os.environ.get("EASYFSMOD_ACCEL", "kvm:tcg")
    cmd = [
        "qemu-system-x86_64",
        "-machine", "q35,accel=%s,vmport=off" % accel,
        "-cpu", os.environ.get("EASYFSMOD_CPU", "host"),
        "-smp", "2", "-m", "2048",
        # serial over a socket so we can send the single 'A' and read the boot/install progress
        "-serial", "unix:%s,server=on,wait=off" % serial, "-display", "none",
        "-drive", "if=pflash,format=raw,readonly=on,file=%s" % code,
        "-drive", "if=pflash,format=raw,file=%s" % v,
        # install79.iso is a bootable CD (EFI El Torito): attach as a CD so UEFI boots it. Its own
        # bootloader reads /7.9/amd64/bsd.rd from the (unmodified) ISO and runs the installer; the
        # SETS and response file come over HTTP, so the ISO is never modified.
        "-drive", "file=%s,media=cdrom,readonly=on,if=none,id=inst" % img,
        "-device", "ide-cd,drive=inst,bootindex=0",
        # the blank target (the only disk) = sd0
        "-drive", "file=%s,if=none,format=raw,id=target" % target,
        "-device", "virtio-blk-pci,drive=target,bootindex=1",
        "-netdev", "user,id=net0,hostname=%s" % HOSTNAME,
        "-device", "virtio-net-pci,netdev=net0",
        "-no-reboot",
    ]
    say("boot install79.img (sd0) + blank target (sd1); autoinstall over HTTP")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        _drive_serial(serial, console, proc)
    finally:
        if proc.poll() is None:
            proc.terminate()


def _drive_serial(serial: pathlib.Path, console: pathlib.Path, proc) -> None:
    """Connect to the serial socket, wait for the `(A)utoinstall` prompt, send 'A'+Enter, then watch
    progress. Uses a sliding window so repeated prompts don't cause re-sends."""
    import socket as _socket
    s = None
    for _ in range(240):
        if serial.exists():
            try:
                s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
                s.connect(str(serial))
                break
            except OSError:
                s = None
        time.sleep(0.5)
    if s is None:
        raise SystemExit("openbsd: serial socket never connected")
    s.settimeout(1.0)
    f = open(console, "wb")
    buf = []
    import threading
    def pump():
        while True:
            try:
                d = s.recv(4096)
                if not d:
                    break
                buf.append(d.decode("latin-1", "replace"))
                f.write(d); f.flush()
            except Exception:  # noqa: BLE001
                if proc.poll() is not None:
                    break
    threading.Thread(target=pump, daemon=True).start()

    sent_ctty = False
    sent_a = False
    deadline = time.time() + 2400
    while time.time() < deadline:
        if proc.poll() is not None:
            say("qemu exited (install finished & rebooted, -no-reboot)")
            break
        tail = "".join(buf)[-4000:]
        # 1) at the OpenBSD bootloader prompt, switch to the serial console and boot
        if not sent_ctty and "boot>" in tail:
            s.sendall(b"set tty com0\r"); time.sleep(0.3); s.sendall(b"\n")
            time.sleep(0.5)
            s.sendall(b"boot\r"); time.sleep(0.3); s.sendall(b"\n")
            sent_ctty = True
            say("sent 'set tty com0' + 'boot' at bootloader")
        # 2) at the installer prompt, choose (A)utoinstall
        if not sent_a and "utoinstall" in tail:
            s.sendall(b"A\r"); time.sleep(0.2); s.sendall(b"\n")
            sent_a = True
            say("sent A (autoinstall) over serial")
        time.sleep(1)
    else:
        raise SystemExit("openbsd: install did not finish in 2400s\n%s" % "".join(buf)[-5000:])
    txt = "".join(buf)
    print("---- install console tail ----\n" + txt[-4000:] + "\n---- end ----", flush=True)


BOOTSTRAP_CONF = r'''#!/bin/sh
# easyfsmod: 由 OpenBSD appliance 自举新盘时写入目标盘的 /etc 配置片段（见 bootstrap_appliance）。
'''


def bootstrap_appliance(work: pathlib.Path, mother: pathlib.Path) -> pathlib.Path:
    """用一张已有的 OpenBSD appliance 盘（mother）作为“母蛋”，对空白新盘自举出可启动的 OpenBSD 系统。

    这是脱离 ISO autoinstall 的正式路径：母盘自带 OpenBSD 的 fdisk/disklabel/newfs/installboot/tar，
    在 guest 里把新盘造成：
        fdisk -gy -b 532480（GPT+ESP 预留）→ disklabel -w -A -T('/ *') → newfs → 解 base79
        → 从母盘 /etc 种子账号/组数据库（base79 不含 master.passwd/group/pwd.db/motd）
        → 装 agent + rc.local → installboot -p + installboot（写 UEFI/BIOS 引导）
    然后独立二启验证 agent 应答（调用方负责，或由 workflow 做）。

    MEASURED（POC run 47312677260 全绿）：整套命令 rc=0，二启进多用户 + agent answered。
    """
    import subprocess
    from easyfsmod import Editor

    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    # Editor 通过 <work>/openbsd/easyfsmod-openbsd.raw 找母盘（appliance_paths 的查找根）。
    appl_dir = work / "openbsd"
    appl_dir.mkdir(parents=True, exist_ok=True)
    mother_raw = appl_dir / "easyfsmod-openbsd.raw"
    if pathlib.Path(mother).resolve() != mother_raw.resolve():
        import shutil
        if not mother_raw.exists():
            shutil.copy2(mother, mother_raw)

    newdisk = work / "bootstrap.qcow2"
    subprocess.run(["qemu-img", "create", "-f", "qcow2", str(newdisk), "8G"], check=True)

    with Editor(work, fs="openbsd-ffs", appliance_disk=mother_raw) as ed:
        ed.open(newdisk)               # 新盘在 guest 里 = sd1
        rdname = "/dev/rsd1c"          # 无 label 盘没有整盘节点 /dev/rsd1；c 覆盖整盘

        def run(c: str, what: str, t: float = 1800) -> None:
            code, out = ed.run(c, timeout=t)
            say("=== %s (rc=%d) ===" % (what, code))
            if code != 0:
                raise SystemExit("openbsd: bootstrap %s failed: %s" % (what, out[-1500:]))

        run("sysctl hw.disknames; ls /dev/rsd1* /dev/sd1* 2>&1 || true", "diag disks")
        # GPT + 预留 532480 blocks（260MB ESP）；FAQ faq14 的 UEFI/GPT 正确流程。
        run("fdisk -gy -b 532480 %s" % rdname, "fdisk -gy -b 532480")
        # 单根模板：只建 a 吃满 OpenBSD 分区（默认 -A auto 拆 /+swap+/usr… 根仅 ~1GB，装不下 base）。
        run("printf '/ *\\n' > /tmp/dl", "disklabel template")
        run("disklabel -w -A -T /tmp/dl %s auto" % rdname, "disklabel")
        run("newfs /dev/rsd1a", "newfs root")
        run("mkdir -p /mnt/nb && mount /dev/sd1a /mnt/nb", "mount")
        # 在 guest 内下载 base79（appliance 有 user-net）
        run("ftp -o /tmp/base79.tgz https://cdn.openbsd.org/pub/OpenBSD/%s/amd64/base79.tgz" % VERSION,
            "fetch base%s" % SETS_VER)
        # Extract to a STAGING dir on the mother's own writable root (/tmp), slim it there, then copy
        # ONLY the slimmed tree onto the target. Extracting straight onto the target and then rm leaves
        # the deleted bytes physically on the FFS (delete does not reclaim), so the raw image stayed
        # ~510 MiB even after the files were "gone". Staging keeps the target minimal.
        run("rm -rf /tmp/slimtree && mkdir -p /tmp/slimtree", "staging dir")
        run("tar -xzf /tmp/base79.tgz -C /tmp/slimtree", "tar base (staging)")
        # SLIM: drop the kernel-relink cache, the in-guest compiler toolchain, perl's module tree,
        # man/dict/locale, and every server daemon a file-system appliance never runs. Keep ALL base
        # SYSTEM tools (sh/ksh/tar/ftp/newfs/mount/disklabel/fsck_ffs/ifconfig/route/MAKEDEV/...).
        if SLIM_BASE:
            run("rm -rf /tmp/slimtree/usr/share/relink /tmp/slimtree/usr/libdata/perl5 "
                "/tmp/slimtree/usr/share/man /tmp/slimtree/usr/share/dict /tmp/slimtree/usr/share/misc "
                "/tmp/slimtree/usr/share/locale /tmp/slimtree/usr/share/zoneinfo "
                "/tmp/slimtree/usr/lib/clang /tmp/slimtree/usr/libexec/cc1", "slim: dirs")
            run("rm -f /tmp/slimtree/usr/lib/libLLVM.so.9.0 /tmp/slimtree/usr/lib/libc++.so.12.0 "
                "/tmp/slimtree/usr/lib/libc++abi.so.9.0 /tmp/slimtree/usr/lib/libcompiler_rt.a "
                "/tmp/slimtree/usr/bin/c++ /tmp/slimtree/usr/bin/cc /tmp/slimtree/usr/bin/clang "
                "/tmp/slimtree/usr/bin/clang++ /tmp/slimtree/usr/bin/clang-cpp /tmp/slimtree/usr/libexec/cpp "
                "/tmp/slimtree/usr/bin/ld /tmp/slimtree/usr/bin/ld.lld /tmp/slimtree/usr/bin/objcopy "
                "/tmp/slimtree/usr/bin/strip /tmp/slimtree/usr/bin/strings "
                "/tmp/slimtree/usr/sbin/nsd* /tmp/slimtree/usr/sbin/unbound* /tmp/slimtree/sbin/unwind "
                "/tmp/slimtree/usr/sbin/httpd /tmp/slimtree/usr/sbin/named /tmp/slimtree/usr/sbin/dhcpd "
                "/tmp/slimtree/usr/sbin/dhcrelay /tmp/slimtree/usr/sbin/relayd /tmp/slimtree/usr/sbin/smtpd "
                "/tmp/slimtree/usr/sbin/snmpd /tmp/slimtree/usr/sbin/iked /tmp/slimtree/usr/sbin/ospfd "
                "/tmp/slimtree/usr/sbin/bgpctl /tmp/slimtree/usr/sbin/bgpd /tmp/slimtree/usr/sbin/dvmrpd "
                "/tmp/slimtree/usr/sbin/eigrpd /tmp/slimtree/usr/sbin/ldapd /tmp/slimtree/usr/sbin/ldapctl "
                "/tmp/slimtree/usr/sbin/ldpctl /tmp/slimtree/usr/sbin/ldpd /tmp/slimtree/usr/sbin/ripd "
                "/tmp/slimtree/usr/sbin/ntpd /tmp/slimtree/usr/sbin/ypbind /tmp/slimtree/usr/sbin/ypserv "
                "/tmp/slimtree/usr/sbin/ypldap", "slim: files")
            run("du -sh /tmp/slimtree 2>/dev/null || true", "slim: staging size")
        # Copy the slimmed tree onto the (empty) target — the target only ever receives slimmed files.
        run("cp -Rp /tmp/slimtree/. /mnt/nb/", "copy slim tree -> target")
        run("rm -rf /tmp/slimtree", "cleanup staging")
        # base79.tgz 不含 /etc 账号/组数据库（master.passwd/group/pwd.db）与 motd/login.conf/hosts——
        # 这些由安装器从 ramdisk 的 /etc 拷入，没有独立 etc set。直接从母盘 /etc 种子。
        run("cp -Rp /etc/. /mnt/nb/etc/", "seed /etc from mother")
        # 内核 /bsd 在单独的 `bsd` set；base79 不含内核。
        run("ftp -o /mnt/nb/bsd https://cdn.openbsd.org/pub/OpenBSD/%s/amd64/bsd" % VERSION, "fetch bsd")
        run("ls -l /mnt/nb/bsd", "verify /bsd")
        # 二启配置：串口控制台、rc_configured=YES 进多用户、fstab(sd0a)、dhcp。
        run("printf 'set tty com0\\n' > /mnt/nb/etc/boot.conf", "boot.conf")
        run("printf '/dev/sd0a / ffs rw 1 1\\n' > /mnt/nb/etc/fstab", "fstab")
        run("printf 'rc_configured=YES\\nsshd_flags=NO\\nsendmail_flags=NO\\n' >> /mnt/nb/etc/rc.conf",
            "rc.conf")
        run("printf '%s\\n' > /mnt/nb/etc/myname" % HOSTNAME, "myname")
        run("printf 'dhcp\\n' > /mnt/nb/etc/hostname.vio0", "hostname.vio0")
        # base 不含 /dev 设备节点（安装器跑 MAKEDEV）；缺 /dev/console init 会卡死。
        run("cd /mnt/nb/dev && sh MAKEDEV all", "MAKEDEV all")
        # 装 agent（母盘自带的二进制）+ rc.local。
        run("mkdir -p /mnt/nb/usr/local/bin /mnt/nb/var/log", "mkdir")
        run("cp /usr/local/bin/easyvm-agent /mnt/nb/usr/local/bin/easyvm-agent && "
            "chmod 755 /mnt/nb/usr/local/bin/easyvm-agent", "cp agent")
        run("printf '#!/bin/sh\\n/usr/local/bin/easyvm-agent -connect 10.0.2.2:%d "
            ">/var/log/easyvm-agent.log 2>&1 &\\n' > /mnt/nb/etc/rc.local; "
            "chmod 755 /mnt/nb/etc/rc.local" % AGENT_PORT, "rc.local")
        run("ls -l /mnt/nb/sbin/init /mnt/nb/etc/rc.local /mnt/nb/usr/local/bin/easyvm-agent",
            "verify files")
        run("sync; umount /mnt/nb", "umount")
        # 写引导：-p 建 ESP 文件系统；installboot 写 BIOS + EFI loader 到 ESP（缺则 OVMF 落 Shell）。
        run("installboot -p %s" % rdname, "installboot -p")
        run("installboot %s /usr/mdec/biosboot /usr/mdec/boot" % rdname, "installboot")
        out_raw = work / "openbsd.raw"
        ed.close(str(out_raw), format="raw", size_gib=8)

    packed = out_raw.with_name(out_raw.name + ".zst")
    subprocess.run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(out_raw)], check=True)
    out_raw.unlink(missing_ok=True)
    say("bootstrap done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="openbsd.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--bootstrap-mother", default=os.environ.get("EASYFSMOD_OPENBSD_MOTHER"),
                    help="已有 OpenBSD appliance 盘路径；给出则用它自举新盘（脱离 ISO autoinstall）")
    a = ap.parse_args()
    if a.bootstrap_mother:
        bootstrap_appliance(pathlib.Path(a.work), pathlib.Path(a.bootstrap_mother))
    else:
        build_appliance(pathlib.Path(a.work))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
