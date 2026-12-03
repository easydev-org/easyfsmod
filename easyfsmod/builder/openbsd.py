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
    """autoinstall(8) response file. The keys are prefixes of the interactive questions."""
    return """System hostname = {host}
Password for root = {pw}
Change the default console to com0 = yes
Setup a user = no
Which disk is the root disk = sd0
Use (W)hole disk MBR, whole disk (G)PT or (E)dit? = whole
Use the default label (Y/n) = yes
Location of sets = http
HTTP proxy URL = none
Server = {server}
Server directory = pub/OpenBSD/{ver}/amd64
Set name(s) = done
""".format(host=hostname, pw=root_pw, server=server,
           ver=os.environ.get("OPENBSD_VERSION", "7.9"))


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


def _mirror_sets(httpdir: pathlib.Path, sets_ver: str) -> None:
    """Serve the OpenBSD sets + a custom install.site under pub/OpenBSD/<ver>/amd64 (Location of sets)."""
    sets_dir = httpdir / "pub" / "OpenBSD" / VERSION / "amd64"
    sets_dir.mkdir(parents=True, exist_ok=True)
    for name in ("base%s.tgz" % sets_ver, "etc%s.tgz" % sets_ver, "bsd", "bsd.mp", "bsd.rd"):
        fetch("%s/%s/amd64/%s" % (MIRROR, VERSION, name), sets_dir / name)
    # install.site: runs INSIDE the new system at the end of install (chroot). Fetches the agent from
    # the same HTTP server and installs it + an /etc/rc.local that starts it on every boot.
    site = """#!/bin/ksh
ftp -o {agent} http://10.0.2.2/easyvm-agent
chmod 0755 {agent}
cat > /etc/rc.local <<'EOF'
#!/bin/sh
AGENT_PORT={port} {agent} -port {port} >/var/log/easyvm-agent.log 2>&1 &
EOF
chmod 0755 /etc/rc.local
echo "easyfsmod: agent installed + rc.local armed" > /dev/console
""".format(agent=AGENT_INSTALL, port=AGENT_PORT)
    (sets_dir / "install.site").write_text(site)
    for f in ("install.site",):
        (sets_dir / f).chmod(0o755)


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
    (httpdir / "install.conf").write_text(_install_conf(server_ip, hostname, root_pw))
    _mirror_sets(httpdir, SETS_VER)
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
    say("serving autoinstall on :80 (guest sees %s)" % server_ip)
    try:
        _phase1_install(work, img, target)
        _phase2_agent(work, target)
    finally:
        httpd.shutdown()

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
    """Boot install image + blank target; autoinstall writes the system; power off when it reboots."""
    code, vsrc = _ovmf(work)
    import shutil
    v1 = work / "OVMF_VARS.p1.fd"
    shutil.copy2(vsrc, v1)
    qmp = work / "qmp1.sock"
    try:
        qmp.unlink()
    except FileNotFoundError:
        pass
    host_port = _free_port()
    console = work / "install-console.log"
    accel = os.environ.get("EASYFSMOD_ACCEL", "kvm:tcg")
    cmd = [
        "qemu-system-x86_64",
        "-machine", "q35,accel=%s,vmport=off" % accel,
        "-cpu", os.environ.get("EASYFSMOD_CPU", "host"),
        "-smp", "2", "-m", "2048",
        "-serial", "file:%s" % console, "-display", "none",
        "-qmp", "unix:%s,server=on,wait=off" % qmp,
        "-drive", "if=pflash,format=raw,readonly=on,file=%s" % code,
        "-drive", "if=pflash,format=raw,file=%s" % v1,
        "-drive", "file=%s,media=cdrom,readonly=on,if=none,id=inst" % img,
        "-device", "ide-cd,drive=inst,bootindex=0",
        "-drive", "file=%s,if=none,format=raw,id=target" % target,
        "-device", "virtio-blk-pci,drive=target,bootindex=1",
        "-netdev", "user,id=net0,hostname=%s" % hostname_of(),
        "-device", "virtio-net-pci,netdev=net0",
    ]
    say("PHASE1: install image + blank target")
    log = open(console, "wb")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    try:
        f = _qmp_connect(qmp)
        # autoinstall auto-starts after 5s at the prompt, but send A + Enter to be certain.
        _wait_console(console, ["(A)utoinstall", "utoinstall"], 600)
        _qmp_hmp(f, "sendkey a")
        time.sleep(1)
        _qmp_hmp(f, "sendkey ret")
        # wait for install to finish. autoinstall prints "CONGRATULATIONS" then reboots; the reboot
        # would re-enter the installer (CD still attached), so we POWER OFF the moment we see the done
        # marker, before/at the reboot.
        deadline = time.time() + 1800
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            txt = console.read_text(errors="replace") if console.exists() else ""
            if "CONGRATULATIONS" in txt or "install" in txt.lower() and "done" in txt.lower():
                say("PHASE1: install finished marker seen; powering off")
                _qmp_system_powerdown(f)
                try:
                    proc.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                break
            time.sleep(3)
        else:
            raise SystemExit("openbsd: phase1 install did not finish\n%s"
                             % console.read_text(errors="replace")[-3000:])
    finally:
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        log.close()


def _phase2_agent(work: pathlib.Path, target: pathlib.Path) -> None:
    """Boot ONLY the installed disk; its /etc/rc.local starts the agent; wait for /healthz."""
    code, vsrc = _ovmf(work)
    import shutil
    v2 = work / "OVMF_VARS.p2.fd"
    shutil.copy2(vsrc, v2)
    host_port = _free_port()
    console = work / "boot-console.log"
    accel = os.environ.get("EASYFSMOD_ACCEL", "kvm:tcg")
    cmd = [
        "qemu-system-x86_64",
        "-machine", "q35,accel=%s,vmport=off" % accel,
        "-cpu", os.environ.get("EASYFSMOD_CPU", "host"),
        "-smp", "2", "-m", "2048",
        "-serial", "file:%s" % console, "-display", "none",
        "-drive", "if=pflash,format=raw,readonly=on,file=%s" % code,
        "-drive", "if=pflash,format=raw,file=%s" % v2,
        "-drive", "file=%s,if=none,format=raw,id=target" % target,
        "-device", "virtio-blk-pci,drive=target,bootindex=0",
        "-netdev", "user,id=net0,hostname=%s,hostfwd=tcp:127.0.0.1:%d-:%d"
                   % (hostname_of(), host_port, AGENT_PORT),
        "-device", "virtio-net-pci,netdev=net0",
    ]
    say("PHASE2: boot installed disk, wait for agent")
    log = open(console, "wb")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    try:
        deadline = time.time() + 900
        while time.time() < deadline:
            if proc.poll() is not None:
                raise SystemExit("openbsd: phase2 qemu exited (%d)\n%s"
                                 % (proc.returncode, console.read_text(errors='replace')[-3000:]))
            if _agent_up(host_port):
                say("PHASE2: agent answered on the installed system")
                break
            time.sleep(3)
        else:
            raise SystemExit("openbsd: agent never answered in phase2\n%s"
                             % console.read_text(errors='replace')[-3000:])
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
        log.close()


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
