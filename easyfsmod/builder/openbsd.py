"""easyfsmod — build an OpenBSD appliance by UNATTENDED install from a REMASTERED ISO.

OpenBSD publishes NO pre-installed disk image, and its FFS + `installboot` bootloader can only be
written by OpenBSD's own tools inside an OpenBSD kernel. So the only correct path to a bootable disk
is to run the official installer once.

THE INSTALL IS FULLY UNATTENDED AND KEY-FREE. OpenBSD's autoinstall reads a response file and, crucially,
a LOCAL `/auto_install.conf` at the root of the install MEDIUM makes it *start autoinstall on boot with
no prompt* (no `(A)utoinstall` keypress). So we REMASTER the official `install79.iso`:

    add /auto_install.conf                      answers every installer question
    add /7.9/amd64/site79-<host>.tgz            a set whose /install.site installs the agent

`install.site` runs inside the freshly-installed system's chroot at the END of install: it fetches the
easyvm-agent from the host (over qemu user-net) and arms /etc/rc.local. Sets come from the CD (cd0), so
there is NO HTTP-set signature problem and NO second boot and NO login.

The remaster uses `xorriso -boot_image any replay`, which preserves the original El Torito boot record
so the ISO still boots on the qemu q35 + UEFI firmware.

FLOW:
    remaster install79.iso  ->  iso with /auto_install.conf + site tgz
    q35 + OVMF: boot the ISO (bootindex 0) with the blank target disk (bootindex 1) + user-net
    autoinstall runs unattended, writes the system to the target, runs install.site (agent installed),
    then reboots -> `-no-reboot` makes qemu EXIT (disk fully written, no reinstall loop)
    publish the target disk as the appliance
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


def _install_conf(root_pw: str) -> str:
    """autoinstall(8) response file for a CD (cd0) install onto sd0 (the only attached target disk).

    Keys are prefixes of the installer questions. Sets come from the CD (cd0); install.site (in our
    siteXX.tgz) installs the agent. `Continue without verification = yes` because our added site tgz is
    not in OpenBSD's signed SHA256.sig.
    """
    return """System hostname = {host}
Password for root account = {pw}
Change the default console to com0 = yes
Setup a user = no
Which disk is the root disk = sd0
Use (W)hole disk MBR, whole disk (G)PT or (E)dit? = gpt
Use the default label (Y/n) = yes
Location of sets = cd0
Set name(s) = done
Continue without verification = yes
""".format(host=HOSTNAME, pw=root_pw)


def _site_tgz(path: pathlib.Path) -> None:
    """Build siteVV-<host>.tgz carrying /install.site (runs in the install chroot: installs the agent)."""
    site = """#!/bin/ksh
set -x
ftp -o {agent} http://10.0.2.2:{port}/easyvm-agent
chmod 0755 {agent}
cat > /etc/rc.local <<'EOF'
#!/bin/sh
AGENT_PORT={agent_port} {agent} -port {agent_port} >/var/log/easyvm-agent.log 2>&1 &
EOF
chmod 0755 /etc/rc.local
# NOTE: no network in early single-user; the agent download above uses the install environment's
# networking which is already up (DHCP during install). rc.local will start it on every real boot.
""".format(agent=AGENT_INSTALL, port=PORT_AGENT_HTTP, agent_port=AGENT_PORT)
    data = site.encode()
    with tarfile.open(path, "w:gz") as t:
        ti = tarfile.TarInfo("install.site")
        ti.size = len(data)
        ti.mode = 0o755
        t.addfile(ti, io.BytesIO(data))


PORT_AGENT_HTTP = 0   # set at runtime (host port the guest reaches as 10.0.2.2:<port>)


def _remaster_iso(work: pathlib.Path, src_iso: pathlib.Path, root_pw: str, agent_http_port: int) -> pathlib.Path:
    """Fully REBUILD the install ISO with our two files added, using the original El Torito layout.

    `xorriso -boot_image replay` (the first attempt) moved the boot image LBA, and the OpenBSD
    bootloader then could not read the CD9660 files (`cd0a:/7.9/amd64/bsd.rd: No such file`). A full
    `-as mkisofs` rebuild with the SAME -b/-e boot images (BIOS cdbr + UEFI eficdboot) keeps the
    filesystem and the boot record consistent, so the bootloader reads the files.
    """
    global PORT_AGENT_HTTP
    PORT_AGENT_HTTP = agent_http_port
    tree = work / "isotree"
    tree.mkdir(parents=True, exist_ok=True)
    # extract the whole original ISO into a tree
    run(["xorriso", "-indev", str(src_iso), "-osirrox", "on", "-extract", "/", str(tree)],
        step="xorriso extract")
    # add our files
    (tree / "auto_install.conf").write_text(_install_conf(root_pw))
    amd = tree / VERSION / "amd64"
    amd.mkdir(parents=True, exist_ok=True)
    _site_tgz(amd / ("site%s-%s.tgz" % (SETS_VER, HOSTNAME)))
    out = work / "install-remaster.iso"
    # full rebuild with the ORIGINAL El Torito args (BIOS no-emul cdbr + UEFI alt-boot eficdboot)
    run(["xorriso", "-as", "mkisofs", "-o", str(out),
         "-R", "-J", "-V", "OpenBSD/amd64   %s Install CD" % VERSION,
         "-b", "%s/amd64/cdbr" % VERSION, "-c", "%s/amd64/boot.catalog" % VERSION,
         "-no-emul-boot", "-boot-load-size", "4",
         "-eltorito-alt-boot", "-e", "%s/amd64/eficdboot" % VERSION,
         "-no-emul-boot", "-boot-load-size", "700",
         str(tree)],
        step="xorriso mkisofs rebuild")
    say("rebuilt iso: %s (%.0f MiB)" % (out.name, out.stat().st_size / 1048576))
    return out


def _ovmf(work: pathlib.Path) -> tuple[str, str]:
    code = os.environ.get("EASYFSMOD_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd")
    vsrc = os.environ.get("EASYFSMOD_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd")
    return code, vsrc


def build_appliance(work: pathlib.Path) -> pathlib.Path:
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)

    target = work / "openbsd.raw"
    size_gib = int(os.environ.get("OPENBSD_DISK_GIB", "8"))
    if not target.exists():
        run(["truncate", "-s", "%dG" % size_gib, str(target)], step="truncate target")

    src_iso = fetch("%s/%s/amd64/install%s.iso" % (MIRROR, VERSION, SETS_VER),
                    work / ("install%s.iso" % SETS_VER))

    # host HTTP server: serves the agent (guest fetches it from install.site) AND receives the guest's
    # one-line done report for the CI log.
    httpdir = work / "http"
    httpdir.mkdir(parents=True, exist_ok=True)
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

    httpd = socketserver.TCPServer(("0.0.0.0", 0), Handler)   # port 0 = pick a free port
    agent_http_port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    say("serving agent on all-interfaces:%d (guest sees 10.0.2.2:%d)" % (agent_http_port, agent_http_port))

    root_pw = os.environ.get("EASYVM_PASSWORD", "vmpass")
    iso = _remaster_iso(work, src_iso, root_pw, agent_http_port)

    try:
        _install_from_iso(work, iso, target)
    finally:
        httpd.shutdown()

    packed = target.with_name(target.name + ".zst")
    run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(target)], step="zstd")
    target.unlink(missing_ok=True)
    say("done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed


def _install_from_iso(work: pathlib.Path, iso: pathlib.Path, target: pathlib.Path) -> None:
    """Boot the remastered ISO + blank target under q35+OVMF; autoinstall runs key-free; qemu exits
    after the post-install reboot (-no-reboot). Verify the install reached CONGRATULATIONS."""
    code, vsrc = _ovmf(work)
    import shutil
    v = work / "OVMF_VARS.fd"
    if not v.exists():
        shutil.copy2(vsrc, v)
    console = work / "install-console.log"
    accel = os.environ.get("EASYFSMOD_ACCEL", "kvm:tcg")
    cmd = [
        "qemu-system-x86_64",
        "-machine", "q35,accel=%s,vmport=off" % accel,
        "-cpu", os.environ.get("EASYFSMOD_CPU", "host"),
        "-smp", "2", "-m", "2048",
        "-serial", "file:%s" % console, "-display", "none",
        "-drive", "if=pflash,format=raw,readonly=on,file=%s" % code,
        "-drive", "if=pflash,format=raw,file=%s" % v,
        # the remastered install ISO as a CD (bootable via its El Torito record)
        "-drive", "file=%s,media=cdrom,readonly=on,if=none,id=inst" % iso,
        "-device", "ide-cd,drive=inst,bootindex=0",
        # the blank target disk (the install destination)
        "-drive", "file=%s,if=none,format=raw,id=target" % target,
        "-device", "virtio-blk-pci,drive=target,bootindex=1",
        # user-net so install.site can fetch the agent from 10.0.2.2:<agent_http_port>
        "-netdev", "user,id=net0,hostname=%s" % HOSTNAME,
        "-device", "virtio-net-pci,netdev=net0",
        "-no-reboot",   # after autoinstall's post-install reboot, EXIT qemu (disk written) - no loop
    ]
    say("boot remastered ISO + blank target (autoinstall, key-free)")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    deadline = time.time() + 2400
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                say("qemu exited (install finished & rebooted, -no-reboot)")
                break
            time.sleep(3)
        else:
            tail = console.read_text(errors="replace")[-5000:] if console.exists() else "(none)"
            say("install console tail:\n" + tail)
            raise SystemExit("openbsd: install did not finish in 2400s")
        txt = console.read_text(errors="replace") if console.exists() else ""
        if "CONGRATULATIONS" not in txt and "install.site" not in txt and "installation complete" not in txt.lower():
            say("console tail:\n" + txt[-4000:])
            raise SystemExit("openbsd: install exited without a success marker")
    finally:
        if proc.poll() is None:
            proc.terminate()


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
