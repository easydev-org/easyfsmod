"""easyfsmod — build an Oracle Solaris 11.4 appliance from the OFFICIAL text-installer ISO, in-repo.

Solaris, like illumos, has no way to write a bootable ZFS-root disk from Linux: the supported path is
to run the OFFICIAL installer. Unlike OmniOS (which ships a ready cloud image), Solaris only ships an
installer ISO, so this builder drives the TEXT installer unattended over the serial console, then boots
the freshly-installed disk and injects the agent over user-net HTTP.

    download sol-11_4_90_*-text-x86.iso  (or reuse $EASYFSMOD_SOLARIS_ISO)
    q35 + OVMF, install ISO + a blank target disk, -m 8192, serial console
    answer the text-installer wizard (keyboard/language/disk/GPT/identity/network/timezone/user)
    F2_Install -> wait "Installation Complete" -> F7_Halt
    boot the installed disk (firmware), user-net e1000
    wait for DHCP, wget the agent from 10.0.2.2, import the SMF service (backgrounded start method)
    wait for the agent's reverse dial to 10.0.2.2:47590 -> healthz
    power off, publish the disk as .raw.zst

WHY e1000, NOT virtio-net-pci: Solaris 11.4 ships a `vtionet` driver that does NOT attach to qemu's
virtio-net-pci (measured: `prtconf -D` shows `pci1af4,1` "driver not attached" for both the legacy
0x1000 and the modern 0x1041 IDs; `dladm show-phys` is empty, no network, the reverse agent can never
dial out). `e1000` attaches natively as `e1000g0/g1` and DHCPs via the installer's persisted `net0`.

WHY the SMF service uses backgrounded start/stop scripts, NOT `duration=contract`: on Solaris 11.4 a
manifest `startd/duration=contract` does NOT exempt a foreground long-running method from
`timeout_seconds` — after 60s the method is killed and the service drops to maintenance. So the start
method backgrounds the agent and exits 0 (oneshot), and the stop method pkills it.

The disk installed on VIRTIO-SCSI (ZFS pool recorded as `disk@t0,0`). It still boots from the launcher's
VIRTIO-BLK (`blkdev@0`): Solaris prints "Root pool physical path changed ... forcing reconfiguration"
and mounts fine. Both attach; only virtio-NET is the problem.
"""
from __future__ import annotations

import os
import pathlib
import socket
import subprocess
import time

VERSION = os.environ.get("SOLARIS_VERSION", "11.4.90.212.0")
ISO_NAME = os.environ.get("SOLARIS_ISO_NAME", "sol-11_4_90_212_0-text-x86.iso")
# The SRU90 text ISO, mirrored (no Oracle login) by anyvm-org/solaris-download.
ISO_URL = os.environ.get(
    "SOLARIS_ISO_URL",
    "https://github.com/anyvm-org/solaris-download/releases/download/v0.0.6/" + ISO_NAME)
AGENT_URL = os.environ.get(
    "AGENT_URL",
    "https://github.com/easydev-org/easyvm-agent/releases/latest/download/easyvm-agent-solaris-amd64")
AGENT_PORT = 47590
AGENT_INSTALL = "/opt/easyfsmod/bin/easyvm-agent"
ROOT_PASSWORD = os.environ.get("EASYVM_PASSWORD", "vmpass1")
HOSTNAME = "solaris"

# Text-installer keys. qemu 10.2's `send-key ret` lands as the literal `^[[250z` on Solaris's bash
# `read` main menu; `input-send-event` with a `ret` qcode submits correctly. curses screens take F2.
KEY_DELAY = float(os.environ.get("SOLARIS_KEY_DELAY", "0.14"))


def say(msg: str) -> None:
    print("solaris: %s" % msg, flush=True)


def fetch(url: str, dest: pathlib.Path) -> pathlib.Path:
    if dest.exists() and dest.stat().st_size > 0:
        say("%s already present (%d MiB)" % (dest.name, dest.stat().st_size >> 20))
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    say("fetch %s" % url)
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "easyfsmod"})
    with urllib.request.urlopen(req, timeout=3600) as r, open(part, "wb") as f:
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
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ---------------------------------------------------------------- guest-side config scripts

def _setup_script(agent_http_url: str) -> str:
    """Runs INSIDE the installed guest over the console (curl'd from the host and `sh`'d). It is kept
    line-for-line identical to the hand-validated appliance setup:
      - install the agent to /opt/easyfsmod/bin
      - SMF site/easyvm-agent with BACKGROUNDED start/stop scripts (Solaris-safe; see module docstring)
      - leave DHCP to the installer's persisted net0
    """
    return r'''#!/bin/sh
set -x
mkdir -p /opt/easyfsmod/bin
/usr/bin/curl -s -o /tmp/agent.bin {agent_url}
cp /tmp/agent.bin /opt/easyfsmod/bin/easyvm-agent
chmod 755 /opt/easyfsmod/bin/easyvm-agent

cat > /opt/easyfsmod/bin/start-agent.sh <<'EOS'
#!/bin/sh
/usr/bin/pkill -f 'easyvm-agent -connect' 2>/dev/null
/opt/easyfsmod/bin/easyvm-agent -connect 10.0.2.2:{port} >/var/log/easyvm-agent.log 2>&1 &
exit 0
EOS
chmod 755 /opt/easyfsmod/bin/start-agent.sh

cat > /opt/easyfsmod/bin/stop-agent.sh <<'EOS'
#!/bin/sh
/usr/bin/pkill -f 'easyvm-agent -connect' 2>/dev/null
exit 0
EOS
chmod 755 /opt/easyfsmod/bin/stop-agent.sh

cat > /opt/easyfsmod/easyvm-agent.xml <<'EOF'
<?xml version="1.0"?>
<!DOCTYPE service_bundle SYSTEM "/usr/share/lib/xml/dtd/service_bundle.dtd.1">
<service_bundle type="manifest" name="easyvm-agent">
  <service name="site/easyvm-agent" type="service" version="1">
    <create_default_instance enabled="true"/>
    <single_instance/>
    <dependency name="network" grouping="require_all" restart_on="error" type="service">
      <service_fmri value="svc:/milestone/network:default"/>
    </dependency>
    <exec_method type="method" name="start" exec="/opt/easyfsmod/bin/start-agent.sh" timeout_seconds="60"/>
    <exec_method type="method" name="stop" exec="/opt/easyfsmod/bin/stop-agent.sh" timeout_seconds="30"/>
  </service>
</service_bundle>
EOF

/usr/sbin/svccfg delete -f site/easyvm-agent 2>/dev/null
/usr/sbin/svccfg import /opt/easyfsmod/easyvm-agent.xml
/usr/sbin/svcadm enable site/easyvm-agent
sleep 3
/usr/bin/svcs -p site/easyvm-agent
echo CONFIG-DONE
'''.format(agent_url=agent_http_url, port=AGENT_PORT)


# ---------------------------------------------------------------- QMP console driver

class _QMP:
    def __init__(self, path: pathlib.Path):
        self.f = None
        for _ in range(120):
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(str(path))
                s.settimeout(30)
                self.f = s.makefile("rwb")
                self._raw({"execute": "qmp_capabilities"})
                return
            except OSError:
                time.sleep(1)
        raise SystemExit("solaris: qmp socket never came up: %s" % path)

    def _raw(self, msg: dict):
        import json
        self.f.write((json.dumps(msg) + "\n").encode())
        self.f.flush()
        while True:
            line = self.f.readline()
            if not line:
                return None
            d = json.loads(line)
            if "return" in d or "error" in d:
                return d

    def cmd(self, name: str, args: dict | None = None):
        m = {"execute": name}
        if args:
            m["arguments"] = args
        return self._raw(m)

    def screendump(self, path: pathlib.Path):
        self.cmd("screendump", {"filename": str(path)})

    def curses_visible(self, tmp: pathlib.Path) -> bool:
        """True when a curses (installer wizard) screen is painted, i.e. the VGA frame has a
        substantial amount of saturated color (the teal/blue title bars + borders). The plain
        black boot menu / BIOS has none. Used to wait for the keyboard screen before sending keys."""
        try:
            self.screendump(tmp)
        except Exception:  # noqa: BLE001
            return False
        time.sleep(0.3)
        try:
            data = tmp.read_bytes()
        except OSError:
            return False
        # minimal PPM (P6) parse
        try:
            if not data.startswith(b"P6"):
                return False
            parts = data.split(b"\n", 3)
            w, h = map(int, parts[1].split())
            pixels = parts[3]
        except Exception:  # noqa: BLE001
            return False
        colorful = 0
        total = w * h
        # sample every 64th pixel
        for i in range(0, total, 64):
            r = pixels[i * 3]; g = pixels[i * 3 + 1]; b = pixels[i * 3 + 2]
            mx = max(r, g, b); mn = min(r, g, b)
            if mx > 60 and (mx - mn) > 40:      # a saturated (non-gray) colored pixel
                colorful += 1
        return colorful > (total // 64) // 20

    # submit keys (bash read / curses): input-send-event with a ret qcode is what works on qemu 10.2.
    def key(self, qcode: str, hold: int = 80):
        self.cmd("input-send-event", {"events": [
            {"type": "key", "data": {"down": True, "key": {"type": "qcode", "data": qcode}}},
            {"type": "key", "data": {"down": False, "key": {"type": "qcode", "data": qcode}}},
        ]})

    def enter(self):
        """Submit at a bash `read` prompt. MEASURED: on qemu 10.2 the Linux KEY_ENTER *keycode* 28 is
        the only reliable submit at Solaris's plain-text menu (`send-key ret` -> literal `^[[225z`,
        `input-send-event ret` unreliable)."""
        self.cmd("send-key", {"keys": [{"type": "number", "data": 28}]})

    def typ(self, text: str):
        """Type ASCII text one character at a time over QMP (stable, no terminal escapes).

        Plain keys use their qcode; SHIFTED punctuation must be sent as a shift+qcode chord (a bare
        `semicolon` types `;`, not `:` — measured: that turned `http://10.0.2.2:80/...` into
        `http://10.0.2.2;80/...` and broke the curl)."""
        plain = {" ": "spc", "-": "minus", "/": "slash", ".": "dot", "=": "equal", ",": "comma",
                 "[": "bracket_left", "]": "bracket_right", "\\": "backslash", "`": "grave_accent",
                 "'": "apostrophe"}
        shifted = {":": "semicolon", "_": "minus", "&": "7", ">": "dot", "<": "comma",
                   "\"": "apostrophe", "?": "slash", "|": "backslash", "*": "8", "(": "9",
                   ")": "0", "^": "6", "@": "2", "!": "1", "#": "3", "$": "4", "%": "5",
                   "+": "equal", "~": "grave_accent"}
        for ch in text:
            if ch.isdigit() or ch.isalpha():
                self.cmd("send-key", {"keys": [{"type": "qcode", "data": ch.lower()}]})
            elif ch in shifted:
                self.cmd("send-key", {"keys": [
                    {"type": "qcode", "data": "shift"},
                    {"type": "qcode", "data": shifted[ch]}]})
            elif ch in plain:
                self.cmd("send-key", {"keys": [{"type": "qcode", "data": plain[ch]}]})
            time.sleep(KEY_DELAY)


def _install(work: pathlib.Path, iso: pathlib.Path, target: pathlib.Path) -> None:
    """Boot the install ISO + blank target and drive the text installer to 'Installation Complete'."""
    ovmf_code = os.environ.get("EASYFSMOD_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd")
    ovmf_vars_src = os.environ.get("EASYFSMOD_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd")
    import shutil
    v = work / "inst_vars.fd"
    if not v.exists():
        shutil.copy2(ovmf_vars_src, v)
    qmp = work / "inst_qmp.sock"
    serial = work / "install-console.log"
    for p in (qmp,):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    accel = os.environ.get("EASYFSMOD_ACCEL", "kvm")
    cmd = [
        "qemu-system-x86_64",
        "-machine", "q35,accel=%s,vmport=off" % accel,
        "-cpu", os.environ.get("EASYFSMOD_CPU", "Skylake-Client-v4"),
        "-smp", "4", "-m", "8192",
        "-drive", "if=pflash,format=raw,readonly=on,file=%s" % ovmf_code,
        "-drive", "if=pflash,format=raw,file=%s" % v,
        "-drive", "file=%s,media=cdrom,if=none,id=cd0" % iso,
        "-device", "ide-cd,drive=cd0,bootindex=0",
        # the installer writes the ZFS root to a virtio-scsi disk (c2t0d0)
        "-device", "virtio-scsi-pci,id=scsi0",
        "-drive", "file=%s,if=none,format=raw,id=tgt,cache=unsafe" % target,
        "-device", "scsi-hd,drive=tgt,bus=scsi0.0",
        # the text installer runs on VGA; keep a serial file for progress evidence
        "-display", "none", "-vga", "std",
        "-serial", "file:%s" % serial,
        "-no-reboot",
        "-qmp", "unix:%s,server=on,wait=off" % qmp,
        "-pidfile", str(work / "inst.pid"),
    ]
    say("$ qemu-system-x86_64 -machine q35 ... (text installer)")
    log = open(work / "inst-qemu.log", "wb")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    try:
        q = _QMP(qmp)
        # Wait for the serial to show the boot_archive finished (>1200 bytes is the hand-measured
        # mark), THEN a generous settle: the curses text installer paints on VGA only after the
        # kernel finishes probing devices, ~70-90s after power-on. Firing keys before the keyboard
        # screen is up loses the first `ret` and desyncs the whole wizard (measured: 6s settle drove
        # the menu into `^[[225z…vmpass1` garbage). 40s of settle past boot_archive lands safely.
        for _ in range(240):
            if proc.poll() is not None:
                raise SystemExit("solaris: install qemu exited early (%d)" % proc.returncode)
            try:
                if serial.exists() and serial.stat().st_size > 1200:
                    break
            except OSError:
                pass
            time.sleep(1)
        say("boot_archive loaded; waiting for the keyboard screen")
        # NOTE: the keyboard AND language prompts are PLAIN bash text menus (no color), so we cannot
        # detect them by "curses color". They appear ~70-90s after power-on. Wait a generous settle
        # past boot_archive, then answer keyboard (default 27) and language (default 3) with `ret`.
        # The FIRST colored (curses) screen is the Welcome screen, reached only after choosing `1`.
        scr = work / "inst-screen.ppm"
        time.sleep(float(os.environ.get("SOLARIS_INSTALL_SETTLE", "45")))
        say("keyboard + language defaults")
        q.key("ret"); time.sleep(8)      # keyboard default 27
        q.key("ret"); time.sleep(12)     # language default 3 -> main menu
        # bash main menu `[1]:` (plain text). MEASURED: neither `send-key ret` nor `input-send-event
        # ret` reliably submits here (they land as `^[[225z`/no-op); the Linux KEY_ENTER *keycode* 28
        # does. Type `1` then submit with keycode 28.
        q.key("backspace"); time.sleep(0.4)
        q.key("backspace"); time.sleep(0.4)
        q.typ("1"); time.sleep(0.8)
        q.enter(); time.sleep(8)
        # Verify we entered the wizard: the Welcome screen is curses (colored). If still plain, retry.
        ok = False
        for _ in range(6):
            if q.curses_visible(scr):
                ok = True
                break
            q.enter(); time.sleep(2)
            q.key("backspace"); time.sleep(0.3)
            q.typ("1"); time.sleep(0.8)
            q.enter(); time.sleep(8)
        if not ok:
            raise SystemExit("solaris: could not enter the installer wizard (still on plain menu)")
        say("installer wizard entered (Welcome screen)");
        # curses wizard F2 screens to reach Users:
        #   welcome->discovery->disks->gpt->identity->network->network-method(DHCP)->timezone->
        #   locale->territory->datetime->keyboard->users  == 13 F2 (network has an extra DHCP sub-screen).
        for i in range(13):
            if proc.poll() is not None:
                raise SystemExit("solaris: install qemu died during wizard (screen %d)" % i)
            q.key("f2"); time.sleep(4.5)
        # users: root password (x2)
        q.typ(ROOT_PASSWORD); q.key("tab"); time.sleep(0.5)
        q.typ(ROOT_PASSWORD); q.key("f2"); time.sleep(5)
        # support registration -> installation summary
        q.key("f2"); time.sleep(5)
        # summary -> F2_Install
        q.key("f2"); time.sleep(5)
        say("installer driving done; waiting for 'Installation Complete'")
        # watch the disk fill (~3.4 GiB) as the definitive completion signal
        deadline = time.time() + 2400
        last = -1
        stable = 0
        while time.time() < deadline:
            if proc.poll() is not None:
                raise SystemExit("solaris: install qemu exited before completion")
            try:
                du = int(subprocess.run(["du", "-m", str(target)], capture_output=True,
                                        text=True).stdout.split()[0])
            except Exception:  # noqa: BLE001
                du = 0
            if du != last:
                say("disk %d MiB" % du); last = du; stable = 0
            else:
                stable += 1
            if du >= 2900 and stable >= 5:
                say("installation complete (disk %d MiB)" % du)
                break
            time.sleep(10)
        else:
            raise SystemExit("solaris: installation did not complete in 2400s")
        # F7_Halt at the completion screen (the installer offers F7_Halt / F8_Reboot)
        q.key("f7"); time.sleep(8)
    finally:
        try:
            proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
        log.close()


def _inject_agent(work: pathlib.Path, disk: pathlib.Path) -> None:
    """Boot the installed disk, wait for DHCP, curl the agent, run the SMF setup, verify the reverse
    dial. Powers the guest off via the agent's shutdown."""
    agent_dir = work / "http"
    agent_dir.mkdir(parents=True, exist_ok=True)
    fetch(AGENT_URL, agent_dir / "easyvm-agent")
    # HTTP is on port 80 (the guest reaches 10.0.2.2:80 = host loopback). The reverse channel uses
    # AGENT_PORT (47590). They MUST be different ports; using 47590 for both collides.
    http_port = int(os.environ.get("SOLARIS_HTTP_PORT", "80"))
    (agent_dir / "setup.sh").write_text(_setup_script("http://10.0.2.2:%d/easyvm-agent" % http_port))

    import http.server
    import socketserver
    import threading
    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(agent_dir), **k)
        def log_message(self, *a):
            say("%s %s" % (self.command, self.path))
    try:
        httpd = socketserver.TCPServer(("127.0.0.1", http_port), Handler)
    except OSError as e:
        raise SystemExit("solaris: cannot bind 127.0.0.1:%d to serve the agent: %s" % (http_port, e))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    from ..agent import ReverseAgentServer
    reverse = ReverseAgentServer(AGENT_PORT).start()
    ovmf_code = os.environ.get("EASYFSMOD_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd")
    ovmf_vars_src = os.environ.get("EASYFSMOD_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd")
    import shutil
    v = work / "boot_vars.fd"
    if not v.exists():
        shutil.copy2(ovmf_vars_src, v)
    qmp = work / "boot_qmp.sock"
    try:
        qmp.unlink()
    except FileNotFoundError:
        pass
    accel = os.environ.get("EASYFSMOD_ACCEL", "kvm")
    cmd = [
        "qemu-system-x86_64",
        "-machine", "q35,accel=%s,vmport=off" % accel,
        "-cpu", os.environ.get("EASYFSMOD_CPU", "Skylake-Client-v4"),
        "-smp", "2", "-m", "4096",
        "-drive", "if=pflash,format=raw,readonly=on,file=%s" % ovmf_code,
        "-drive", "if=pflash,format=raw,file=%s" % v,
        "-drive", "file=%s,if=none,format=raw,id=appl" % disk,
        "-device", "virtio-blk-pci,drive=appl,bootindex=0",
        # e1000: Solaris vtionet does not attach virtio-net-pci (see module docstring)
        "-netdev", "user,id=n0",
        "-device", "e1000,netdev=n0",
        "-display", "none", "-vga", "std",
        "-serial", "file:%s" % (work / "boot-console.log"),
        "-no-reboot",
        "-qmp", "unix:%s,server=on,wait=off" % qmp,
        "-pidfile", str(work / "boot.pid"),
    ]
    say("$ qemu-system-x86_64 -machine q35 ... (boot installed disk, e1000)")
    log = open(work / "boot-qemu.log", "wb")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    try:
        if not reverse.healthz():
            # The Solaris console (login prompt) is on VGA, NOT the serial log (serial stops after
            # boot_archive; measured). So wait a fixed, generous settle for boot+login+, then log in
            # as root and run the fetched setup script. DHCP auto-plumbs on net0 before login.
            q = _QMP(qmp)
            say("waiting for Solaris boot + console login ...")
            time.sleep(float(os.environ.get("SOLARIS_BOOT_SETTLE", "120")))
            q.typ("root"); q.key("ret"); time.sleep(4)
            q.typ(ROOT_PASSWORD); q.key("ret"); time.sleep(4)
            q.typ("curl -s -o /tmp/setup.sh http://10.0.2.2:%d/setup.sh" % http_port)
            q.key("ret"); time.sleep(8)
            q.typ("sh /tmp/setup.sh"); q.key("ret"); time.sleep(20)
        deadline = time.time() + 300
        while time.time() < deadline:
            if proc.poll() is not None:
                raise SystemExit("solaris: boot qemu exited (%d)" % proc.returncode)
            if reverse.healthz():
                break
            time.sleep(5)
        else:
            tail = (work / "boot-console.log").read_text(errors="replace")[-3000:]
            raise SystemExit("solaris: agent never dialed in\n%s" % tail)
        say("SMF-HEALTH-OK: agent autostarts via SMF (v2 reverse connection)")
        try:
            st, out = reverse.agent().exec("svcs -p site/easyvm-agent; ipadm show-addr net0/v4", timeout=30)
            print("---- guest check (rc=%d) ----\n%s\n---- end ----" % (st, out), flush=True)
        except Exception as e:  # noqa: BLE001
            say("guest check skipped: %r" % e)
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
        httpd.shutdown()
        log.close()


def build_appliance(work: pathlib.Path) -> pathlib.Path:
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)

    # 1. the official text-installer ISO (reuse $EASYFSMOD_SOLARIS_ISO if present, else download)
    iso_env = os.environ.get("EASYFSMOD_SOLARIS_ISO")
    iso = pathlib.Path(iso_env) if iso_env else (work / ISO_NAME)
    if not (iso.exists() and iso.stat().st_size > 0):
        fetch(ISO_URL, iso)
    say("ISO: %s (%d MiB)" % (iso.name, iso.stat().st_size >> 20))

    # 2. a blank target disk, installed in place
    target = work / "solaris.raw"
    size = os.environ.get("SOLARIS_DISK_SIZE", "10G")
    if not target.exists():
        run(["qemu-img", "create", "-f", "raw", str(target), size], step="qemu-img create")

    # 3. run the text installer to 'Installation Complete'
    _install(work, iso, target)

    # 4. boot the installed disk, inject the agent + SMF service, prove the reverse channel
    _inject_agent(work, target)

    # 5. publish
    packed = target.with_name(target.name + ".zst")
    run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(target)], step="zstd")
    target.unlink(missing_ok=True)
    say("done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="solaris.py")
    ap.add_argument("work_pos", nargs="?", default=None,
                    help="the work directory (positional, like netbsd.py/freebsd.py)")
    ap.add_argument("--work", default=None,
                    help="the same directory, spelled out (default: EASYVM_WORK or /work)")
    a = ap.parse_args()
    work = pathlib.Path(a.work or a.work_pos or os.environ.get("EASYVM_WORK", "/work"))
    build_appliance(work)
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
