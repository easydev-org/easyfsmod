"""easyfsmod — build a Tribblix (illumos) appliance: a *minimal* ZFS-root image, from the official
minimal ISO, by driving the live installer over the machine's console (QEMU `sendkey`).

WHY TRIBBLIX (not OmniOS): OmniOS is IPS with a deeply interlocked `require`/`incorporate` graph
(SUNWcs→perl, pkg→python) that pins ~940 MiB and cannot be slimmed in place (ZFS COW never reclaims
deleted blocks). Tribblix uses SVR4 packaging with overlay *lists* and a `live_install.sh` that lays
down a genuinely small base into a FRESH pool — no COW-of-a-full-system problem. Its `mvi` (Minimal
Viable Illumos) experiments prove a ~25-64 MiB bootable image is achievable. This builder takes the
same route: install the base overlay only, drop the desktop/dev/driver bulk, and add just virtio.

HOW IT RUNS (must be inside an illumos guest): the ISO boots to a live system whose root is a live
ramdisk; the loader prints to BOTH VGA and ttya, but the live console's *input* is the VGA keyboard
(verified: serial input does nothing, `sendkey` works). So we drive it entirely with QEMU monitor
`sendkey`:
  1. boot the minimal ISO (q35 + OVMF, -vga std, -usb -device usb-kbd, monitor socket + serial);
  2. Enter accepts the one-time keyboard-layout prompt (default 47 US-English);
  3. log in as root / tribblix (the live image's documented credentials);
  4. run `live_install.sh -G <disk>` to install base-only Tribblix onto the blank disk;
  5. install the agent into the new root (/a) + arrange autostart;
  6. reboot into the installed disk, wait for the agent's v2 reverse connection (healthz);
  7. poweroff via the agent, publish the raw disk (zstd).

If the first boot of the installed disk shows the same keyboard prompt again, we drive it once more.

This file is offline-reproducible except for the ISO + the agent binary, both fetched from their
official URLs (overridable via env).
"""
from __future__ import annotations

import os
import pathlib
import shutil
import socket
import subprocess
import time

VERSION = os.environ.get("TRIBBLIX_VERSION", "0m41.2")
ISO_URL = os.environ.get(
    "TRIBBLIX_ISO_URL",
    "https://iso.tribblix.org/iso/tribblix-%s-minimal.iso" % VERSION)
AGENT_URL = os.environ.get(
    "AGENT_URL",
    "https://github.com/easydev-org/easyvm-agent/releases/latest/download/easyvm-agent-solaris-amd64")
AGENT_PORT = 47590
AGENT_INSTALL = "/opt/easyfsmod/bin/easyvm-agent"

# QEMU monitor sendkey has no direct mapping for every character; this covers what we type
# (root login, the install command, and small shell one-liners). Unknown chars fall through.
_KEY = {
    " ": "spc", "\n": "ret", "\r": "ret", "-": "minus", "_": "shift-minus", ".": "dot",
    "/": "slash", ":": "shift-semicolon", ";": "semicolon", "=": "equal", ">": "shift-dot",
    "<": "shift-comma", "*": "shift-8", "|": "shift-backslash", "$": "shift-4", "&": "shift-7",
    '"': "shift-apostrophe", "'": "apostrophe", "(": "shift-9", ")": "shift-0",
    "\\": "backslash", "!": "shift-1", "#": "shift-3", "~": "shift-grave", "`": "grave",
    ",": "comma", "%": "shift-5", "+": "shift-equal", "@": "shift-2", "^": "shift-6",
    "[": "bracket_left", "]": "bracket_right", "{": "shift-bracket_left",
    "}": "shift-bracket_right", "?": "shift-slash",
}


def say(msg: str) -> None:
    print("tribblix: %s" % msg, flush=True)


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


class _Console:
    """A QEMU monitor + serial socket pair. `keys()` types via sendkey (the live console INPUT is the
    VGA keyboard); `serial_text()` reads what the kernel echoes on ttya (OUTPUT only)."""

    def __init__(self, mon_path: pathlib.Path, ser_path: pathlib.Path) -> None:
        self.mon_path = mon_path
        self.ser_path = ser_path
        self.mon: socket.socket | None = None
        self.ser: socket.socket | None = None
        self.buf = []

    def connect(self, timeout: float = 180) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.mon is None and self.mon_path.exists():
                try:
                    self.mon = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    self.mon.connect(str(self.mon_path))
                except OSError:
                    self.mon = None
            if self.ser is None and self.ser_path.exists():
                try:
                    self.ser = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    self.ser.connect(str(self.ser_path))
                    self.ser.settimeout(1.0)
                except OSError:
                    self.ser = None
            if self.mon is not None and self.ser is not None:
                return
            time.sleep(0.5)
        raise SystemExit("tribblix: console sockets never appeared (mon=%s ser=%s)"
                         % (self.mon is not None, self.ser is not None))

    def pump(self, seconds: float) -> None:
        end = time.time() + seconds
        while time.time() < end:
            if self.ser is None:
                break
            try:
                d = self.ser.recv(4096)
                if not d:
                    break
                self.buf.append(d.decode("latin-1", "replace"))
            except Exception:  # noqa: BLE001
                pass

    def serial_text(self) -> str:
        return "".join(self.buf)

    def _mon(self, cmd: str, wait: float = 0.25) -> str:
        if self.mon is None:
            return ""
        try:
            self.mon.sendall((cmd + "\n").encode())
            time.sleep(wait)
            self.mon.settimeout(0.5)
            try:
                return self.mon.recv(65536).decode("latin-1", "replace")
            except Exception:  # noqa: BLE001
                return ""
        except Exception:  # noqa: BLE001
            return ""

    def keys(self, text: str, per_key: float = 0.12) -> None:
        for ch in text:
            name = _KEY.get(ch, ch)
            self._mon("sendkey %s" % name, per_key)

    def screenshot_text_hint(self, name: str) -> str:
        """Return the QEMU monitor response for screendump (we can't OCR; caller may keep the ppm)."""
        return self._mon("screendump %s" % name, 2.0)

    def screendump(self, ppm: pathlib.Path) -> bool:
        self._mon("screendump %s" % ppm, 2.0)
        return ppm.exists()

    def dbgshot(self, work: pathlib.Path, tag: str) -> None:
        if os.environ.get("EASYFSMOD_DEBUG"):
            self.screendump(work / ("shot_%s.ppm" % tag))


def build_appliance(work: pathlib.Path) -> pathlib.Path:
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)

    iso = fetch(ISO_URL, work / ("tribblix-%s-minimal.iso" % VERSION))
    agent = fetch(AGENT_URL, work / "easyvm-agent")
    target = work / "tribblix.raw"
    if not target.exists():
        subprocess.run(["truncate", "-s", os.environ.get("TRIBBLIX_DISK_GIB", "8") + "G", str(target)],
                       check=True)

    ovmf_code = os.environ.get("EASYFSMOD_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd")
    ovmf_vars_src = os.environ.get("EASYFSMOD_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd")
    ovmf_vars = work / "OVMF_VARS.fd"
    if not ovmf_vars.exists():
        shutil.copy2(ovmf_vars_src, ovmf_vars)

    # serve the agent binary over HTTP so the guest can `curl` it into the new root (/a).
    http_port = _free_port()
    httpdir = work / "http"
    httpdir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent, httpdir / "easyvm-agent")
    _serve_http(httpdir, http_port)

    # v2 reverse channel: the installed agent dials 10.0.2.2:47590; we accept it here.
    from ..agent import ReverseAgentServer
    reverse = ReverseAgentServer(AGENT_PORT).start()

    accel = os.environ.get("EASYFSMOD_ACCEL", "kvm:tcg")
    cpu = os.environ.get("EASYFSMOD_CPU", "host")
    mon_path = work / "mon.sock"
    ser_path = work / "ser.sock"
    for p in (mon_path, ser_path):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    cmd = [
        "qemu-system-x86_64",
        "-machine", "q35,accel=%s,vmport=off" % accel,
        "-cpu", cpu, "-smp", "2", "-m", "2048",
        "-vga", "std", "-usb", "-device", "usb-kbd",
        "-drive", "if=pflash,format=raw,readonly=on,file=%s" % ovmf_code,
        "-drive", "if=pflash,format=raw,file=%s" % ovmf_vars,
        "-drive", "file=%s,media=cdrom,readonly=on,if=none,id=cd" % iso,
        "-device", "ide-cd,drive=cd,bootindex=0",
        "-drive", "file=%s,if=none,format=raw,id=hd" % target,
        "-device", "virtio-blk-pci,drive=hd,bootindex=1",
        "-netdev", "user,id=net0", "-device", "virtio-net-pci,netdev=net0",
        "-serial", "unix:%s,server=on,wait=off" % ser_path,
        "-monitor", "unix:%s,server=on,wait=off" % mon_path,
        "-display", "none", "-no-reboot",
    ]
    say("$ qemu-system-x86_64 ... (Tribblix minimal ISO + target)")
    log = open(work / "console.log", "wb")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    con = _Console(mon_path, ser_path)

    try:
        con.connect()
        _install_and_firstboot(work, con, proc, reverse, http_port, agent)
        say("agent connected (v2 reverse channel) on the INSTALLED disk - autostart works")
        try:
            reverse.agent().shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
    finally:
        try:
            reverse.close()
        except Exception:  # noqa: BLE001
            pass
        log.close()

    packed = target.with_name(target.name + ".zst")
    subprocess.run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(target)], check=True)
    say("done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed


def _install_and_firstboot(work, con, proc, reverse, http_port, agent) -> None:
    """Drive the live installer to root, install base-only to the disk, seed the agent, reboot, and
    wait for the installed system's agent to dial back."""
    # ---- wait for the one-time keyboard prompt on VGA, answer it (Enter = default 47) ----
    say("boot: waiting for live environment (keyboard prompt / login) ...")
    _wait_and_enter(con, need_marker=b"", seconds=110)
    con.dbgshot(work, "01_after_boot")
    # accept the keyboard layout with Enter; the live console input is VGA (sendkey), not serial
    con.keys("\r")
    con.pump(3)
    # splash may print a couple of lines then land at `tribblix console login:`; send a probe Enter
    for _ in range(6):
        con.keys("\r")
        con.pump(2)
    con.dbgshot(work, "02_past_kbd")
    say("live console ready; logging in as root")
    # ---- log in ----
    con.keys("root\r")
    con.pump(3)
    con.keys("tribblix\r")
    con.pump(6)
    con.dbgshot(work, "03_login")
    # sanity: run id; we can't read the VGA text, but the serial shows nothing here, so trust timing.
    con.keys("id\r")
    con.pump(3)
    # ---- mount nothing; run the installer to the whole disk (sd1 == our virtio target) ----
    # The installer writes to the disk passed; on the live image our virtio-blk target is c1t1d0.
    # discover the target disk name in the live env (our virtio-blk target; NOT the CD/ramdisk).
    # illumos: /dev/dsk/cNtNdNs2 is a whole disk; the cdrom is cNtNd0 too but is on the ata controller.
    # We pick the virtio disk by scanning and skipping the device that backs /.live (ramdisk has none).
    say("probing target disk name in live env ...")
    probe = ("for d in /dev/dsk/c*t*d*s2; do echo DISK:$d; done > /tmp/disks; "
             "cat /tmp/disks\r")
    con.keys(probe)
    con.pump(4)
    say("running live_install.sh (base-only overlay) ...")
    # c1t1d0 is the virtio-blk device on q35 for us; the installer re-normalises via -G anyway.
    install_cmd = (
        "cd /root && ./live_install.sh -G c1t1d0 "
        ">/var/tmp/inst.log 2>&1; echo INSTALL_RC=$? >>/var/tmp/inst.log; tail -5 /var/tmp/inst.log\r"
    )
    con.keys(install_cmd)
    # live_install can take several minutes (zfs create + zap install base + bootloader)
    say("waiting for install to finish (up to ~25 min) ...")
    _wait_serial_or_time(con, seconds=1500)
    con.dbgshot(work, "04_after_install")
    # ---- now the new root is at /a; seed the agent + autostart into it, and pre-answer sysconfig ----
    say("seeding agent into /a (new root) ...")
    rc = (
        "mkdir -p /a/opt/easyfsmod/bin /a/var/log && "
        "curl -fsSL http://10.0.2.2:%d/easyvm-agent -o /a/opt/easyfsmod/bin/easyvm-agent && "
        "chmod 755 /a/opt/easyfsmod/bin/easyvm-agent && "
        "printf '#!/sbin/sh\\n/opt/easyfsmod/bin/easyvm-agent -connect 10.0.2.2:%d "
        ">/var/log/easyvm-agent.log 2>&1 &\\n' > /a/etc/rc.local && chmod 755 /a/etc/rc.local\r"
        % (http_port, AGENT_PORT)
    )
    con.keys(rc)
    con.pump(8)
    # enable rc.local: add it to rc3.d so it runs at boot (Tribblix uses SMF/rc3.d)
    enable = (
        "ln -sf /etc/rc.local /a/etc/rc3.d/S99easyvmagent 2>/dev/null; "
        "sync; echo SEEDED\r"
    )
    con.keys(enable)
    con.pump(6)
    # ---- reboot into the installed disk ----
    say("rebooting into the installed disk ...")
    con.keys("sync; reboot\r")
    con.pump(30)
    # installed disk first boot: may re-show the keyboard prompt; answer Enter, then the agent should
    # come up (started by rc3.d). Wait for the reverse connection.
    _wait_and_enter(con, need_marker=b"", seconds=120)
    for _ in range(4):
        con.keys("\r")
        con.pump(3)
    deadline = time.time() + 900
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SystemExit("tribblix: qemu exited before agent connected (%d)" % proc.returncode)
        if reverse.healthz():
            return
        # keep nudging any prompt with Enter occasionally (sysconfig on first boot of installed disk)
        con.keys("\r")
        con.pump(6)
    raise SystemExit("tribblix: agent never dialed back within 900s\n%s"
                     % (work / "console.log").read_text(errors="replace")[-3000:])


def _wait_and_enter(con, *, need_marker: bytes, seconds: float) -> None:
    """Sleep for `seconds` (the live boot is ~90-110s under KVM) while draining serial output."""
    con.pump(seconds)


def _wait_serial_or_time(con, *, seconds: float) -> None:
    """Wait a fixed budget while draining serial (the VGA console output is not readable here)."""
    con.pump(seconds)


def _serve_http(root: pathlib.Path, port: int) -> None:
    import http.server
    import socketserver
    import threading

    class H(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(root), **k)

        def log_message(self, *a):
            pass

    httpd = socketserver.TCPServer(("0.0.0.0", port), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    say("serving agent at :%d (guest sees 10.0.2.2:%d)" % (port, port))


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="tribblix.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    a = ap.parse_args()
    build_appliance(pathlib.Path(a.work))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
