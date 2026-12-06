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


def fetch(url: str, dest: pathlib.Path, *, expect_size: int | None = None,
          expect_sha1: str | None = None) -> pathlib.Path:
    """Download with integrity: if `expect_size`/`expect_sha1` given, verify and RETRY/resume until it
    matches. A truncated download (seen in CI) otherwise yields a CORRUPT ISO that drops the boot to
    the loader prompt instead of the live system."""
    import hashlib
    import urllib.request

    def _ok(p: pathlib.Path) -> bool:
        if not p.exists() or p.stat().st_size == 0:
            return False
        if expect_size is not None and p.stat().st_size != expect_size:
            return False
        if expect_sha1 is not None:
            h = hashlib.sha1()
            with open(p, "rb") as f:
                for blk in iter(lambda: f.read(1 << 20), b""):
                    h.update(blk)
            if h.hexdigest() != expect_sha1:
                return False
        return True

    if _ok(dest):
        say("%s already present & verified (%d MiB)" % (dest.name, dest.stat().st_size >> 20))
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(1, 9):
        have = part.stat().st_size if part.exists() else 0
        if expect_size is not None and have > expect_size:
            part.unlink(); have = 0
        say("fetch %s (attempt %d, have %d MiB)" % (url, attempt, have >> 20))
        req = urllib.request.Request(url)
        if have:
            req.add_header("Range", "bytes=%d-" % have)
        try:
            with urllib.request.urlopen(req, timeout=3600) as r:
                mode = "ab" if have and r.status == 206 else "wb"
                if mode == "wb":
                    have = 0
                with open(part, mode) as f:
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
        except Exception as e:  # noqa: BLE001
            say("  fetch error: %r" % (e,))
        if _ok(part):
            part.rename(dest)
            say("%s: verified %d MiB" % (dest.name, dest.stat().st_size >> 20))
            return dest
        got = part.stat().st_size if part.exists() else 0
        say("  incomplete (%d MiB%s), retrying" % (got >> 20,
            "" if expect_size is None else " of %d" % (expect_size >> 20)))
    raise SystemExit("tribblix: could not fetch a complete %s (last %d bytes)"
                     % (dest.name, part.stat().st_size if part.exists() else 0))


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

    def keys(self, text: str, per_key: float = 0.10) -> None:
        for ch in text:
            if "A" <= ch <= "Z":
                # QEMU sendkey needs shift-<lower> for uppercase; `sendkey P` is invalid and DROPPED
                name = "shift-" + ch.lower()
            elif "a" <= ch <= "z" or ch.isdigit():
                name = ch
            else:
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


def _drive_to_live_root(work, con) -> None:
    """Wait for the live boot, answer the keyboard prompt, and log in as root."""
    say("boot: waiting for live environment ...")
    con.pump(115)
    con.dbgshot(work, "01_after_boot")
    con.keys("\r"); con.pump(3)                 # accept keyboard layout default (47)
    for _ in range(6):                            # pass splash / land at login
        con.keys("\r"); con.pump(2)
    con.dbgshot(work, "02_past_kbd")
    con.keys("root\r"); con.pump(3)
    con.keys("tribblix\r"); con.pump(6)
    con.dbgshot(work, "03_login")


def _qemu(work, iso, target, *, boot_from_disk: bool, accel, cpu, worker=None):
    """Start a QEMU with monitor+serial sockets. boot_from_disk=True omits the CD (boots target)."""
    mon_path = work / "mon.sock"; ser_path = work / "ser.sock"
    for pth in (mon_path, ser_path):
        try: pth.unlink()
        except FileNotFoundError: pass
    ovmf_code = os.environ.get("EASYFSMOD_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd")
    ovmf_vars_env = os.environ.get("EASYFSMOD_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd")
    ovmf_vars = work / "OVMF_VARS.fd"
    if not ovmf_vars.exists():
        shutil.copy2(ovmf_vars_env, ovmf_vars)
    cmd = ["qemu-system-x86_64",
           "-machine", "q35,accel=%s,vmport=off" % accel,
           "-cpu", cpu, "-smp", "2", "-m", "2048",
           "-vga", "std", "-usb", "-device", "usb-kbd",
           "-drive", "if=pflash,format=raw,readonly=on,file=%s" % ovmf_code,
           "-drive", "if=pflash,format=raw,file=%s" % ovmf_vars]
    if worker is not None:
        # worker boots ALONE (bootindex 0) from its own virtio disk; a qemu-xhci controller is present so
        # the target can be HOT-ADDED as usb-storage after boot (attaching it at boot crash-loops init).
        cmd += ["-drive", "file=%s,if=none,format=raw,id=wk" % worker,
                "-device", "virtio-blk-pci,drive=wk,bootindex=0",
                "-usb", "-device", "qemu-xhci,id=xhci"]
    elif boot_from_disk:
        cmd += ["-drive", "file=%s,if=none,format=raw,id=hd" % target,
                "-device", "virtio-blk-pci,drive=hd,bootindex=0"]
    else:
        cmd += ["-drive", "file=%s,media=cdrom,readonly=on,if=none,id=cd" % iso,
                "-device", "ide-cd,drive=cd,bootindex=0",
                "-drive", "file=%s,if=none,format=raw,id=hd" % target,
                "-device", "virtio-blk-pci,drive=hd,bootindex=1"]
    cmd += ["-netdev", "user,id=net0", "-device", "virtio-net-pci,netdev=net0",
            "-serial", "unix:%s,server=on,wait=off" % ser_path,
            "-monitor", "unix:%s,server=on,wait=off" % mon_path,
            "-qmp", "unix:%s,server=on,wait=off" % (work / "qmp.sock"),
            "-display", "none", "-no-reboot"]
    log = open(work / ("console_%s.log" % ("worker" if worker else ("boot" if boot_from_disk else "inst"))), "wb")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    con = _Console(mon_path, ser_path); con.connect(); con.log = log
    return proc, con, log


def build_appliance(work: pathlib.Path) -> pathlib.Path:
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    iso_meta = {
        "0m41.2": (412702720, "acc69d329d777526513e387d31f4f3ab0c344ce0"),
    }.get(VERSION)
    if iso_meta:
        iso = fetch(ISO_URL, work / ("tribblix-%s-minimal.iso" % VERSION),
                    expect_size=iso_meta[0], expect_sha1=iso_meta[1])
    else:
        iso = fetch(ISO_URL, work / ("tribblix-%s-minimal.iso" % VERSION))
    agent = fetch(AGENT_URL, work / "easyvm-agent")
    target = work / "tribblix.raw"
    if not target.exists():
        subprocess.run(["truncate", "-s", os.environ.get("TRIBBLIX_DISK_GIB", "8") + "G", str(target)], check=True)

    http_port = _free_port()
    httpdir = work / "http"; httpdir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent, httpdir / "easyvm-agent")
    _serve_http(httpdir, http_port)

    # Use Editor(hotplug=True) — the EXACT path that is 5/5 green for OmniOS/illumos hotplug: the
    # worker boots on q35 + qemu-xhci and its own disk, and the target is hot-added as usb-storage.
    from .. import Editor
    os.environ["EASYFSMOD_AGENT_TIMEOUT"] = os.environ.get("EASYFSMOD_AGENT_TIMEOUT", "720")
    with Editor(work, fs="illumos-zfs", appliance_disk=worker, hotplug=True) as ed:
        ed.open(str(target), format="raw")     # hot-add target, discover its guest device
        tdev = ed._device
        say("worker up; target hot-attached as %s; installing core+drivers+agent ..." % tdev)
        script = _minimal_bootstrap_script(AGENT_PORT, http_port, tdev)
        (httpdir / "boot.sh").write_text(script)
        code, out = ed.run(
            "cd /tmp && rm -f boot.sh && wget http://10.0.2.2:%d/boot.sh && sh /tmp/boot.sh" % http_port,
            timeout=3600)
        print("== bootstrap output ==\n" + out[-5000:], flush=True)
        print("rc=%d" % code, flush=True)

    # ---- phase 3: boot the NEW minimal disk standalone, verify agent autostarts ----
    say("PHASE 3: boot lightweight disk alone, verify agent autostart")
    from ..agent import ReverseAgentServer
    reverse = ReverseAgentServer(AGENT_PORT).start()
    proc, con, log3 = _qemu(work, None, target, boot_from_disk=True, accel="kvm:tcg",
                            cpu=os.environ.get("EASYFSMOD_CPU", "host"))
    try:
        deadline = time.time() + 600
        while time.time() < deadline:
            if proc.poll() is not None:
                raise SystemExit("tribblix-min: boot qemu exited (%d)" % proc.returncode)
            if reverse.healthz():
                say("AUTOSTART OK: minimal disk agent connected on cold boot")
                break
            con.pump(5)
        else:
            con.screendump(work / "shot_min_fail.ppm")
            raise SystemExit("tribblix-min: agent did not autostart within 600s")
        try: reverse.agent().shutdown()
        except Exception: pass
        try: proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try: proc.wait(timeout=30)
            except subprocess.TimeoutExpired: proc.kill()
    finally:
        log3.close()

    say("punching holes + compressing minimal disk ...")
    subprocess.run(["fallocate", "--dig-holes", str(target)], check=False)
    packed = target.with_name(target.name + ".zst")
    subprocess.run(["zstd", "-T0", "-19", "-q", "-f", "-o", str(packed), str(target)], check=True)
    say("done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="tribblix.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--minimal", action="store_true",
                    help="bootstrap a minimal image from a worker Tribblix disk (needs EASYFSMOD_TRIBBLIX_WORKER)")
    a = ap.parse_args()
    if a.minimal:
        build_minimal(pathlib.Path(a.work))
    else:
        build_appliance(pathlib.Path(a.work))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
