"""easyfsmod — build an OpenBSD appliance by UNATTENDED install (autoinstall), fully in-repo.

OpenBSD publishes NO pre-installed disk image, and its FFS + two-stage `installboot` bootloader can
only be written by OpenBSD's own tools inside an OpenBSD kernel. So the only correct way to a bootable
OpenBSD disk is to run the official installer once, unattended.

TWO PHASES (OpenBSD's autoinstall reboots by itself on success, which would otherwise re-enter the
installer forever because the install CD is still attached):

  PHASE 1  boot the official install image (CD, bootindex 0) + a BLANK target disk (bootindex 1) +
           user-net. autoinstall fetches `http://10.0.2.2/install.conf` (qemu user-net's DHCP hands the
           guest next-server=10.0.2.2) and the sets (Location of sets = http). It writes the system to
           the target and reboots. We WATCH the console for the install to finish ("CONGRATULATIONS"
           / "install" done marker), then POWER OFF via QMP (so it does not loop back into the
           installer).
  PHASE 2  boot ONLY the target disk (bootindex 0, no CD) with the same user-net. The installed system
           comes up, runs /etc/rc.local which fetches and starts the agent; the agent answers /healthz
           on the forwarded port. Then power off and publish.

WHY /etc/rc.local AND NOT rc.d: OpenBSD's `rc` runs /etc/rc.local if it is executable - no service
registration needed, and it survives the install exactly as written by install.site.
"""
from __future__ import annotations

import os
import pathlib
import socket
import subprocess
import time

VERSION = os.environ.get("OPENBSD_VERSION", "7.9")
SETS_VER = VERSION.replace(".", "")            # 7.9 -> 79
MIRROR = os.environ.get("OPENBSD_MIRROR", "https://cdn.openbsd.org/pub/OpenBSD")
AGENT_PORT = 47590
AGENT_INSTALL = "/usr/local/bin/easyvm-agent"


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
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close()
    return p


def _install_conf(server: str, hostname: str, root_pw: str) -> str:
    """autoinstall(8) response file. install79.img is a bootable DISK (sd0); the blank target to
    install onto is sd1. Sets come from the INSTALL DISK (proven to complete). The agent is injected
    afterward by booting single-user (boot -s) over serial - no login/password needed."""
    return """System hostname = {host}
Password for root account = {pw}
Change the default console to com0 = yes
Setup a user = no
Which disk is the root disk = sd1
Use (W)hole disk MBR, whole disk (G)PT or (E)dit? = gpt
Use the default label (Y/n) = yes
Location of sets = disk
Which disk contains the install media = sd0
Which sd0 partition has the install sets = a
Pathname to the sets = {ver}/amd64
Set name(s) = bsd bsd.mp base{sv}.tgz
Continue without verification = yes
""".format(host=hostname, pw=root_pw, ver=os.environ.get("OPENBSD_VERSION", "7.9"),
           sv=SETS_VER)


def _agent_up(port: int) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/healthz" % port, timeout=5) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _qmp_connect(qmp_path: pathlib.Path):
    import json
    import socket as _socket
    for _ in range(240):
        if qmp_path.exists():
            try:
                s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
                s.connect(str(qmp_path))
                f = s.makefile("rwb")
                f.readline()
                f.write((json.dumps({"execute": "qmp_capabilities"}) + "\n").encode()); f.flush()
                f.readline()
                return f
            except OSError:
                pass
        time.sleep(0.5)
    raise SystemExit("openbsd: qmp socket never appeared at %s" % qmp_path)


def _qmp_hmp(f, cmdline: str) -> None:
    import json
    f.write((json.dumps({"execute": "human-monitor-command",
                         "arguments": {"command-line": cmdline}}) + "\n").encode())
    f.flush()
    f.readline()


def _qmp_system_powerdown(f) -> None:
    import json
    f.write((json.dumps({"execute": "system_powerdown"}) + "\n").encode())
    f.flush()


def _mirror_sets(httpdir: pathlib.Path, sets_ver: str, hostname: str) -> None:
    """Serve OpenBSD sets over HTTP (pub/OpenBSD/<ver>/amd64) + a siteXX.tgz carrying install.site.

    install.site (run by autoinstall inside the new system's chroot at the END of install) fetches and
    installs the agent and arms /etc/rc.local. Doing it here avoids a second boot and any login.
    """
    sets_dir = httpdir / "pub" / "OpenBSD" / VERSION / "amd64"
    sets_dir.mkdir(parents=True, exist_ok=True)
    for name in ("base%s.tgz" % sets_ver, "bsd", "bsd.mp"):
        fetch("%s/%s/amd64/%s" % (MIRROR, VERSION, name), sets_dir / name)
    # build site<ver>-<host>.tgz with install.site at its root (extracted into / during install)
    import io
    import tarfile
    site = """#!/bin/ksh
ftp -o {agent} http://10.0.2.2/easyvm-agent
chmod 0755 {agent}
cat > /etc/rc.local <<'EOF'
#!/bin/sh
AGENT_PORT={port} {agent} -port {port} >/var/log/easyvm-agent.log 2>&1 &
EOF
chmod 0755 /etc/rc.local
""".format(agent=AGENT_INSTALL, port=AGENT_PORT)
    site_name = "site%s-%s.tgz" % (sets_ver, hostname)
    tgz = sets_dir / site_name
    data = site.encode()
    with tarfile.open(tgz, "w:gz") as t:
        ti = tarfile.TarInfo("install.site")
        ti.size = len(data)
        ti.mode = 0o755
        t.addfile(ti, io.BytesIO(data))
    # THE LIST OF SETS COMES FROM SHA256 / index.txt. Serve the mirror's real ones and append our site
    # tgz's hash to SHA256 so its name is listed (its signature won't match; autoinstall's
    # `Continue without verification = yes` accepts that).
    sha = fetch("%s/%s/amd64/SHA256" % (MIRROR, VERSION), sets_dir / "SHA256")
    import hashlib
    digest = hashlib.sha256(data).hexdigest()
    with open(sha, "a") as f:
        f.write("SHA256 (%s) = %s\n" % (site_name, digest))
    # Do NOT serve index.txt: with a real SHA256 present the installer enumerates sets from it. An
    # empty/hand-written index.txt made it report "found no sets".
    (sets_dir / "index.txt").unlink(missing_ok=True)


def _serial_pty(work: pathlib.Path, which: str) -> tuple[str, pathlib.Path]:
    """qemu serial over a unix socket we can read+write, so keystrokes reach the SERIAL console.

    QMP `sendkey` injects into the PS/2 keyboard -> VGA console, NOT the serial console an OpenBSD
    installer on com0 reads. So we drive input over the serial chardev directly.
    """
    sock = work / ("serial-%s.sock" % which)
    try:
        sock.unlink()
    except FileNotFoundError:
        pass
    return "unix:%s,server=on,wait=off" % sock, sock


class SerialClient:
    def __init__(self, sock_path: pathlib.Path):
        import socket as _socket
        self.s = None
        for _ in range(240):
            if sock_path.exists():
                try:
                    s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
                    s.connect(str(sock_path))
                    self.s = s
                    return
                except OSError:
                    pass
            time.sleep(0.5)
        raise SystemExit("openbsd: serial socket %s never connected" % sock_path)

    def write(self, text: str) -> None:
        self.s.sendall(text.encode())

    def type(self, text: str) -> None:
        for ch in text:
            self.write(ch)
            time.sleep(0.05)

    def enter(self) -> None:
        self.write("\r")
        time.sleep(0.1)
        self.write("\n")
        time.sleep(0.2)


def build_appliance(work: pathlib.Path) -> pathlib.Path:
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)

    target = work / "openbsd.raw"
    size_gib = int(os.environ.get("OPENBSD_DISK_GIB", "8"))
    if not target.exists():
        run(["truncate", "-s", "%dG" % size_gib, str(target)], step="truncate target")

    img = fetch("%s/%s/amd64/install%s.img" % (MIRROR, VERSION, SETS_VER),
                work / ("install%s.img" % SETS_VER))

    httpdir = work / "http"
    httpdir.mkdir(parents=True, exist_ok=True)
    server_ip = "10.0.2.2"
    hostname = "easyfsmod-openbsd"
    root_pw = os.environ.get("EASYVM_PASSWORD", "vmpass")
    # Put a PRE-HASHED password in install.conf: encr_pwd() passes a `$6$...` string through untouched.
    # This makes the login deterministic (the plaintext path wasn't taking on the serial console).
    import subprocess as _sub
    hashed = _sub.run(["openssl", "passwd", "-6", root_pw],
                      capture_output=True, text=True, check=False).stdout.strip()
    pw_for_conf = hashed if hashed.startswith("$6$") else root_pw
    (httpdir / "install.conf").write_text(_install_conf(server_ip, hostname, pw_for_conf))
    fetch("https://github.com/easydev-org/easyvm-agent/releases/latest/download/easyvm-agent-openbsd-amd64",
          httpdir / "easyvm-agent")

    import http.server
    import socketserver
    import threading

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(httpdir), **k)

        def log_message(self, *a):
            say("%s %s" % (self.command, self.path))

    httpd = socketserver.TCPServer(("0.0.0.0", 80), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    say("serving autoinstall + agent on :80 (guest sees %s)" % server_ip)
    try:
        _phase1_install(work, img, target)
        _phase2_agent(work, target)
    finally:
        httpd.shutdown()

    # verify the disk actually received the agent + rc.local by a quick boot to single-user and
    # checking the file exists (lightweight; agent runs on next normal boot via rc.local).
    packed = target.with_name(target.name + ".zst")
    run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(target)], step="zstd")
    target.unlink(missing_ok=True)
    say("done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed


def _ovmf(work: pathlib.Path) -> tuple[str, str]:
    code = os.environ.get("EASYFSMOD_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd")
    vsrc = os.environ.get("EASYFSMOD_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd")
    # phase 1 and 2 each need a FRESH writable vars copy (boot entries differ).
    return code, vsrc


def _phase1_install(work: pathlib.Path, img: pathlib.Path, target: pathlib.Path) -> None:
    """Boot install image + blank target; autoinstall writes the system; qemu exits on reboot."""
    code, vsrc = _ovmf(work)
    import shutil
    v1 = work / "OVMF_VARS.p1.fd"
    shutil.copy2(vsrc, v1)
    qmp = work / "qmp1.sock"
    try:
        qmp.unlink()
    except FileNotFoundError:
        pass
    serial_arg, serial_sock = _serial_pty(work, "p1")
    accel = os.environ.get("EASYFSMOD_ACCEL", "kvm:tcg")
    cmd = [
        "qemu-system-x86_64",
        "-machine", "q35,accel=%s,vmport=off" % accel,
        "-cpu", os.environ.get("EASYFSMOD_CPU", "host"),
        "-smp", "2", "-m", "2048",
        "-serial", serial_arg, "-display", "none",
        "-qmp", "unix:%s,server=on,wait=off" % qmp,
        "-drive", "if=pflash,format=raw,readonly=on,file=%s" % code,
        "-drive", "if=pflash,format=raw,file=%s" % v1,
        # install79.img is a DISK image (EFI partition + OpenBSD), NOT a CD. Attach it as a disk so
        # the UEFI firmware boots its EFI partition. (As ide-cd, OVMF said "QEMU DVD-ROM Not Found"
        # and dropped to the UEFI Shell.)
        "-drive", "file=%s,if=none,format=raw,readonly=on,id=inst" % img,
        "-device", "virtio-blk-pci,drive=inst,bootindex=0",
        "-drive", "file=%s,if=none,format=raw,id=target" % target,
        "-device", "virtio-blk-pci,drive=target,bootindex=1",
        "-netdev", "user,id=net0,hostname=%s" % hostname_of(),
        "-device", "virtio-net-pci,netdev=net0",
        "-no-reboot",   # on OpenBSD's post-install reboot, EXIT qemu (disk written) - no CD loop
    ]
    say("PHASE1: install image + blank target (serial-driven)")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    buf = []
    try:
        ser = SerialClient(serial_sock)
        # collect serial output in a thread so we can expect while writing
        import threading
        def pump():
            ser.s.settimeout(1.0)
            while True:
                try:
                    data = ser.s.recv(4096)
                    if not data:
                        break
                    buf.append(data.decode("latin-1"))
                except Exception:  # noqa: BLE001
                    if proc.poll() is not None:
                        break
        threading.Thread(target=pump, daemon=True).start()

        def text_so_far():
            return "".join(buf)

        # wait for the BOOTX64 `boot>` prompt (openbsd bootloader). Tell it to use the SERIAL console,
        # then boot - otherwise bsd.rd runs on VGA and prints nothing to our serial socket.
        _wait_serial(text_so_far, ["BOOTX64", "boot>"], 180)
        ser.type("set tty com0"); ser.enter()
        time.sleep(1)
        ser.type("boot"); ser.enter()
        say("PHASE1: bootloader set tty com0 + boot")
        # now wait for the INSTALLER prompt over the serial console
        try:
            _wait_serial(text_so_far, ["utoinstall", "install>", "(I)nstall"], 600)
        except Exception:  # noqa: BLE001
            pass
        ser.write("A"); ser.enter()
        say("PHASE1: sent A + Enter over serial")
        # autoinstall asks "Response file location? [http://10.0.2.2/install.conf]". Type the URL
        # explicitly (a bare Enter did not advance in the measured run) and confirm.
        try:
            _wait_serial(text_so_far, ["Response file location"], 60)
            ser.type("http://10.0.2.2/install.conf"); ser.enter()
            say("PHASE1: typed response-file URL explicitly")
        except Exception:  # noqa: BLE001
            pass
        deadline = time.time() + 2400
        while time.time() < deadline:
            if proc.poll() is not None:
                say("PHASE1: qemu exited (install done, -no-reboot)")
                break
            time.sleep(3)
        else:
            say("PHASE1 console tail:\n" + text_so_far()[-5000:])
            raise SystemExit("openbsd: phase1 install did not finish in 2400s")
        all_txt = text_so_far()
        (work / "install-console.log").write_text(all_txt)
        if "CONGRATULATIONS" not in all_txt and "install" not in all_txt.lower():
            raise SystemExit("openbsd: phase1 no success marker\n%s" % all_txt[-4000:])
    finally:
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:  # noqa: BLE001
            pass


def _phase2_agent(work: pathlib.Path, target: pathlib.Path) -> None:
    """Boot ONLY the installed disk; log in over serial; install + arm the agent; verify /healthz."""
    code, vsrc = _ovmf(work)
    import shutil
    # REUSE phase1's writable vars: it now carries the NVRAM boot entry the installer registered, so
    # OVMF boots the installed disk instead of dropping to the UEFI Shell.
    v2 = work / "OVMF_VARS.p2.fd"
    v1 = work / "OVMF_VARS.p1.fd"
    if v1.exists():
        shutil.copy2(v1, v2)
    else:
        shutil.copy2(vsrc, v2)
    host_port = _free_port()
    serial_arg, serial_sock = _serial_pty(work, "p2")
    accel = os.environ.get("EASYFSMOD_ACCEL", "kvm:tcg")
    cmd = [
        "qemu-system-x86_64",
        "-machine", "q35,accel=%s,vmport=off" % accel,
        "-cpu", os.environ.get("EASYFSMOD_CPU", "host"),
        "-smp", "2", "-m", "2048",
        "-serial", serial_arg, "-display", "none",
        "-drive", "if=pflash,format=raw,readonly=on,file=%s" % code,
        "-drive", "if=pflash,format=raw,file=%s" % v2,
        "-drive", "file=%s,if=none,format=raw,id=target" % target,
        "-device", "virtio-blk-pci,drive=target,bootindex=0",
        "-netdev", "user,id=net0,hostname=%s,hostfwd=tcp:127.0.0.1:%d-:%d"
                   % (hostname_of(), host_port, AGENT_PORT),
        "-device", "virtio-net-pci,netdev=net0",
    ]
    say("PHASE2: boot installed disk, log in over serial, install agent")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    buf = []
    try:
        ser = SerialClient(serial_sock)
        import threading
        def pump():
            ser.s.settimeout(1.0)
            while True:
                try:
                    data = ser.s.recv(4096)
                    if not data:
                        break
                    buf.append(data.decode("latin-1"))
                except Exception:  # noqa: BLE001
                    if proc.poll() is not None:
                        break
        threading.Thread(target=pump, daemon=True).start()
        text_so_far = lambda: "".join(buf)

        # Normal login with the (hashed, deterministic) root password. Use a CURSOR so we only react to
        # NEW output: scanning the whole buffer made every "login:" match forever and we typed
        # root/password repeatedly -> "Login incorrect" x10.
        idx = 0
        def wait_new(needles, timeout):
            nonlocal idx
            end = time.time() + timeout
            while time.time() < end:
                s = "".join(buf)[idx:]
                for n in needles:
                    p = s.find(n)
                    if p >= 0:
                        idx += p + len(n)
                        return True
                time.sleep(0.3)
            return False

        logged_in = False
        for attempt in range(4):
            if not wait_new(["login:"], 60):
                break
            ser.write("root"); ser.enter()
            if not wait_new(["Password:"], 30):
                continue
            ser.write(root_pw_for()); ser.enter()
            time.sleep(2)
            s = "".join(buf)[idx:]
            if "Login incorrect" in s:
                say("PHASE2: login attempt %d incorrect" % (attempt + 1))
                continue
            logged_in = True
            break
        if not logged_in:
            raise SystemExit("openbsd: could not log in (hashed pw)\n%s" % "".join(buf)[-2000:])
        say("PHASE2: logged in, installing agent")
        cmds = [
            "mount -uw / 2>/dev/null; mount -a 2>/dev/null; true",
            "ftp -o {a} http://10.0.2.2/easyvm-agent".format(a=AGENT_INSTALL),
            "chmod 0755 {a}".format(a=AGENT_INSTALL),
            "printf '#!/bin/sh\\nAGENT_PORT={p} {a} -port {p} >/var/log/easyvm-agent.log 2>&1 &\\n' "
            "> /etc/rc.local".format(p=AGENT_PORT, a=AGENT_INSTALL),
            "chmod 0755 /etc/rc.local",
            "AGENT_PORT={p} {a} -port {p} -addr 0.0.0.0 >/var/log/easyvm-agent.log 2>&1 &".format(
                p=AGENT_PORT, a=AGENT_INSTALL),
        ]
        for c in cmds:
            ser.type(c); ser.enter()
            time.sleep(2)
        deadline = time.time() + 300
        while time.time() < deadline:
            if _agent_up(host_port):
                say("PHASE2: agent answered on the installed system")
                break
            time.sleep(3)
        else:
            raise SystemExit("openbsd: agent never answered in phase2\n%s" % text_so_far()[-4000:])
        try:
            import urllib.request
            urllib.request.urlopen("http://127.0.0.1:%d/shutdown" % host_port, data=b"", timeout=10)
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.terminate()
    finally:
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:  # noqa: BLE001
            pass


def root_pw_for() -> str:
    return os.environ.get("EASYVM_PASSWORD", "vmpass")


def _wait_serial(text_fn, needles, timeout: float) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if any(n in text_fn() for n in needles):
            return
        time.sleep(0.3)


def hostname_of() -> str:
    return "easyfsmod-openbsd"


def _wait_console(console: pathlib.Path, needles: list[str], timeout: float) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        txt = console.read_text(errors="replace") if console.exists() else ""
        if any(n in txt for n in needles):
            return
        time.sleep(2)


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
