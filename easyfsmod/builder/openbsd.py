"""easyfsmod — build an OpenBSD appliance by UNATTENDED install (autoinstall), fully in-repo.

OpenBSD publishes NO pre-installed disk image (only `install*.img`, `miniroot`, `floppy`), and its
FFS + two-stage `installboot` bootloader can only be written by OpenBSD's own tools inside an OpenBSD
kernel. So the only correct way to a bootable OpenBSD disk is to run the official installer once.

THE INSTALL IS UNATTENDED (autoinstall(8)): the installer reads answers from a response file
(`install.conf`) fetched over HTTP. The installer finds that file at:

    http://<dhcp next-server>/<MAC>-install.conf  ,  http://<server>/<hostname>-install.conf  ,
    http://<server>/install.conf

qemu user-net's DHCP hands the guest `next-server = 10.0.2.2` and the guest reaches the host's loopback
at that address. So we serve `install.conf` (and the sets, via a `Location of sets` URL) from a host
HTTP server on port 80; the guest fetches `http://10.0.2.2/install.conf`.

THE ONE KEYPRESS: at the install prompt the bootloader runs `install`, which asks
    `(I)nstall, (U)pgrade, (A)utoinstall or (S)hell?`
and we send `A` (then Enter) through QMP. Everything after is answered from install.conf, whose last
line runs our site script to install the agent.

THIS IS THE APPLIANCE BUILD. The disk it produces is a normal, bootable OpenBSD system; we then boot
it once (firmware, its own bootloader) to let the site script's agent come up, and publish it.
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


def _free_port() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close()
    return p


def _install_conf(server: str, sets_ver: str, hostname: str, root_pw: str) -> str:
    """The autoinstall(8) response file. `Location of sets` is the HTTP server we serve on the host."""
    return """System hostname = {host}
Password for root = {pw}
Change the default console to com0 = yes
Setup a user = no
Allow root ssh login = prohibit-password
Which disk is the root disk = sd1
Use (W)hole disk MBR, whole disk (G)PT or (E)dit? = whole
Use the default label (Y/n) = yes
Location of sets = http
HTTP proxy URL = none
Server = {server}
Server directory = pub/OpenBSD/{ver}/amd64
Set name(s) = done
""".format(host=hostname, pw=root_pw, server=server, ver=os.environ.get("OPENBSD_VERSION", "7.9"))


def _site_script(agent_url: str) -> str:
    """install.site: runs at the end of install inside the new system (chrooted). Installs the agent."""
    return """#!/bin/ksh
set -x
ftp -o {agent} {agent_url}
chmod 0755 {agent}
cat >> /etc/rc.local <<'EOF'
# easyvm-agent (added by easyfsmod appliance build)
AGENT_PORT={port} {agent} -port {port} >/var/log/easyvm-agent.log 2>&1 &
EOF
chmod 0755 /etc/rc.local
""".format(agent=AGENT_INSTALL, agent_url=agent_url, port=AGENT_PORT)


def build_appliance(work: pathlib.Path) -> pathlib.Path:
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)

    # 1. install image -> raw appliance disk (we install ONTO a separate target; but install79.img is
    #    itself the installer. We create a BLANK target disk for the install destination.)
    target = work / "openbsd.raw"
    size_gib = int(os.environ.get("OPENBSD_DISK_GIB", "8"))
    if not target.exists():
        run(["truncate", "-s", "%dG" % size_gib, str(target)], step="truncate target")

    # 2. the install image (bootable, from the official mirror)
    img = fetch("%s/%s/amd64/install%s.img" % (MIRROR, VERSION, SETS_VER),
                work / ("install%s.img" % SETS_VER))

    # 3. serve install.conf + sets over the host loopback (guest sees 10.0.2.2). Port 80 needs root.
    httpdir = work / "http"
    httpdir.mkdir(parents=True, exist_ok=True)
    server_ip = "10.0.2.2"
    hostname = "easyfsmod-openbsd"
    root_pw = os.environ.get("EASYVM_PASSWORD", "vmpass")
    (httpdir / "install.conf").write_text(
        _install_conf(server_ip, SETS_VER, hostname, root_pw))
    # install.site goes into the sets dir's site79.tgz convention; simplest: put it where autoinstall
    # looks (the install media / site). We fetch the agent in the site script from the same server.
    # serve the agent so the site script can ftp it:
    agent_local = work / "easyvm-agent-openbsd"
    fetch("https://github.com/easydev-org/easyvm-agent/releases/latest/download/easyvm-agent-openbsd-amd64",
          agent_local)
    import shutil
    shutil.copy2(agent_local, httpdir / "easyvm-agent")
    (httpdir / "install.site").write_text(_site_script("http://%s/easyvm-agent" % server_ip))

    # mirror the sets into httpdir/pub/OpenBSD/<ver>/amd64 so `Location of sets` works without the CD
    sets_dir = httpdir / "pub" / "OpenBSD" / VERSION / "amd64"
    sets_dir.mkdir(parents=True, exist_ok=True)
    for name in ("base%s.tgz" % SETS_VER, "etc%s.tgz" % SETS_VER, "bsd" , "bsd.mp"):
        fetch("%s/%s/amd64/%s" % (MIRROR, VERSION, name), sets_dir / name)
    # the index.txt autoinstall reads to know the set list
    (sets_dir / "index.txt").write_text("")

    from ..launch import Appliance
    ovmf_code = os.environ.get("EASYFSMOD_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd")
    ovmf_vars_src = os.environ.get("EASYFSMOD_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd")
    ovmf_vars = work / "OVMF_VARS.fd"
    if not ovmf_vars.exists():
        shutil.copy2(ovmf_vars_src, ovmf_vars)

    # 4. boot: firmware, the INSTALL image as CD (bootindex 0), the blank target as the install
    #    destination (bootindex 1), user-net so the guest reaches our HTTP on 10.0.2.2:80.
    import http.server, socketserver, threading
    handler_cls = type("H", (http.server.SimpleHTTPRequestHandler,),
                       {"__init__": lambda self, *a, **k: http.server.SimpleHTTPRequestHandler.__init__(
                           self, *a, directory=str(httpdir), **k)})
    try:
        httpd = socketserver.TCPServer(("0.0.0.0", 80), handler_cls)
    except OSError as e:
        raise SystemExit("openbsd: cannot bind :80 for the autoinstall HTTP server (%s). CI needs "
                         "root/sudo for this." % e)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    say("serving autoinstall over http on :80 (guest sees %s)" % server_ip)

    host_port = _free_port()
    accel = os.environ.get("EASYFSMOD_ACCEL", "kvm:tcg")
    console = work / "install-console.log"
    cmd = [
        "qemu-system-x86_64",
        "-machine", "q35,accel=%s,vmport=off" % accel,
        "-cpu", os.environ.get("EASYFSMOD_CPU", "host"),
        "-smp", "2", "-m", "2048",
        "-serial", "file:%s" % console, "-display", "none",
        "-qmp", "unix:%s,server=on,wait=off" % (work / "qmp.sock"),
        "-drive", "if=pflash,format=raw,readonly=on,file=%s" % ovmf_code,
        "-drive", "if=pflash,format=raw,file=%s" % ovmf_vars,
        # install media (CD) first
        "-drive", "file=%s,media=cdrom,readonly=on,if=none,id=inst" % img,
        "-device", "ide-cd,drive=inst,bootindex=0",
        # the blank target: sd1 in the installer (virtio disks are sd0/virtio, sd1 target... order)
        "-drive", "file=%s,if=none,format=raw,id=target" % target,
        "-device", "virtio-blk-pci,drive=target,bootindex=1",
        "-netdev", "user,id=net0,hostname=%s,hostfwd=tcp:127.0.0.1:%d-:%d"
                   % (hostname, host_port, AGENT_PORT),
        "-device", "virtio-net-pci,netdev=net0",
    ]
    say("$ qemu-system-x86_64 -machine q35 ... (install image + blank target)")
    log = open(console, "wb")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    try:
        # wait for the install prompt, send 'A' + Enter (QMP), then wait for the agent.
        _qmp_autostart(work / "qmp.sock", console)
        deadline = time.time() + 3600
        while time.time() < deadline:
            if proc.poll() is not None:
                raise SystemExit("openbsd: qemu exited early (%d)\n%s"
                                 % (proc.returncode, console.read_text(errors="replace")[-3000:]))
            if _agent_up(host_port):
                say("agent answered - install + site script done")
                break
            time.sleep(5)
        else:
            raise SystemExit("openbsd: agent never answered within 3600s\n%s"
                             % console.read_text(errors="replace")[-3000:])
        try:
            import urllib.request
            urllib.request.urlopen("http://127.0.0.1:%d/shutdown" % host_port, data=b"", timeout=10)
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
        httpd.shutdown()
        log.close()

    packed = target.with_name(target.name + ".zst")
    run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(target)], step="zstd")
    target.unlink(missing_ok=True)
    say("done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed


def _agent_up(port: int) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/healthz" % port, timeout=5) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _qmp_autostart(qmp_path: pathlib.Path, console: pathlib.Path) -> None:
    """Connect QMP, wait for the `(I)nstall ... (A)utoinstall` prompt, send 'A' then Enter."""
    import json
    import socket as _socket
    import time as _t
    # wait for qmp socket
    for _ in range(120):
        if qmp_path.exists():
            break
        _t.sleep(0.5)
    s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    for _ in range(120):
        try:
            s.connect(str(qmp_path)); break
        except OSError:
            _t.sleep(0.5)
    f = s.makefile("rwb")
    f.readline()  # greeting

    def send(obj):
        f.write((json.dumps(obj) + "\n").encode()); f.flush()
        while True:
            line = f.readline()
            if not line:
                return {}
            m = json.loads(line)
            if "event" in m and "return" not in m and "error" not in m:
                continue
            return m

    send({"execute": "qmp_capabilities"})

    def hmp(cmdline):
        send({"execute": "human-monitor-command", "arguments": {"command-line": cmdline}})

    # wait for the prompt in the console, up to 10 minutes (firmware boot + install media)
    deadline = _t.time() + 600
    while _t.time() < deadline:
        txt = console.read_text(errors="replace") if console.exists() else ""
        if "utoinstall" in txt or "(A)utoinstall" in txt:
            break
        _t.sleep(2)
    # send A, then Enter (a short pause between so the installer registers the key)
    hmp("sendkey a")
    _t.sleep(1)
    hmp("sendkey ret")
    say("sent A + Enter to start autoinstall")
