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
Use (W)hole disk MBR, whole disk (G)PT or (E)dit? = whole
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
AGENT_PORT={agent_port} {agent} -port {agent_port} >/var/log/easyvm-agent.log 2>&1 &
EOF
chmod 0755 /etc/rc.local
echo "easyfsmod: install.site installed agent + rc.local" > /dev/console
""".format(agent=AGENT_INSTALL, port=agent_port, agent_port=AGENT_PORT)
    data = site.encode()
    tgz = httpdir / ("site%s-%s.tgz" % (SETS_VER, HOSTNAME))
    with tarfile.open(tgz, "w:gz") as t:
        ti = tarfile.TarInfo("install.site")
        ti.size = len(data)
        ti.mode = 0o755
        t.addfile(ti, io.BytesIO(data))


def _serve_sets(httpdir: pathlib.Path, agent_port: int) -> list[str]:
    """Download base79/bsd/bsd.mp, build site tgz, write an index.txt (ls-style, last token = name)."""
    sets_dir = httpdir / "pub" / "OpenBSD" / VERSION / "amd64"
    sets_dir.mkdir(parents=True, exist_ok=True)
    base = "%s/%s/amd64" % (MIRROR, VERSION)
    names = ["base%s.tgz" % SETS_VER, "bsd", "bsd.mp"]
    for name in names:
        fetch("%s/%s" % (base, name), sets_dir / name)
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


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="openbsd.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    a = ap.parse_args()
    build_appliance(pathlib.Path(a.work))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
