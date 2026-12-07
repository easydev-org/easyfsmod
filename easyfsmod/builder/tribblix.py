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


def _require_kvm(accel: str) -> None:
    """NEVER fall back to TCG. If accel includes kvm, /dev/kvm MUST exist and be usable or we abort."""
    if "kvm" in accel:
        kvm = "/dev/kvm"
        import os as _os
        if not _os.path.exists(kvm):
            raise SystemExit("tribblix: accel=%r but %s missing — refusing to run on TCG (slow/broken)"
                             % (accel, kvm))
        if not _os.access(kvm, _os.R_OK | _os.W_OK):
            raise SystemExit("tribblix: accel=%r but %s not accessible to uid %d; chmod it or run as root"
                             % (accel, kvm, _os.getuid()))


def _qemu(work, iso, target, *, boot_from_disk: bool, accel, cpu, worker=None, uefi=True):
    """Start a QEMU with monitor+serial sockets. boot_from_disk=True omits the CD (boots target).
    uefi=False uses legacy SeaBIOS instead of OVMF: a disk installed by `zpool create -B` + bootadm
    has gptzfsboot (legacy BIOS) but NO FAT ESP, so OVMF/UEFI cannot boot it. Boot such disks with
    SeaBIOS. (The install media itself IS UEFI-bootable via efiboot.img, so phase 1 keeps uefi=True.)"""
    _require_kvm(accel)
    mon_path = work / "mon.sock"; ser_path = work / "ser.sock"
    for pth in (mon_path, ser_path, work / "qmp.sock"):
        try: pth.unlink()
        except FileNotFoundError: pass
    ovmf_code = os.environ.get("EASYFSMOD_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd")
    ovmf_vars_env = os.environ.get("EASYFSMOD_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd")
    ovmf_vars = work / "OVMF_VARS.fd"
    cmd = ["qemu-system-x86_64",
           "-machine", "q35,accel=%s,vmport=off" % accel,
           "-cpu", cpu, "-smp", "2", "-m", "2048",
           "-vga", "std", "-usb", "-device", "usb-kbd"]
    if uefi:
        if not ovmf_vars.exists():
            shutil.copy2(ovmf_vars_env, ovmf_vars)
        cmd += ["-drive", "if=pflash,format=raw,readonly=on,file=%s" % ovmf_code,
                "-drive", "if=pflash,format=raw,file=%s" % ovmf_vars]
    if worker is not None:
        # worker boots ALONE (bootindex 0) from its own virtio disk; a qemu-xhci controller is present so
        # the target can be HOT-ADDED as usb-storage after boot (attaching it at boot crash-loops init).
        # boot the worker ALONE with NO usb/xhci (probe-proven stable); xhci is added at RUNTIME via
        # QMP after boot, because putting qemu-xhci on the boot command line makes Tribblix's init
        # crash-loop (signal 9). OmniOS tolerates boot-time xhci; Tribblix does not.
        # Worker boots alone with an EMPTY PCIe root port reserved for a later xhci hotplug. Adding
        # qemu-xhci on the boot cmdline crashes Tribblix init (signal 9); the root port itself is inert,
        # and we hot-add xhci onto it after boot.
        # Boot the worker with EXACTLY the phase-3-stable device set (virtio-blk + net + the -usb/UHCI
        # controller from _qemu's base args). No xhci, no pcie-root-port — Tribblix init crash-loops if
        # any extra PCIe device is present at boot. usb-storage is hot-added onto usb-bus.0 (UHCI) later.
        cmd += ["-drive", "file=%s,if=none,format=raw,id=wk" % worker,
                "-device", "virtio-blk-pci,drive=wk,bootindex=0"]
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
            "-display", "none", "-no-reboot"]
    # NOTE: deliberately NO "-no-shutdown". A freshly-installed illumos updates its boot archive and
    # REBOOTS on first boot. With -no-reboot the qemu EXITS on that reset (clean), and phase2/phase3
    # then relaunch a fresh qemu for the next boot — that retry loop is how we survive the first-boot
    # reboot. Adding -no-shutdown would instead FREEZE qemu at the "rebooting..." screen forever.
    log = open(work / ("console_%s.log" % ("worker" if worker else ("boot" if boot_from_disk else "inst"))), "wb")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    con = _Console(mon_path, ser_path); con.connect(); con.log = log
    return proc, con, log


def build_appliance(work: pathlib.Path, minimal: bool = False) -> pathlib.Path:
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
        subprocess.run(["truncate", "-s", os.environ.get("TRIBBLIX_DISK_GIB", "1") + "G", str(target)], check=True)

    http_port = _free_port()
    httpdir = work / "http"; httpdir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent, httpdir / "easyvm-agent")
    _serve_http(httpdir, http_port)

    _accel = os.environ.get("EASYFSMOD_ACCEL", "kvm")
    from ..agent import ReverseAgentServer
    reverse = ReverseAgentServer(AGENT_PORT).start()
    accel = os.environ.get("EASYFSMOD_ACCEL", "kvm")
    cpu = os.environ.get("EASYFSMOD_CPU", "host")

    try:
        # ============ PHASE 1: install base-only Tribblix onto the target ============
        say("PHASE 1: boot ISO, install base-only to target")
        proc, con, log1 = _qemu(work, iso, target, boot_from_disk=False, accel=accel, cpu=cpu)
        try:
            _drive_to_live_root(work, con)
            # Serve a setup.sh that does the whole install+seed inside the guest (disk detection,
            # live_install, agent install, rc.local). We just type one short command — robust against
            # sendkey char mangling and lets us keep the logic in a real file.
            if minimal:
                # MINIMAL: install core-tribblix + drivers ONLY (no base) from the live ISO's LOCAL
                # package dir (/.cdrom/pkgs) — the live env is a full Tribblix with zap, so this is the
                # reliable, fast path to a <100MiB system. Runs in the live ramdisk root.
                setup = _minimal_bootstrap_script(AGENT_PORT, http_port, "", src="/.cdrom/pkgs")
            else:
                setup = _setup_script(http_port, AGENT_PORT)
            (httpdir / "setup.sh").write_text(setup)
            (httpdir / "setup.sh").chmod(0o644)
            (httpdir / "phase2.sh").write_text(_phase2_script(http_port, AGENT_PORT))
            (httpdir / "phase2.sh").chmod(0o644)
            say("fetching setup.sh in guest (simple discrete commands) ...")
            url = "http://10.0.2.2:%d/setup.sh" % http_port
            # short, discrete lines (avoid long sendkey strings that can drop chars)
            # network is already up in the live image (vioif gets DHCP); fetch with plain wget
            # (default saves to ./setup.sh) — NO -O, NO uppercase PATH, to dodge sendkey quirks.
            steps = [
                "cd /tmp",
                "rm -f setup.sh",
                # retry wget a few times (live-net can be briefly down right after login)
                "for i in 1 2 3 4 5; do wget %s && break; sleep 3; done" % url,
                "ls -l setup.sh",
            ]
            for line in steps:
                con.keys(line + "\r"); con.pump(2)
            # confirm the HTTP server saw the fetch
            for _ in range(40):
                if (httpdir / ".setup_fetched").exists():
                    say("setup.sh FETCHED by guest")
                    break
                time.sleep(3)
            else:
                con.dbgshot(work, "04a_fetch_failed")
                raise SystemExit("tribblix: guest did NOT fetch setup.sh - see shot 04a_fetch_failed")
            say("running setup.sh (install base-only + seed agent) ...")
            con.keys("sh setup.sh\r")
            # Capture the disk-selection + zpool output while it is still on the VGA console. The
            # bootstrap prints iostat/format/candidates early; a shot ~8s in catches it.
            con.pump(8)
            con.dbgshot(work, "04a_setup_start")
            # Detect real install progress host-side: live_install creates a zpool on target.raw, so
            # its ALLOCATED blocks grow well beyond an empty 8G sparse file. Poll `du` (disk usage).
            import subprocess as _sp
            base_used = _sp.run(["du", "-sm", str(target)], capture_output=True, text=True) \
                .stdout.split()[0]
            say("target.raw disk-usage before install: %s MiB" % base_used)
            ok = False
            for _i in range(120):   # up to 1200s
                used = _sp.run(["du", "-sm", str(target)], capture_output=True, text=True).stdout.split()[0]
                if int(used) > int(base_used) + 200:   # >200 MiB written => install happened
                    say("install detected (target.raw grew to %s MiB)" % used)
                    ok = True
                    break
                if _i in (6, 18, 36, 60):          # ~60s, 180s, 360s, 600s: snapshot progress
                    con.dbgshot(work, "04p_%03ds" % (_i * 10))
                time.sleep(10)
            if not ok:
                con.dbgshot(work, "04b_install_nogrow")
                say("WARN: target.raw did not grow - install may have failed; see shot 04b")
            else:
                con.dbgshot(work, "04c_install_ok")
            time.sleep(120)  # let live_install finish (bootloader/reconfigure) before powering off
            con.dbgshot(work, "04_installed")
        finally:
            try: proc.terminate(); proc.wait(timeout=30)
            except Exception: proc.kill()
            log1.close()
            try: con.mon.close() if con.mon else None
            except Exception: pass

        # UFS disks boot via MBR/gptzfsboot (legacy BIOS) -> must use SeaBIOS, not OVMF/UEFI.
        _disk_uefi = not (os.environ.get("EASYFSMOD_TRIBBLIX_UFS", "1") == "1")
        # ============ PHASE 2: boot from installed disk, wait for agent ============
        say("PHASE 2: boot installed disk, wait for agent reverse connection")
        # A freshly-installed illumos updates its boot archive on first boot and REBOOTS once
        # ("Reboot required"). That is expected. We allow up to 3 disk boots: wait through the first-boot
        # reboot, then log in, bring the network up, and run phase2.sh (installs + starts the agent).
        reverse_ok = False
        con = None
        for _boot in range(3):
            proc, con, log2 = _qemu(work, iso, target, boot_from_disk=True, accel=accel, cpu=cpu, uefi=_disk_uefi)
            try:
                exited = False
                for _t in (20, 20, 20, 20, 20, 20, 20, 20, 20, 20, 20, 20):   # up to 240s per boot
                    con.pump(_t)
                    if proc.poll() is not None:
                        con.dbgshot(work, "05a_boot_exited_%d" % _boot)
                        exited = True
                        break
                con.dbgshot(work, "05a_after_boot_%d" % _boot)
                if exited and _boot < 2:
                    say("phase2: qemu exited (likely first-boot reboot); booting disk again ...")
                    continue
                con.keys("root\r"); con.pump(3)
                con.keys("tribblix\r"); con.pump(6)
                con.dbgshot(work, "05b_installed_login_%d" % _boot)
                net = [
                    "svcadm enable network/physical:default",
                    "svcadm enable network/ip-interface-management:default 2>/dev/null",
                    "ipadm create-if vioif0 2>/dev/null",
                    "ipadm create-addr -T dhcp vioif0/v4 2>/dev/null",
                    "ipadm create-addr -T static -a 10.0.2.15/24 vioif0/v4static 2>/dev/null",
                    "ipadm show-addr vioif0/v4",
                    "ifconfig vioif0",
                ]
                for line in net:
                    con.keys(line + "\r"); con.pump(2)
                url = "http://10.0.2.2:%d/phase2.sh" % http_port
                con.keys("cd /tmp; rm -f phase2.sh; wget %s\r" % url); con.pump(4)
                con.keys("sh phase2.sh\r"); con.pump(10)
                con.dbgshot(work, "05c_phase2_ran_%d" % _boot)
                deadline = time.time() + 300
                while time.time() < deadline:
                    if proc.poll() is not None:
                        break
                    if reverse.healthz():
                        say("agent connected (phase-2 config boot)")
                        reverse_ok = True
                        break
                    con.pump(5)
                try: reverse.agent().shutdown()
                except Exception: pass
                try: proc.wait(timeout=120)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try: proc.wait(timeout=30)
                    except subprocess.TimeoutExpired: proc.kill()
                if reverse_ok:
                    break
                if _boot < 2:
                    say("phase2: agent not connected this boot; retrying disk boot ...")
            finally:
                try: log2.close()
                except Exception: pass
        if not reverse_ok:
            if con is not None:
                con.dbgshot(work, "05z_phase2_failed")
            raise SystemExit("tribblix: agent never connected in phase2 after retries")

        # ============ PHASE 3: COLD BOOT — verify agent auto-starts (no manual input) ============
        say("PHASE 3: cold boot installed disk, verify agent autostarts")
        auto_ok = False
        for _cb in range(3):
            proc, con, log3 = _qemu(work, iso, target, boot_from_disk=True, accel=accel, cpu=cpu, uefi=_disk_uefi)
            try:
                deadline = time.time() + 400
                while time.time() < deadline:
                    if proc.poll() is not None:
                        break
                    if reverse.healthz():
                        say("AUTOSTART OK: agent connected on cold boot with no manual input")
                        auto_ok = True
                        break
                    con.pump(5)
                if auto_ok:
                    # ===== FileOS: TRIM the live installed disk via the agent (no reinstall, no sendkey) =====
                    # The agent lets us run arbitrary commands as root on the booted image — exactly the
                    # "boot the existing disk and edit it" path. First measure, then cut what never loads
                    # by only keeping what q35-virtio needs, rebuild the boot archive, and zero-fill freed
                    # space so the outer zstd shrinks. Each command's rc+output is logged for the CI log.
                    def _ex(cline, t=600):
                        try:
                            rc,out = reverse.agent().exec(cline, timeout=t)
                        except Exception as e:  # noqa
                            return -1, repr(e)
                        return rc, out
                    say("phase3: measuring /usr /lib /kernel breakdown (via agent) ...")
                    for probe in [
                        "df -h /",
                        "du -sk /usr /lib /kernel /platform /etc /var /opt 2>/dev/null",
                        "du -sk /usr/* 2>/dev/null | sort -n | tail -12",
                        "du -sk /lib/* 2>/dev/null | sort -n | tail -8",
                        "du -sk /usr/share/* 2>/dev/null | sort -n | tail -10",
                        "du -sk /usr/lib/* 2>/dev/null | sort -n | tail -15",
                        "du -sk /usr/lib/fs/* 2>/dev/null | sort -n | tail -20",
                        "du -sk /usr/bin/* 2>/dev/null | sort -n | tail -10",
                    ]:
                        rc,out = _ex(probe)
                        say("phase3 probe [%s] rc=%d:\n%s" % (probe, rc, out[:1800]))
                    # SAFE aggressive cuts: localised docs/man already gone; now drop non-loading data that
                    # the fs-editing appliance never touches. This is deterministic (not sendkey).
                    say("phase3: applying FileOS trim ...")
                    trim = (
                        # docs/locale/X/fonts/debug/headers
                        "rm -rf /usr/share/man /usr/share/doc /usr/share/info /usr/share/locale "
                        "/usr/lib/locale /usr/share/icons /usr/share/fonts /usr/share/help "
                        "/usr/share/examples /usr/include /usr/lib/debug /usr/share/gtk-doc "
                        "/usr/dict /usr/share/lib/terminfo /usr/share/terminfo 2>/dev/null; "
                        # static libs + object files (never needed at runtime, link-time only)
                        "find /usr/lib /lib -name '*.a' -exec rm -f {} + 2>/dev/null; "
                        "find /usr/lib /lib -name '*.o' -exec rm -f {} + 2>/dev/null; "
                        # fs helpers: keep only ufs/zfs/pcfs/hsfs (mount/fsck/mkfs we use); drop the rest
                        "for d in nfs smb autofs; do "
                        "rm -rf /usr/lib/fs/$d 2>/dev/null; done; "
                        # auth/crypto we do not use (no ssh/gss/sasl/kerberos) — keep libc's pam_unix path
                        "rm -rf /usr/lib/gss /usr/lib/sasl /usr/lib/sasl2 /usr/lib/krb5 /usr/lib/pkcs11 "
                        "/usr/lib/security/ldap 2>/dev/null; "
                        # TPM/smartcard/print/ipf/ppp/samba extras that never load in the appliance
                        "rm -rf /usr/lib/tpm /usr/lib/pcsc /usr/lib/print /usr/lib/ipf /usr/lib/pppd "
                        "/usr/lib/samba /usr/lib/smbsrv /usr/lib/inet 2>/dev/null; "
                        # big non-essential tool dirs
                        "rm -rf /usr/sadm /usr/ccs /usr/xpg4 2>/dev/null; find /opt -mindepth 1 -maxdepth 1 ! -name easyfsmod -exec rm -rf {} + 2>/dev/null; "
                        "rm -rf /usr/lib/zap /usr/bin/zap /var/sadm /var/zap /etc/zap 2>/dev/null; "
                        "echo trimmed-fileos"
                    )
                    rc,out = _ex(trim, t=1200)
                    say("phase3 trim rc=%d: %s" % (rc, out[-300:]))
                    rc,out = _ex("du -sk /usr /lib 2>/dev/null; du -sk /usr/lib/* 2>/dev/null | sort -n | tail -8; df -h /", t=300)
                    say("phase3 after-trim: %s" % out)
                    # ===== safe lib-dir trim: remove whole /usr/lib subdirs that only serve features
                    # FileOS never uses (SSH, GSS/Kerberos, IPsec/IKE, SCSI admin, cfgadm, PKCS#11
                    # engines, printing, NFS). These are self-contained subdirectories, so removing them
                    # cannot break mount/zfs/svc/agent (those use /lib + /usr/lib top-level libc/libnsl).
                    say("phase3: safe /usr/lib subdir trim ...")
                    libtrim = (
                        "rm -rf /usr/lib/ssh /usr/lib/gss /usr/lib/krb5 /usr/lib/libike* "
                        "/usr/lib/engines-3 /usr/lib/scsi /usr/lib/cfgadm /usr/lib/inet "
                        "/usr/lib/sasl /usr/lib/sasl2 /usr/lib/print /usr/lib/lp /usr/lib/nfs "
                        "/usr/lib/security/ldap /usr/lib/security/pam_krb5* "
                        "/usr/lib/fs/nfs /usr/lib/fs/smb /usr/lib/fs/autofs "
                        "/usr/lib/libxml2* 2>/dev/null; "
                        "echo libtrim-done"
                    )
                    rc,out = _ex(libtrim, t=300)
                    say("phase3 libtrim rc=%d: %s" % (rc, out[-200:]))
                    rc,out = _ex("du -sk /usr/lib/* 2>/dev/null | sort -n | tail -8; df -h /", t=120)
                    say("phase3 after libtrim: %s" % out)
                    # rebuild boot archive so the trimmed disk still boots
                    rc,out = _ex("bootadm update-archive -R / 2>&1 | tail -4", t=600)
                    say("phase3 update-archive rc=%d: %s" % (rc, out[-400:]))
                    # zero-fill free space so freed blocks become 0 and the outer zstd crushes them
                    rc,out = _ex("dd if=/dev/zero of=/.zf bs=1048576 2>/dev/null; sync; rm -f /.zf; sync; echo zerofill-done", t=1200)
                    say("phase3 zerofill rc=%d: %s" % (rc, out[-200:]))
                    rc,out = _ex("df -h /", t=120)
                    say("phase3 final df: %s" % out)
                    # VERIFY the agent survived the trims (it must be on disk for autostart next boot)
                    rc,out = _ex("ls -l /opt/easyfsmod/bin/easyvm-agent /opt/easyfsmod/bin/agent-up.sh 2>&1; ls -l /lib/svc/manifest/site/easyvm-agent.xml 2>&1", t=60)
                    say("phase3 agent-present check rc=%d: %s" % (rc, out))
                try: reverse.agent().shutdown()
                except Exception: pass
                try: proc.wait(timeout=120)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try: proc.wait(timeout=30)
                    except subprocess.TimeoutExpired: proc.kill()
                if auto_ok:
                    break
                if _cb < 2:
                    say("phase3: no autostart this boot (maybe first-boot reboot); retrying ...")
            finally:
                try: log3.close()
                except Exception: pass
        if not auto_ok:
            if con is not None:
                con.dbgshot(work, "07_autostart_failed")
            raise SystemExit("tribblix: agent did NOT autostart on cold boot after retries")
    finally:
        try: reverse.close()
        except Exception: pass

    # DO NOT fallocate --dig-holes this disk: it is a ZFS pool. ZFS stores real zero data blocks and
    # checksums them; punching those into sparse holes corrupts the pool and makes the installed
    # system's init crash-loop on boot. zstd compresses the genuine sparse tail (from truncate) fine.
    packed = target.with_name(target.name + ".zst")
    subprocess.run(["zstd", "-T0", "-19", "-q", "-f", "-o", str(packed), str(target)], check=True)
    say("done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed


def _wait_serial_or_time(con, *, seconds: float) -> None:
    con.pump(seconds)


def _setup_script(http_port: int, agent_port: int) -> str:
    """The guest-side installer, fetched via curl and run with sh. Runs in the live Tribblix shell.

    - pick the target disk: the virtio-blk disk that is NOT the install CD. We compare against the
      disk backing the live ramdisk / cdrom by excluding any disk whose capacity is small (<2G) and
      the one `format` marks as cdrom; fall back to the largest /dev/dsk disk.
    - run live_install.sh -G <disk> (base-only overlay; no desktop/dev/driver bulk).
    - install the agent into the new root (/a) and wire rc.local -> rc3.d for autostart.
    - pre-answer the first-boot keyboard/sysconfig so the installed boot doesn't hang.
    """
    return r"""#!/bin/sh
# find the target disk: the whole disk whose slice-2 has > 4,000,000 sectors (8G target; the CD is
# ~400K sectors and the live ramdisk has no /dev/dsk node). Print everything for the log.
echo "== disks =="
# Enumerate whole disks from `format` (authoritative; lists even unlabeled disks with capacity).
format </dev/null > /tmp/fmt.txt 2>&1
cat /tmp/fmt.txt
# disks are lines "  0. c1t0d0 <...>" ; pick the one tagged 'disk' (not 'cd/dvd') with the largest size.
TARGET=""
BEST=0
for d in /dev/dsk/c*t*d*s2; do
  [ -e "$d" ] || continue
  name=$(basename "$d" | sed 's/s2$//')
  # sector count of slice 2 if a label exists, else capacity from format
  secs=$(prtvtoc "$d" 2>/dev/null | awk '$1==2{print $5}')
  if [ -z "$secs" ] || [ "$secs" = "0" ] 2>/dev/null; then
    # unlabeled: total sectors from fdisk
    secs=$(fdisk -W - "$name" 2>/dev/null | awk '/total sectors/{print $1; exit}')
  fi
  echo "CHECK $name secs=$secs"
  [ -z "$secs" ] && continue
  if [ "$secs" -gt "$BEST" ] 2>/dev/null; then BEST=$secs; TARGET=$name; fi
done
# the target is our 8G virtio disk; the install CD is ~0.4G. Require > 2,000,000 sectors (~1G).
if [ "${BEST:-0}" -lt 2000000 ] 2>/dev/null; then
  # fallback: any c*t*d* that is not the boot cd c1t0d0
  for d in /dev/dsk/c*t*d*s2; do
    [ -e "$d" ] || continue
    n=$(basename "$d" | sed 's/s2$//')
    [ "$n" = "c1t0d0" ] && continue
    TARGET=$n; BEST=9999999; break
  done
fi
echo "TARGET=$TARGET BEST=$BEST"
[ -z "$TARGET" ] && { echo NO_TARGET; exit 1; }

cd /root
# The default 2g swap zvol is the main laid-down bloat (zstd can't shrink ZFS-committed blocks).
# Passing -s in any form makes live_install's getopts bail, so instead EDIT the script's default
# SWAPSIZE to a tiny value, then run the plain known-good invocation. (Backup in case sed misses.)
sed -i 's/^SWAPSIZE="2g"/SWAPSIZE="64m"/' live_install.sh
grep '^SWAPSIZE=' live_install.sh
./live_install.sh -G "$TARGET" > /tmp/setup.log 2>&1
echo "INSTALL_RC=$?" 
tail -6 /tmp/setup.log

# agent install is done in phase 2 (inside the booted installed system), not here.
sync
echo INSTALLED
echo SEEDED
""" % {"hp": http_port, "ap": agent_port}


def _phase2_script(http_port: int, agent_port: int) -> str:
    """Runs INSIDE the booted installed Tribblix system (real root): fetch the agent, install it as an
    SMF service, start it. Networking is already brought up by the caller."""
    return r"""#!/bin/sh
set -x
mkdir -p /opt/easyfsmod/bin /var/log
cd /tmp
rm -f easyvm-agent
curl -fsSL http://10.0.2.2:%(hp)d/easyvm-agent -o easyvm-agent || wget http://10.0.2.2:%(hp)d/easyvm-agent
mv -f easyvm-agent /opt/easyfsmod/bin/easyvm-agent
chmod 755 /opt/easyfsmod/bin/easyvm-agent
ls -l /opt/easyfsmod/bin/easyvm-agent
cat > /opt/easyfsmod/bin/agent-up.sh <<'SH'
#!/sbin/sh
# Bring vioif0 up with a STATIC address (qemu user-net 10.0.2.x). nwamd/DHCP under the illumos appliance
# is unreliable, so we do it explicitly here; then exec the agent on the v2 reverse channel.
/sbin/ifconfig vioif0 plumb 2>/dev/null || true
/sbin/ipadm create-if vioif0 2>/dev/null || true
/sbin/ipadm create-addr -T static -a 10.0.2.15/24 vioif0/v4 2>/dev/null || true
/sbin/route add default 10.0.2.2 2>/dev/null || true
exec /opt/easyfsmod/bin/easyvm-agent -connect 10.0.2.2:%(ap)d
SH
chmod 755 /opt/easyfsmod/bin/agent-up.sh

# SMF manifest -> import now (real root) and enable
mkdir -p /lib/svc/manifest/site
cat > /lib/svc/manifest/site/easyvm-agent.xml <<'XML'
<?xml version="1.0"?>
<!DOCTYPE service_bundle SYSTEM "/usr/share/lib/xml/dtd/service_bundle.dtd.1">
<service_bundle type="manifest" name="easyvm-agent">
  <service name="site/easyvm-agent" type="service" version="1">
    <create_default_instance enabled="true"/>
    <single_instance/>
    <dependency name="network" grouping="optional_all" restart_on="none" type="service">
      <service_fmri value="svc:/network/physical:default"/>
    </dependency>
    <exec_method type="method" name="start" exec="/opt/easyfsmod/bin/agent-up.sh" timeout_seconds="180">
      <method_context><method_credential user="root"/></method_context>
    </exec_method>
    <exec_method type="method" name="stop" exec=":kill" timeout_seconds="60"/>
    <property_group name="restarter" type="framework">
      <propval name="duration" type="astring" value="contract"/>
    </property_group>
  </service>
</service_bundle>
XML
svccfg import /lib/svc/manifest/site/easyvm-agent.xml
svcadm enable site/easyvm-agent

# ---- PERSIST the network so a COLD reboot brings it up automatically (this was the missing piece:
# runtime ipadm worked but the config wasn't guaranteed to survive reboot). ipadm configs persist in
# /etc/ipadm/ipadm.conf; ensure the services that apply them at boot are enabled. ----
svcadm enable network/physical:default
svcadm enable network/ip-interface-management:default
svcadm enable network/routing-setup:default 2>/dev/null || true
ipadm create-if vioif0 2>/dev/null || true
ipadm create-addr -T dhcp vioif0/v4 2>/dev/null || ipadm create-addr -T static -a 10.0.2.15/24 vioif0/v4 2>/dev/null || true
# persist a default route fallback for the static case
echo 10.0.2.2 > /etc/defaultrouter 2>/dev/null || true
ipadm show-addr 2>&1 | head
svcs site/easyvm-agent network/physical:default

# start the agent now (SMF may need a refresh); do NOT rely on a bare background direct-launch — we
# want the SMF path validated. Refresh+enable, then give it a moment.
svcadm refresh site/easyvm-agent 2>/dev/null || true
svcadm enable site/easyvm-agent 2>/dev/null || true
sleep 5
svcs -x site/easyvm-agent 2>&1 | head
echo PHASE2_DONE
""" % {"hp": http_port, "ap": agent_port}


def _serve_http(root: pathlib.Path, port: int) -> None:
    import http.server
    import socketserver
    import threading

    class H(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(root), **k)

        def log_message(self, *a):
            pass

        def do_GET(self):
            try:
                with open(root / ".reqlog", "a") as _f:
                    _f.write(self.path + "\n")
                if self.path.startswith("/diag/"):
                    self.send_response(200); self.end_headers()
                    self.wfile.write(b"ok"); return
                if "setup.sh" in self.path:
                    (root / ".setup_fetched").write_text("1")
                if "easyvm-agent" in self.path:
                    (root / ".agent_fetched").write_text("1")
            except Exception:  # noqa: BLE001
                pass
            return super().do_GET()

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(n)
                name = (self.path.strip("/").replace("/", "_") or "upload") + ".txt"
                (root / name).write_bytes(body)
            except Exception:  # noqa: BLE001
                pass
            self.send_response(200); self.end_headers()

    httpd = socketserver.TCPServer(("0.0.0.0", port), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    say("serving agent at :%d (guest sees 10.0.2.2:%d)" % (port, port))


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ============================================================================================
# BOOTSTRAP MINIMAL (MVI): build a ~minimal Tribblix by using the already-published Tribblix disk
# as the WORKER (it boots, autostarts the agent, has zap + repos + network), attach a fresh target
# disk, and zap-install ONLY core-tribblix + kernel/platform + virtio drivers into a new pool —
# skipping `base` (which is what makes the ISO install ~518M). This is the "add only what boot
# needs" (mvix) route and should land far below the base install.
# ============================================================================================

# minimal package set: core-tribblix (SUNWcs/library/ksh/zfs/boot-loader/net/ssh/wget/zap/svr4)
# + kernel & platform + just the virtio drivers we need under q35 + real-mode (MVI: panic w/o it)
# + boot loader. NOTE: core-tribblix already pulls kernel security gss; kernel itself is separate.
MINIMAL_EXTRA_PKGS = [
    "TRIBsys-kernel", "TRIBsys-kernel-platform", "TRIBsys-boot-real-mode",
    "TRIBdrv-i86pc-platform", "TRIBdrv-i86pc-ioat", "TRIBdrv-i86pc-fipe",
    "TRIBdrv-misc-virtio", "TRIBdrv-storage-blkdev", "TRIBdrv-storage-vioblk",
    "TRIBdrv-storage-vioscsi", "TRIBdrv-net-vioif", "TRIBdrv-ser-usbser", "TRIBdrv-usb",
]


def _minimal_bootstrap_script(agent_port: int, http_port: int, tdev: str, src: str = "") -> str:
    """Runs in the WORKER (the published Tribblix disk). Creates a fresh pool on the target disk,
    zap-installs core-tribblix + the minimal drivers into it, seeds the agent, and installs a boot
    loader. The target is a second virtio disk in the worker VM (not c1t0d0 = the worker's own root)."""
    extras = " ".join(MINIMAL_EXTRA_PKGS)
    return r"""#!/bin/sh
set -x
# the hot-attached target device, passed from the host (e.g. /dev/rdsk/c2t0d0 or a cXtYdZ name).
# Normalise to the bare cXtYdZ name used by zpool/prtvtoc.
# Robust self-detect: the hot-added 8G target is the cXtYdZ we can successfully `zpool create rpool2`
# on (MEASURED: worker root=c1t0d0 and a few phantom cXtYdZ exist that are NOT usable whole disks).
ROOT=$(zpool status -P rpool 2>/dev/null | awk '/c[0-9]+t[0-9]+d[0-9]+/{print $1}' | head -1)
echo "ROOT=$ROOT"
/usr/sbin/devfsadm 2>/dev/null || true
# ---- EARLY DIAGNOSTIC: capture disk enumeration and POST it to the host immediately ----
DIAG=/tmp/diag.txt
{
  echo "PATH=$PATH"
  echo "== iostat -En ==";   /usr/bin/iostat -En 2>&1
  echo "== format ==";       /usr/sbin/format </dev/null 2>&1 | head -50
  echo "== ls /dev/dsk ==";  /usr/bin/ls -l /dev/dsk 2>&1
  echo "== ls /dev/rdsk =="; /usr/bin/ls -l /dev/rdsk 2>&1 | head -60
  echo "== df ==";           /usr/bin/df -h 2>&1
} > $DIAG 2>&1
/usr/bin/curl -s -X POST --data-binary @$DIAG "http://10.0.2.2:%(hp)d/diag-early" >/dev/null 2>&1 || /usr/bin/wget -q -O /dev/null --post-file=$DIAG "http://10.0.2.2:%(hp)d/diag-early" 2>/dev/null || true
cat $DIAG
TARGET="%(tdev)s"
made=""
if [ -n "$TARGET" ]; then
  TARGET=$(echo "$TARGET" | sed 's#/dev/[rd]*sk/##; s/s2$//; s#.*/##')
  /usr/sbin/zpool create -f -B -O compression=lz4 rpool2 "$TARGET" 2>&1 && made="$TARGET"
else
  # The 8G virtio target is an UNLABELED raw disk: it has NO /dev/dsk/*s2 slice node (a slice node
  # only appears after a disklabel exists). Enumerate WHOLE disks via `iostat -En` (reports exact
  # byte Size regardless of labels) and ALSO via `format` (lists capacity for unlabeled disks).
  # Pick the largest whole disk > 2 GiB that is NOT the running root and NOT the ~0.4G install CD.
  IO=$(/usr/bin/iostat -En 2>/dev/null)
  CANDS=$(printf '%%s\n' "$IO" | awk '
    { d=$1; sub(/.*\//,"",d); if (d ~ /^c[0-9]+t[0-9]+d[0-9]+$/) dev=d }
    /Size:/ { if (dev != "") { s=$0; sub(/.*</,"",s); sub(/[^0-9].*/,"",s); if (s+0 > 0) print dev, s; dev="" } }
  ')
  echo "== candidates from iostat =="; printf '%%s\n' "$CANDS"
  printf '%%s\n' "$CANDS" > /tmp/cands.txt
  while read -r n szr rest; do
    [ -z "$n" ] && continue
    case "$n" in *s[0-9]*) n=$(echo "$n" | sed 's/s[0-9]*$//');; esac
    case "$ROOT" in *"$n"*) echo "skip-root $n"; continue;; esac
    echo "cand $n size=$szr"
    if [ -n "$szr" ] && [ "$szr" -gt 2147483648 ] 2>/dev/null; then
      if /usr/sbin/zpool create -f -B -O compression=lz4 rpool2 "$n" 2>&1; then made="$n"; TARGET="$n"; break; fi
    fi
  done < /tmp/cands.txt
  # fallback: `format` for disks iostat might miss; use capacity from the "<...>" description
  if [ -z "$made" ]; then
    for n in $(/usr/sbin/format </dev/null 2>/dev/null | sed -n 's/^[ ]*[0-9][0-9]*\. \(c[0-9][0-9]*t[0-9][0-9]*d[0-9][0-9]*\)[ ].*/\1/p'); do
      case "$ROOT" in *"$n"*) continue;; esac
      if /usr/sbin/zpool create -f -B -O compression=lz4 rpool2 "$n" 2>&1; then made="$n"; TARGET="$n"; echo "made-by-format $n"; break; fi
    done
  fi
  # last resort: blindly try every cXtYdZ with an s2 or s0 node (zpool create on CD/ramdisk fails harmlessly)
  if [ -z "$made" ]; then
    for d in /dev/dsk/c*t*d*s2 /dev/dsk/c*t*d*s0; do
      [ -e "$d" ] || continue
      n=$(basename "$d" | sed 's/s[0-9]*$//')
      case "$ROOT" in *"$n"*) continue;; esac
      if /usr/sbin/zpool create -f -B -O compression=lz4 rpool2 "$n" 2>&1; then made="$n"; TARGET="$n"; echo "made-by-try $n"; break; fi
    done
  fi
fi
echo "TARGET=$TARGET made=$made"
[ -z "$made" ] && { echo NO_TARGET; exit 1; }

# ============================================================================================
# ROOT FILESYSTEM: UFS (default for the minimal appliance) or ZFS (fallback).
# WHY UFS: a ZFS pool scatters its metaslab/spacemap metadata across the WHOLE disk, so the outer
# `zstd` of the raw image cannot shrink it (compressed result ends up >= the real data; e.g. 155M of
# files -> 246M .zst). UFS — like ext4/FFS — writes data contiguously and leaves the tail a hole, so
# zstd compresses it like the Alpine/BSD appliances (single-digit-to-tens of MiB). The appliance only
# needs a bootable root + the fs tools; ZFS-on-USB target editing is unaffected (the zfs kernel module
# and zpool/zfs tools work regardless of what the ROOT fs is). Set EASYFSMOD_TRIBBLIX_UFS=0 for ZFS.
# ============================================================================================
if [ "%(use_ufs)s" = "1" ]; then
  echo "== ROOT=UFS: partition + newfs =="
  # Lay out the disk EXACTLY like Tribblix's format-a-disk.sh -B: FIRST write an fdisk (MBR) table with
  # a single Solaris partition (this is what gptzfsboot/installboot needs — without it the MBR boot
  # hangs at "Booting from Hard Disk..."), THEN carve VTOC slices 0 (root) + 8 (boot) inside it.
  DISK="/dev/rdsk/${TARGET}s2"
  # WIPE any stale label/GPT from a reused target so fdisk -B/prtvtoc don't read inconsistent geometry
  # (a stale GPT is a known source of I/O errors / wrong slice ends). Zero the first and last 1 MiB.
  echo "-- wipe stale label (first+last 1MiB) --"
  /usr/bin/dd if=/dev/zero of=/dev/rdsk/${TARGET}s2 bs=512 count=2048 2>&1 | /usr/bin/tail -1
  echo "-- fdisk -B (MBR Solaris partition) --"
  /sbin/fdisk -B /dev/rdsk/${TARGET}p0 2>&1
  /usr/sbin/devfsadm 2>/dev/null || true
  /usr/sbin/prtvtoc "$DISK" 2>/dev/null | /usr/bin/grep -v '^\*' > /tmp/tf
  echo "-- prtvtoc after fdisk --"; /usr/bin/cat /tmp/tf
  START0=$(/usr/bin/awk '{ if ($1 == "8") print $5}' /tmp/tf)
  END0=$(/usr/bin/awk '{ if ($1 == "2") print $6}' /tmp/tf)
  SIZE0=$((END0-START0)); SIZE0=$((SIZE0+1))
  echo "0 2 00 $START0 $SIZE0" > /tmp/of
  /usr/bin/awk '{ if ($1 == "8") print $1,$2,$3,$4,$5}' /tmp/tf >> /tmp/of
  echo "disk slice8 start=$START0 slice2 end=$END0 s0 size=$SIZE0"
  echo "-- new VTOC --"; /usr/bin/cat /tmp/of
  /usr/sbin/fmthard -s /tmp/of "$DISK" 2>&1
  /usr/bin/ls -l /dev/dsk/${TARGET}s0 || true
  echo "== newfs s0 =="
  echo y | /usr/sbin/newfs -m 1 /dev/rdsk/${TARGET}s0 2>&1 | /usr/bin/tail -6
  mkdir -p /a
  /usr/sbin/mount /dev/dsk/${TARGET}s0 /a 2>&1
  echo "===== MOUNT CHECK (UFS on /a) ====="
  /usr/bin/df -h /a 2>&1
  # WRITE TEST: prove the UFS can take a large write without I/O error BEFORE we lay down 300MB of
  # packages (a bad label/slice shows up here, not 20 minutes later).
  echo "-- write test (200MB) --"
  if /usr/bin/dd if=/dev/zero of=/a/.wtest bs=1048576 count=200 2>&1 | /usr/bin/tail -1 && /usr/bin/sync; then
    echo "write test OK"; /usr/bin/rm -f /a/.wtest
  else
    echo "WRITE TEST FAILED (UFS I/O error)"; /usr/bin/rm -f /a/.wtest
  fi
  mkdir -p /a/var/sadm/pkg /a/export
else
  zpool set failmode=continue rpool2 2>/dev/null || true
  zfs create -o mountpoint=legacy rpool2/ROOT
  zfs create -o mountpoint=/a rpool2/ROOT/tribblix
  zpool set bootfs=rpool2/ROOT/tribblix rpool2
  # Ensure /a is REALLY mounted on the target pool (auto-mount can silently fail if /a pre-exists).
  mkdir -p /a
  zfs mount rpool2/ROOT/tribblix 2>&1 || /usr/sbin/zfs mount rpool2/ROOT/tribblix 2>&1 || true
  echo "===== MOUNT CHECK (must show rpool2 on /a) ====="
  /usr/bin/df -h /a 2>&1
  /usr/bin/mount 2>&1 | /usr/bin/grep " /a " || echo "WARN: /a NOT mounted on zfs"
  mkdir -p /a/var/sadm/pkg /a/export
  zfs create -o mountpoint=/a/export rpool2/export 2>/dev/null || true
fi

# install-overlay/-pkg operate on ${ALTROOT} but read the zap repo CONFIG + catalogs from
# ${ALTROOT}/etc/zap and ${ALTROOT}/var/zap. An EMPTY /a has neither, so `get-version`/`resolve-alias`
# return nothing and every package is silently skipped (setup "finishes" in seconds, target stays 5M).
# Seed those from the live system first, then install core-tribblix + the minimal driver/kernel set.
mkdir -p /a/etc /a/var
cp -a /etc/zap /a/etc/zap 2>/dev/null || cp -r /etc/zap /a/etc/zap 2>/dev/null || true
mkdir -p /a/var/zap
cp -a /var/zap/. /a/var/zap/ 2>/dev/null || true
mkdir -p /a/var/sadm/pkg /a/var/sadm/overlays
# Copy overlay DEFINITIONS (.ovl/.pkgs) so install-overlay can find them, but DO NOT copy the
# `installed/` marker files: the live image already has installed/core-tribblix and installed/base-server,
# and install-overlay exits immediately (installs nothing) if ${ALTROOT}/var/sadm/overlays/installed/<ovl>
# exists. An empty /a must look "not yet installed".
cp -a /var/sadm/overlays/*.ovl /a/var/sadm/overlays/ 2>/dev/null || true
cp -a /var/sadm/overlays/*.pkgs /a/var/sadm/overlays/ 2>/dev/null || true
rm -rf /a/var/sadm/overlays/installed 2>/dev/null || true
mkdir -p /a/var/sadm/overlays/installed 2>/dev/null || true
# CRITICAL (from live_install.sh): point the package cache at the TARGET pool, not the live ramdisk.
# The live ramdisk has only ~12 MB free; downloading core-tribblix packages into /var/zap/cache would
# fill it instantly and fail. install-pkg -R /a reads cache_dir from the LIVE /etc/zap, so write it here.
mkdir -p /a/var/zap/cache
echo "/a/var/zap/cache" > /etc/zap/cache_dir
echo "cache_dir=$(cat /etc/zap/cache_dir)"
echo "== /a/etc/zap =="; ls /a/etc/zap 2>&1
echo "== /a/var/zap =="; ls /a/var/zap 2>&1
echo "== install-overlay availability (live) =="; ls -l /var/sadm/overlays/core-tribblix.* 2>&1

# pkgadd (inside install-overlay/-pkg) needs the target root to already have the standard directory
# skeleton, and creates device symlinks like /a/dev/dld and lock files like /a/var/run/*.lck. An empty
# /a has none of these, so the FIRST package fails at pkgadd and (silently) nothing is installed.
# Reproduce live_install.sh's "Adding extra directories" BEFORE installing any package.
cd /a
ln -s ./usr/bin . 2>/dev/null
mkdir -m 1777 tmp 2>/dev/null
mkdir -p system/contract system/object system/boot proc mnt dev devices/pseudo 2>/dev/null
mkdir -p dev/fd dev/rmt dev/swap dev/dsk dev/rdsk dev/net dev/ipnet 2>/dev/null
mkdir -p dev/sad dev/pts dev/term dev/vt dev/zcons 2>/dev/null
mkdir -p var/run var/sadm/install var/sadm/install/logs var/sadm/install/contents 2>/dev/null
chgrp -R sys dev devices mnt 2>/dev/null
chmod 555 system system/* proc 2>/dev/null
chmod 1777 tmp 2>/dev/null
echo "== /a skeleton =="; ls -ld /a/dev /a/var/run /a/var/sadm/install 2>&1

echo "== installing core-tribblix ==" 
{
echo "===== /a MOUNT STATE BEFORE INSTALL ====="
/usr/sbin/zfs list 2>&1
/usr/bin/df -h /a 2>&1
/usr/bin/mount 2>&1 | /usr/bin/grep -i " /a " 
echo "ls /a:"; /usr/bin/ls -la /a 2>&1 | /usr/bin/head
echo "===== install-overlay core-tribblix ====="
/usr/lib/zap/install-overlay -R /a core-tribblix 2>&1
echo "core-tribblix rc=$?"
echo "== packages after core =="; /usr/bin/ls /a/var/sadm/pkg 2>/dev/null | /usr/bin/wc -l
echo "===== install-pkg extras ====="
/usr/lib/zap/install-pkg -R /a %(extras)s 2>&1
echo "extras rc=$?"
# ===== FileOS: remove general-distro baggage we do not need =====
# FileOS is a tiny appliance: it boots, runs easyvm-agent, and edits filesystems (mkfs/mount/zpool/zfs).
# It does NOT need a package manager, ssh, Kerberos/GSS/SASL, zones, resource pools, TPM/fcoe, or
# localisation/console-fonts. Remove those packages AFTER core-tribblix pulled them in (so the
# dependency graph is satisfied at install time, then pruned). Keep libc/net/zfs/boot/SMF kernel bits.
echo "===== FileOS trim (SAFE: no delpkg — file-level only) ====="
# NOTE: `zap delpkg` removed packages that libfmevent/svc.startd transitively needed, dropping the box
# into "System Maintenance Mode" (no console login → agent can't connect). So we do NOT uninstall
# packages here. Instead we only delete pure DATA files that no boot/MKF S path touches, and drop the
# package manager + add-on dirs at the end (see boot section). Package-level pruning is left to the
# deterministic /kernel/drv + /opt cuts done after the boot archive step.
echo "core-tribblix stays installed (dependency-safe); removing only data bloat now"
echo "== /a size after install =="; /usr/bin/du -sh /a 2>/dev/null
echo "== /a top dirs =="; /usr/bin/du -sh /a/* 2>/dev/null | /usr/bin/sort -h | /usr/bin/tail -15
echo "== zap cache size (downloaded .zap, bloat) =="; /usr/bin/du -sh /a/var/zap/cache 2>/dev/null
# Remove the downloaded package cache: those .zap files are already-compressed blobs sitting on the
# target, pure bloat (the installed files are already unpacked under /a). live_install keeps cache off
# the target; we redirected cache_dir to /a only to avoid filling the 12 MB live ramdisk.
/usr/bin/rm -rf /a/var/zap/cache/* 2>/dev/null || true
echo "== /a size after cache clean =="; /usr/bin/du -sh /a 2>/dev/null
echo "===== /a MOUNT STATE AFTER INSTALL ====="
/usr/sbin/zfs list -o name,used,refer,mountpoint 2>&1
/usr/bin/df -h /a 2>&1
echo "===== SLIM: remove bytes no fs/mount/edit operation can touch (man/locale/docs) ====="
# The appliance runs the agent + native fs tools (mkfs/mount/zpool/zfs/fsck). Localised manuals,
# locale message catalogs, X11/docs/fonts and debug/include trees are dead weight — Tribblix does not
# go through easyfsmod.slim (that is for the LSB distros), so trim the same categories here explicitly.
# MEASURED on this image: usr/share/man ~31M, usr/share/locale ~8M, usr/lib/locale ~5.6M.
for p in /a/usr/share/man /a/usr/share/locale /a/usr/lib/locale /a/usr/share/doc \
         /a/usr/share/info /a/usr/share/X11 /a/usr/share/icons /a/usr/share/fonts \
         /a/usr/share/help /a/usr/share/gtk-doc /a/usr/share/examples /a/usr/share/lib/help \
         /a/usr/include /a/usr/lib/debug ; do
  [ -e "$p" ] && { echo "slim rm $p"; /usr/bin/du -sh "$p" 2>/dev/null; /usr/bin/rm -rf "$p"; }
done
echo "== /a size after slim =="; /usr/bin/du -sh /a 2>/dev/null
echo "-- /a top after slim --"; /usr/bin/du -s /a/* 2>/dev/null | /usr/bin/sort -n | /usr/bin/tail -12
# ZERO-FILL the freed blocks: UFS keeps deleted file bytes in the raw image (zstd then must compress
# them). Writing a zero file over ALL free space turns those blocks into zeros, so the outer zstd of
# the raw image compresses them to nothing. Then remove the filler (its blocks stay zero).
echo "== zero-fill free space (so deleted bytes become 0, compressible) =="
/usr/bin/dd if=/dev/zero of=/a/.zerofill bs=1048576 2>&1 | /usr/bin/tail -1 || true
/usr/bin/sync
/usr/bin/rm -f /a/.zerofill
/usr/bin/sync
echo "== /a after zero-fill =="; /usr/bin/df -h /a 2>/dev/null
} > /tmp/inst.log 2>&1
/usr/bin/wget -q -O /dev/null --post-file=/tmp/inst.log "http://10.0.2.2:%(hp)d/diag-install" 2>/dev/null || true
/usr/bin/cat /tmp/inst.log
echo "== /a size =="; du -sh /a 2>/dev/null

# extra dirs the boot needs (mirror live_install)
cd /a
ln -s ./usr/bin . 2>/dev/null
mkdir -m 1777 tmp 2>/dev/null
mkdir -p system/contract system/object system/boot proc mnt dev devices/pseudo 2>/dev/null
mkdir -p dev/fd dev/rmt dev/swap dev/dsk dev/rdsk dev/net dev/ipnet dev/pts dev/term 2>/dev/null
chgrp -R sys dev devices mnt 2>/dev/null
chmod 555 system system/* proc 2>/dev/null

# SMF seed repo (so first boot configures services)
mkdir -p /a/etc/svc
/usr/bin/rm -f /a/etc/svc/repository.db
cp -p /lib/svc/seed/global.db /a/etc/svc/repository.db 2>/dev/null || true

# agent binary + SMF manifest
mkdir -p /a/opt/easyfsmod/bin /a/var/log /a/lib/svc/manifest/site
/usr/bin/curl -fsSL http://10.0.2.2:%(hp)d/easyvm-agent -o /a/opt/easyfsmod/bin/easyvm-agent || /usr/bin/wget http://10.0.2.2:%(hp)d/easyvm-agent -O /a/opt/easyfsmod/bin/easyvm-agent
chmod 755 /a/opt/easyfsmod/bin/easyvm-agent
cat > /a/opt/easyfsmod/bin/agent-up.sh <<'SH'
#!/sbin/sh
# MEASURED: the installed Tribblix runs NWAM which leaves vioif0 addressless. Disable NWAM, enable the
# classic network/physical:default, then ipadm applies a STATIC 10.0.2.15/24 (qemu user-net). Only then
# does the agent's -connect 10.0.2.2 work. Idempotent.
/usr/sbin/svcadm disable -s network/physical:nwam 2>/dev/null || true
/usr/sbin/svcadm enable -s network/physical:default 2>/dev/null || true
/sbin/ipadm create-if vioif0 2>/dev/null || true
/sbin/ipadm create-addr -T static -a 10.0.2.15/24 vioif0/v4 2>/dev/null || true
/sbin/route add default 10.0.2.2 2>/dev/null || true
exec /opt/easyfsmod/bin/easyvm-agent -connect 10.0.2.2:%(ap)d
SH
chmod 755 /a/opt/easyfsmod/bin/agent-up.sh
cat > /a/lib/svc/manifest/site/easyvm-agent.xml <<'XML'
<?xml version="1.0"?>
<!DOCTYPE service_bundle SYSTEM "/usr/share/lib/xml/dtd/service_bundle.dtd.1">
<service_bundle type="manifest" name="easyvm-agent">
  <service name="site/easyvm-agent" type="service" version="1">
    <create_default_instance enabled="true"/>
    <single_instance/>
    <dependency name="network" grouping="optional_all" restart_on="none" type="service">
      <service_fmri value="svc:/network/physical:default"/>
    </dependency>
    <exec_method type="method" name="start" exec="/opt/easyfsmod/bin/agent-up.sh" timeout_seconds="180">
      <method_context><method_credential user="root"/></method_context>
    </exec_method>
    <exec_method type="method" name="stop" exec=":kill" timeout_seconds="60"/>
    <property_group name="restarter" type="framework">
      <propval name="duration" type="astring" value="contract"/>
    </property_group>
  </service>
</service_bundle>
XML

# persistent network: NWAM off, classic default on, static 10.0.2.15 (ipadm persists in ipadm.conf)
rm -f /a/etc/hostname.vioif0 2>/dev/null || true
echo 10.0.2.2 > /a/etc/defaultrouter 2>/dev/null || true
ln -sf /dev/null /a/etc/svc/profile/site/sc_nwam.xml 2>/dev/null || true

# configure devices + boot loader
# core-tribblix alone does NOT bring the device-enumeration config that the kernel needs at boot:
# /etc/name_to_major (and driver_aliases / minor_perm / driver_classes) are produced by the base
# system / devfsadm. Without /etc/name_to_major the kernel PANICS on boot:
#   read_binding_file: /etc/name_to_major file not found
# Seed them from the live system (live_install.sh effectively does this via its full cpio copy).
for f in name_to_major driver_aliases minor_perm driver_classes path_to_inst mach dacf.conf \
         system name_to_sysnum vfstab inittab; do
  if [ -e "/a/etc/$f" ]; then :; elif [ -e "/etc/$f" ]; then cp -p "/etc/$f" "/a/etc/$f" 2>/dev/null && echo "seeded /a/etc/$f"; fi
done
# devfsadm in the target regenerates device nodes + confirms name_to_major; run it if present, else
# at least verify the file the kernel needs exists.
if [ -x /a/usr/sbin/devfsadm ]; then /a/usr/sbin/devfsadm -r /a 2>&1 | tail -3; else echo "no devfsadm in target (ok)"; fi
echo "name_to_major present:"; ls -l /a/etc/name_to_major 2>&1
# NOTE: we intentionally do NOT `touch /a/reconfigure`. Reconfigure forces a full boot-archive rebuild
# + an immediate reboot on first boot ("Reboot required"), which stalls a single-boot verification. The
# boot archive was already built correctly by `bootadm update-archive -R /a` below, and devfsadm runs
# at every boot anyway, so the device config is complete without it.
/usr/bin/rm -f /a/etc/svc/profile/generic.xml
ln -s generic_limited_net.xml /a/etc/svc/profile/generic.xml 2>/dev/null || true
mkdir -p /a/boot
if [ "%(use_ufs)s" = "1" ]; then
  # ---- UFS root: menu, vfstab, boot loader (MBR gptzfsboot), bootpath, boot archive ----
  /usr/bin/cat > /a/boot/menu.lst <<EOF
title FileOS Tribblix
EOF
  # root in vfstab (s0=root ufs); no separate swap slice (appliance doesn't need swap)
  /usr/bin/printf '/dev/dsk/%%ss0\t/dev/rdsk/%%ss0\t/\tufs\t1\tno\tlogging\n' "$TARGET" "$TARGET" > /a/etc/vfstab
  # UFS boot MUST record the root device path (no ZFS bootfs property to lean on).
  BOOTDEV=$(/usr/bin/ls -l /dev/dsk/${TARGET}s0 | /usr/bin/awk '{print $NF}' | /usr/bin/sed 's:../../devices::')
  echo "bootpath=$BOOTDEV"
  /usr/bin/grep -v '^setprop bootpath' /a/boot/solaris/bootenv.rc > /tmp/be.rc 2>/dev/null || true
  /usr/bin/cp /tmp/be.rc /a/boot/solaris/bootenv.rc 2>/dev/null || true
  echo "setprop bootpath '$BOOTDEV'" >> /a/boot/solaris/bootenv.rc
  # build boot archive from the UFS root, then write the BIOS boot loader (pmbr + gptzfsboot)
  mkdir -p /a/platform/i86pc/amd64 2>/dev/null || true
  # ===== FileOS: drop /opt (no add-on software) and stray package/zone dirs =====
  /usr/bin/rm -rf /a/export/home /a/usr/share/zap 2>/dev/null || true
  # NOTE: do NOT rm -rf /a/opt — /a/opt/easyfsmod/bin holds the agent binary/manifest.
  # ===== FileOS: note on libfmevent =====
  # svc.startd logs "libfmevent.so.1 missing" but STILL reaches multiuser (the 96.9 MiB image boots and
  # the agent connects fine despite this warning). libfmevent is not in the live tree nor any core pkg,
  # so there is nothing to seed here; the warning is cosmetic. (Removing packages that provide it drops
  # the box into maintenance mode — that is why we no longer delpkg.)
  /sbin/bootadm update-archive -R /a 2>&1 | tail -8
  echo "boot_archive:"; /usr/bin/ls -l /a/platform/i86pc/amd64/boot_archive 2>&1
  echo "== installboot (MBR + gptzfsboot on %(tdev)s) ==" 
  /usr/sbin/installboot -f -m /boot/pmbr /boot/gptzfsboot /dev/rdsk/${TARGET}s0 2>&1 | tail -5
  /usr/bin/sync
  # ===== FileOS: drop the package manager + its database from the finished image =====
  # FileOS never installs/updates packages at runtime; zap + /var/sadm + its cache + the ${ALTROOT}-
  # relative pkg metadata are pure general-distro baggage. Removing them (after installboot, so the
  # bootloader is already in place) shaves real bytes and matches "tiny appliance, no package manager".
  echo "== FileOS: remove package manager + pkg db =="
  /usr/bin/rm -rf /a/usr/lib/zap /a/usr/bin/zap /a/usr/bin/zonestat 2>/dev/null || true
  /usr/bin/rm -rf /a/var/sadm /a/var/zap /a/etc/zap 2>/dev/null || true
  /usr/bin/rm -rf /a/usr/share/zap /a/opt 2>/dev/null || true
  /usr/bin/du -sh /a 2>/dev/null
else
  /usr/bin/cat > /a/boot/menu.lst <<EOF
title FileOS Tribblix
bootfs rpool2/ROOT/tribblix
EOF
  # CRITICAL: build the boot archive inside the target root. Without /a/platform/i86pc/amd64/boot_archive
  # the kernel boots to the loader "ok" prompt and dies with "No rootfs module provided, aborting".
  /sbin/bootadm install-bootloader -f -M -P rpool2 2>&1 | tail -5
  mkdir -p /a/platform/i86pc/amd64 2>/dev/null || true
  /sbin/bootadm update-archive -R /a 2>&1 | tail -8
  echo "boot_archive:"; /usr/bin/ls -l /a/platform/i86pc/amd64/boot_archive 2>&1
  # remount target fs the way live_install does for next boot
  /usr/sbin/zfs set canmount=noauto rpool2/ROOT/tribblix 2>/dev/null || true
  /usr/sbin/zfs set mountpoint=/ rpool2/ROOT/tribblix 2>/dev/null || true
fi
# ---- report the resulting disk's boot layout so we can diagnose "disk won't boot" host-side ----
{
echo "===== TARGET BOOT DIAG (UFS=%(use_ufs)s) ====="
echo "-- df /a --"; /usr/bin/df -h /a 2>&1
echo "-- /a/sbin/init present? --"; /usr/bin/ls -l /a/sbin/init /a/sbin 2>&1
echo "-- /a top dirs (no sort -h) --"; /usr/bin/du -s /a/* 2>/dev/null | /usr/bin/sort -n | /usr/bin/tail -20
echo "-- prtvtoc target --"; /usr/sbin/prtvtoc /dev/rdsk/${TARGET}s2 2>&1 | /usr/bin/head -30
echo "-- /a/etc/vfstab --"; /usr/bin/cat /a/etc/vfstab 2>&1
echo "-- /a/boot listing --"; /usr/bin/ls -la /a/boot 2>&1
echo "-- /boot/loader & gptzfsboot exist? --"; /usr/bin/ls -l /a/boot/loader /a/boot/gptzfsboot /a/boot/pmbr 2>&1
if [ "%(use_ufs)s" != "1" ]; then
  echo "-- zfs space --"; /usr/sbin/zfs list -o name,used,avail,refer,compressratio rpool2 rpool2/ROOT rpool2/ROOT/tribblix 2>&1
  echo "-- zpool status --"; /usr/sbin/zpool status rpool2 2>&1
  echo "-- zfs send of live data --"; /usr/sbin/zfs snapshot -r rpool2@pack 2>&1; /usr/sbin/zfs send -R -c rpool2@pack 2>/dev/null | /usr/bin/wc -c
fi
echo "-- sum of file sizes (logical) under /a --"
/usr/bin/find /a -type f 2>/dev/null | /usr/bin/xargs /usr/bin/ls -l 2>/dev/null | /usr/bin/awk '{s+=$5} END{print s}'
echo "-- /a/usr subdirs --"; /usr/bin/du -s /a/usr/* 2>/dev/null | /usr/bin/sort -n | /usr/bin/tail -12
echo "-- /a/usr/share subdirs --"; /usr/bin/du -s /a/usr/share/* 2>/dev/null | /usr/bin/sort -n | /usr/bin/tail -12
echo "-- /a/usr/lib subdirs --"; /usr/bin/du -s /a/usr/lib/* 2>/dev/null | /usr/bin/sort -n | /usr/bin/tail -12
echo "-- /a/lib subdirs --"; /usr/bin/du -s /a/lib/* 2>/dev/null | /usr/bin/sort -n | /usr/bin/tail -10
echo "===== END ====="
} > /tmp/bootdiag.txt 2>&1
/usr/bin/wget -q -O /dev/null --post-file=/tmp/bootdiag.txt "http://10.0.2.2:%(hp)d/diag-boot" 2>/dev/null || true
/usr/bin/cat /tmp/bootdiag.txt
sync
echo BOOTSTRAP_DONE
""" % {"extras": extras, "hp": http_port, "ap": agent_port, "tdev": tdev,
       "srcflag": ("-s %s " % src) if src else "",
       "use_ufs": ("1" if os.environ.get("EASYFSMOD_TRIBBLIX_UFS", "1") == "1" else "0")}


class _QMP:
    """Minimal QMP client for runtime USB hotplug (attach a target disk after the worker booted, so the
    worker's root stays on its own virtio disk and init does not crash-loop)."""
    def __init__(self, path: pathlib.Path):
        import json, socket as _socket, time as _t
        self._json = json
        for _ in range(120):
            if path.exists():
                try:
                    self.s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
                    self.s.connect(str(path)); break
                except OSError:
                    pass
            _t.sleep(0.5)
        else:
            raise SystemExit("tribblix: qmp socket never appeared")
        self.f = self.s.makefile("rwb")
        self._json.loads(self.f.readline())          # greeting
        self.send({"execute": "qmp_capabilities"})

    def send(self, obj):
        self.f.write((self._json.dumps(obj) + "\n").encode()); self.f.flush()
        while True:
            line = self.f.readline()
            if not line:
                raise RuntimeError("qmp closed")
            msg = self._json.loads(line)
            if "event" in msg and "return" not in msg and "error" not in msg:
                continue
            if "error" in msg:
                raise RuntimeError("qmp: %s" % msg["error"])
            return msg.get("return")

    def cmd(self, execute, **args):
        return self.send({"execute": execute, "arguments": args} if args else {"execute": execute})

    def hotplug_usb_storage(self, path, node="hpt", dev="usb-hpt"):
        self.cmd("blockdev-add", **{"driver": "file", "node-name": node, "filename": str(path)})
        self.cmd("device_add", **{"driver": "usb-storage", "bus": "xhci.0", "drive": node, "id": dev})
        return dev


def build_minimal(work: pathlib.Path) -> pathlib.Path:
    """Bootstrap a minimal Tribblix onto a fresh disk using the published Tribblix disk as the worker.
    Requires EASYFSMOD_TRIBBLIX_WORKER (path to a bootable Tribblix raw)."""
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    worker = os.environ.get("EASYFSMOD_TRIBBLIX_WORKER")
    if not worker or not pathlib.Path(worker).exists():
        raise SystemExit("tribblix: set EASYFSMOD_TRIBBLIX_WORKER to a bootable Tribblix raw")
    agent = fetch(AGENT_URL, work / "easyvm-agent")
    http_port = _free_port()
    httpdir = work / "http"; httpdir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent, httpdir / "easyvm-agent")
    _serve_http(httpdir, http_port)
    (httpdir / "boot.sh").write_text(_minimal_bootstrap_script(AGENT_PORT, http_port, ""))
    (httpdir / "boot.sh").chmod(0o644)
    target = work / "tribblix-min.raw"
    if not target.exists():
        subprocess.run(["truncate", "-s", os.environ.get("TRIBBLIX_DISK_GIB", "1") + "G", str(target)], check=True)

    # Drive the WORKER over its serial console (sendkey) — proven to reach a root shell on this disk.
    # No dependency on the worker's baked-agent protocol (which differs in op support). QMP is used only
    # to hot-plug the target disk. This mirrors the ISO-driven approach that already works.
    _accel = os.environ.get("EASYFSMOD_ACCEL", "kvm")
    say("booting worker alone (serial console + QMP) ...")
    proc, con, logw = _qemu(work, None, None, boot_from_disk=False, accel=_accel,
                            cpu=os.environ.get("EASYFSMOD_CPU", "host"), worker=worker)
    try:
        say("waiting for worker login prompt (~110s) ...")
        con.pump(115)
        con.dbgshot(work, "w1_boot")
        # login root / tribblix
        for _ in range(4):
            con.keys("\r"); con.pump(1)
        con.keys("root\r"); con.pump(3)
        con.keys("tribblix\r"); con.pump(6)
        con.dbgshot(work, "w2_login")
        # hot-add the target as usb-storage on the UHCI bus via QMP
        say("hot-adding target via HMP monitor (usb-bus.0) ...")
        con._mon("drive_add 0 if=none,file=%s,format=raw,id=hpt" % str(target), wait=0.5)
        con._mon("device_add usb-storage,bus=usb-bus.0,drive=hpt,id=usb-hpt", wait=0.5)
        import time as _t; _t.sleep(4)
        # MEASURED (local KVM): the installed Tribblix runs NWAM which leaves vioif0 addressless. Disable
        # NWAM, enable classic network/physical:default, then EXPLICITLY create the static address (do NOT
        # rely on any persisted ipadm.conf — the pulled worker disk may not carry it). Order matters:
        # create-if/add-addr only work once NWAM has released vioif0.
        # Disable NWAM (async, it can block), then bring vioif0 up with a static address explicitly.
        # Use ifconfig (works once NWAM released the interface) + ipadm; verify with show-addr. Generous
        # per-command wait so a blocking svcadm never swallows the next keystrokes.
        netsetup = [
            ("svcadm disable network/physical:nwam", 8),
            ("ifconfig vioif0 plumb 2>&1 || true", 3),
            ("ifconfig vioif0 10.0.2.15 netmask 255.255.255.0 up 2>&1 || true", 3),
            ("ipadm create-if vioif0 2>&1 || true", 3),
            ("ipadm create-addr -T static -a 10.0.2.15/24 vioif0/v4 2>&1 || true", 3),
            ("route add default 10.0.2.2 2>&1 || true", 3),
            ("ipadm show-addr vioif0/v4", 3),
            ("ping -c1 10.0.2.2", 3),
        ]
        for line, w in netsetup:
            con.keys(line + "\r"); con.pump(w)
        con.dbgshot(work, "w2b_net")
        # find the new disk in the guest via sendkey, and run the bootstrap script (served over HTTP).
        # The hot-added USB disk shows as a new cXtYdZ; pick the one not backing rpool.
        find = ("cd /tmp; rm -f boot.sh; wget http://10.0.2.2:%d/boot.sh; "
                "ROOT=$(zpool status -P rpool | awk '/c[0-9]+t[0-9]+d[0-9]+/{print $1}' | head -1); "
                "echo ROOT=$ROOT; "
                "for s in /dev/dsk/c*t*d*s2; do echo DISK $s; done\r" % http_port)
        con.keys(find); con.pump(6)
        con.dbgshot(work, "w3_disks")
        # We still need the target device name for the script; pass it via env discovery INSIDE boot.sh
        # (boot.sh already normalises; here we just run it, it self-detects the non-root disk).
        con.keys("sh /tmp/boot.sh\r")
        say("running bootstrap in worker (install core+drivers+agent) ...")
        # capture live screenshots every ~120s so a failure inside boot.sh is visible, and stop early
        # once the target pool appears (target.raw grows) instead of blind-waiting 1700s.
        import subprocess as _sp
        for _i in range(14):   # up to ~28 min
            con.pump(120)
            con.dbgshot(work, "w4_boot_%02d" % _i)
            used = _sp.run(["du", "-sm", str(target)], capture_output=True, text=True).stdout.split()[0]
            if int(used) > 100:
                say("target pool materialised (%s MiB) — install progressing" % used)
                break
            # if boot.sh finished (prompt back) but target still empty => failed; break after 3 shots
        con.dbgshot(work, "w4_installed")
    finally:
        logw.close()
        try: con.mon.close()
        except Exception: pass

    # ---- phase 3: boot the NEW minimal disk standalone, verify agent autostarts ----
    say("PHASE 3: boot lightweight disk alone, verify agent autostart")
    _accel = os.environ.get("EASYFSMOD_ACCEL", "kvm")
    from ..agent import ReverseAgentServer
    reverse = ReverseAgentServer(AGENT_PORT).start()
    proc, con, log3 = _qemu(work, None, target, boot_from_disk=True, accel=_accel,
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

    say("compressing minimal disk (NO dig-holes: ZFS disk) ...")
    packed = target.with_name(target.name + ".zst")
    subprocess.run(["zstd", "-T0", "-19", "-q", "-f", "-o", str(packed), str(target)], check=True)
    say("done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="tribblix.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--minimal", action="store_true",
                    help="install core-tribblix+drivers only (<100MiB) in the live ISO env (no base)")
    ap.add_argument("--bootstrap-worker", action="store_true",
                    help="(legacy) bootstrap minimal from a worker disk; needs EASYFSMOD_TRIBBLIX_WORKER")
    a = ap.parse_args()
    if a.bootstrap_worker:
        build_minimal(pathlib.Path(a.work))
    elif a.minimal:
        build_appliance(pathlib.Path(a.work), minimal=True)
    else:
        build_appliance(pathlib.Path(a.work))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
