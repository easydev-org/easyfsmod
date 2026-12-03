"""easyfsmod — build an OmniOS (illumos) appliance from the OFFICIAL cloud image, fully in-repo.

Unlike debian/freebsd/netbsd (assembled offline with makefs), illumos has no way to write a bootable
ZFS-root disk from Linux. The supported path is to take the OFFICIAL, already-installed
`omnios-*.cloud.vmdk` and boot it once with a NoCloud (cloud-init) seed that installs the agent.

    download cloud vmdk -> raw
    boot q35 + OVMF, the cloud disk + a NoCloud seed ISO + user-net
    cloud-init sets root's password, wgets the agent from 10.0.2.2, imports its SMF service
    wait for the agent's /healthz  (proves cloud-init ran and the agent is up)
    power off, publish the disk

The published disk boots the same way for every later use: q35 + OVMF, its own bootloader, the agent
already installed as SMF `site/easyvm-agent`.
"""
from __future__ import annotations

import os
import pathlib
import socket
import subprocess
import time

VERSION = os.environ.get("OMNIOS_VERSION", "r151060")
CLOUD_URL = os.environ.get(
    "OMNIOS_CLOUD_URL",
    "https://downloads.omnios.org/media/stable/omnios-%s.cloud.vmdk" % VERSION)
AGENT_URL = os.environ.get(
    "AGENT_URL",
    "https://github.com/easydev-org/easyvm-agent/releases/latest/download/easyvm-agent-solaris-amd64")
AGENT_PORT = 47590
AGENT_INSTALL = "/opt/easyfsmod/bin/easyvm-agent"


def say(msg: str) -> None:
    print("omnis: %s" % msg, flush=True)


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


def _smf_manifest() -> str:
    return """<?xml version="1.0"?>
<!DOCTYPE service_bundle SYSTEM "/usr/share/lib/xml/dtd/service_bundle.dtd.1">
<service_bundle type="manifest" name="easyvm-agent">
  <service name="site/easyvm-agent" type="service" version="1">
    <create_default_instance enabled="true"/>
    <single_instance/>
    <dependency name="network" grouping="require_all" restart_on="error" type="service">
      <service_fmri value="svc:/milestone/network:default"/>
    </dependency>
    <exec_method type="method" name="start" exec="{agent} -port {port}" timeout="60">
      <method_context><method_credential user="root"/></method_context>
    </exec_method>
    <exec_method type="method" name="stop" exec=":kill" timeout="60"/>
    <property_group name="restarter" type="framework">
      <propval name="duration" type="astring" value="contract"/>
    </property_group>
  </service>
</service_bundle>
""".format(agent=AGENT_INSTALL, port=AGENT_PORT)


def _user_data(root_password: str, agent_url: str) -> str:
    smf = _smf_manifest()
    smf_indented = "\n".join("      " + ln for ln in smf.splitlines())
    return """#cloud-config
hostname: easyfsmod-omnis
chpasswd:
  expire: false
  list: |
    root:{pw}
ssh_pwauth: true
write_files:
  - path: /opt/easyfsmod/easyvm-agent.xml
    permissions: '0644'
    content: |
{smf}
runcmd:
  - echo "=== easyfsmod: cloud-init runcmd start ===" >> /dev/console
  - mkdir -p /opt/easyfsmod/bin
  - /usr/bin/curl -sSL {agent_url} -o {agent} || /usr/bin/wget -q {agent_url} -O {agent}
  - chmod 0755 {agent}
  - echo "=== easyfsmod: agent binary ===" >> /dev/console; ls -l {agent} >> /dev/console 2>&1
  # 1) TEST THE BINARY DIRECTLY (proves it runs on illumos at all, independent of SMF)
  - echo "=== easyfsmod: direct-launch test ===" >> /dev/console
  - (AGENT_PORT={port} {agent} -port {port} >/var/log/easyvm-agent-direct.log 2>&1 &) ; sleep 4
  - echo "direct log:" >> /dev/console; cat /var/log/easyvm-agent-direct.log >> /dev/console 2>&1
  - "curl -s http://127.0.0.1:{port}/healthz >> /dev/console 2>&1 && echo DIRECT-HEALTH-OK >> /dev/console || echo DIRECT-HEALTH-FAIL >> /dev/console"
  - pkill -f easyvm-agent || true
  # 2) SMF IMPORT + ENABLE, with output to the console for diagnosis
  - echo "=== easyfsmod: svccfg import ===" >> /dev/console
  - /usr/sbin/svccfg import /opt/easyfsmod/easyvm-agent.xml >> /dev/console 2>&1 || true
  - /usr/sbin/svcadm enable site/easyvm-agent:default >> /dev/console 2>&1 || true
  - sleep 3
  - echo "=== easyfsmod: svcs -xv ===" >> /dev/console; /usr/sbin/svcs -xv site/easyvm-agent >> /dev/console 2>&1 || true
  - cat /var/svc/log/site-easyvm-agent:default.log >> /dev/console 2>&1 || true
  - echo "=== easyfsmod: cloud-init runcmd done ===" >> /dev/console
""".format(pw=root_password, smf=smf_indented, agent_url=agent_url, agent=AGENT_INSTALL,
           port=AGENT_PORT)


def _build_seed(work: pathlib.Path, user_data: str) -> pathlib.Path:
    seed_dir = work / "seed"
    seed_dir.mkdir(parents=True, exist_ok=True)
    (seed_dir / "user-data").write_text(user_data)
    (seed_dir / "meta-data").write_text(
        "instance-id: easyfsmod-omnis\nlocal-hostname: easyfsmod-omnis\n")
    iso = work / "seed.iso"
    for tool, mk in (("xorriso", "xorriso"), ("genisoimage", None), ("mkisofs", None)):
        if subprocess.run(["sh", "-c", "command -v " + tool], capture_output=True).returncode != 0:
            continue
        base = ["-output", str(iso), "-volid", "CIDATA", "-joliet", "-rock", str(seed_dir)]
        if tool == "xorriso":
            run(["xorriso", "-as", "mkisofs"] + base, step="seed iso")
        else:
            run([tool] + base, step="seed iso")
        say("seed: %s" % iso.name)
        return iso
    raise SystemExit("no xorriso/genisoimage/mkisofs to build the NoCloud seed ISO")


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _agent_up(port: int) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/healthz" % port, timeout=5) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def build_appliance(work: pathlib.Path) -> pathlib.Path:
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)

    # 1. the official installed image -> raw
    vmdk = fetch(CLOUD_URL, work / ("omnios-%s.cloud.vmdk" % VERSION))
    raw = work / "omnis.raw"
    if not raw.exists():
        run(["qemu-img", "convert", "-O", "raw", str(vmdk), str(raw)], step="vmdk->raw")
    say("raw: %.0f MiB apparent" % (raw.stat().st_size / 1048576))

    # 2. serve the agent over qemu user-net: guest reaches 10.0.2.2:<httpport> = host loopback.
    http_port = _free_port()
    httpdir = work / "http"
    httpdir.mkdir(parents=True, exist_ok=True)
    fetch(AGENT_URL, httpdir / "easyvm-agent")
    agent_url = "http://10.0.2.2:%d/easyvm-agent" % http_port

    # 3. NoCloud seed (root password + agent install + SMF service)
    root_pw = os.environ.get("EASYVM_PASSWORD", "vmpass")
    seed = _build_seed(work, _user_data(root_pw, agent_url))

    import http.server
    import socketserver
    import threading
    handler_cls = type("H", (http.server.SimpleHTTPRequestHandler,),
                       {"__init__": lambda self, *a, **k: http.server.SimpleHTTPRequestHandler.__init__(
                           self, *a, directory=str(httpdir), **k)})
    httpd = socketserver.TCPServer(("127.0.0.1", http_port), handler_cls)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    say("serving agent at 127.0.0.1:%d (guest sees 10.0.2.2:%d)" % (http_port, http_port))

    ovmf_code = os.environ.get("EASYFSMOD_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd")
    ovmf_vars_src = os.environ.get("EASYFSMOD_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd")
    ovmf_vars = work / "OVMF_VARS.fd"
    if not ovmf_vars.exists():
        import shutil
        shutil.copy2(ovmf_vars_src, ovmf_vars)

    host_port = _free_port()
    accel = os.environ.get("EASYFSMOD_ACCEL", "kvm:tcg")
    cmd = [
        "qemu-system-x86_64",
        "-machine", "q35,accel=%s,vmport=off" % accel,
        "-cpu", os.environ.get("EASYFSMOD_CPU", "host"),
        "-smp", "2", "-m", "2048",
        "-serial", "file:%s" % (work / "console.log"), "-display", "none",
        "-drive", "if=pflash,format=raw,readonly=on,file=%s" % ovmf_code,
        "-drive", "if=pflash,format=raw,file=%s" % ovmf_vars,
        # the cloud disk: firmware boots its own bootloader
        "-drive", "file=%s,if=none,format=raw,id=cloud" % raw,
        "-device", "virtio-blk-pci,drive=cloud,bootindex=0",
        # the NoCloud seed as a CD
        "-drive", "file=%s,media=cdrom,readonly=on,if=none,id=seed" % seed,
        "-device", "ide-cd,drive=seed",
        # user-net: the guest wgets the agent from 10.0.2.2:<http_port>, and we forward the agent
        # port back to the host so we can poll /healthz.
        "-netdev", "user,id=net0,hostfwd=tcp:127.0.0.1:%d-:%d" % (host_port, AGENT_PORT),
        "-device", "virtio-net-pci,netdev=net0",
    ]
    say("$ qemu-system-x86_64 -machine q35 ... (cloud image + seed)")
    log = open(work / "console.log", "wb")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    try:
        deadline = time.time() + 2400   # first cloud-init boot can be slow
        while time.time() < deadline:
            if proc.poll() is not None:
                raise SystemExit("omnis: qemu exited early (%d)" % proc.returncode)
            if _agent_up(host_port):
                say("agent answered - cloud-init installed it")
                break
            time.sleep(5)
        else:
            tail = (work / "console.log").read_text(errors="replace")[-3000:]
            raise SystemExit("omnis: agent never answered within 2400s\n%s" % tail)
        # power off gently via the agent, then reap
        try:
            import urllib.request
            urllib.request.urlopen("http://127.0.0.1:%d/shutdown" % host_port,
                                   data=b"", timeout=10)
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

    # 4. publish the raw (now carries the agent + SMF service).
    packed = raw.with_name(raw.name + ".zst")
    run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(raw)], step="zstd")
    raw.unlink(missing_ok=True)
    say("done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed
