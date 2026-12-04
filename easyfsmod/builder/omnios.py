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
    print("omnios: %s" % msg, flush=True)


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
    <exec_method type="method" name="start" exec="{agent} -port {port}" timeout_seconds="60">
      <method_context><method_credential user="root"/></method_context>
    </exec_method>
    <exec_method type="method" name="stop" exec=":kill" timeout_seconds="60"/>
    <property_group name="restarter" type="framework">
      <propval name="duration" type="astring" value="contract"/>
    </property_group>
  </service>
</service_bundle>
""".format(agent=AGENT_INSTALL, port=AGENT_PORT)


def _user_data(root_password: str, agent_url: str, report_url: str) -> str:
    smf = _smf_manifest()
    smf_indented = "\n".join("      " + ln for ln in smf.splitlines())
    return """#cloud-config
hostname: easyfsmod-omnios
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
  - exec 2>&1
  - mkdir -p /opt/easyfsmod/bin
  - /usr/bin/curl -sSL {agent_url} -o {agent} || /usr/bin/wget -q {agent_url} -O {agent}
  - chmod 0755 {agent}
  - D=/tmp/diag; true > $D
  - echo "== agent binary ==" >> $D; ls -l {agent} >> $D 2>&1; file {agent} >> $D 2>&1 || true
  - echo "== agent -h (does the binary RUN on illumos?) ==" >> $D; {agent} -h >> $D 2>&1; echo "rc=$?" >> $D
  - echo "== direct launch test ==" >> $D; (AGENT_PORT={port} {agent} -port {port} >/tmp/agent-direct.log 2>&1 &) ; sleep 5
  - /usr/bin/curl -s http://127.0.0.1:{port}/healthz >> $D 2>&1 && echo "DIRECT-HEALTH-OK" >> $D || echo "DIRECT-HEALTH-FAIL" >> $D
  - echo "== agent-direct.log ==" >> $D; cat /tmp/agent-direct.log >> $D 2>&1
  - pkill -f easyvm-agent >> $D 2>&1 || true
  - echo "== svccfg import ==" >> $D; /usr/sbin/svccfg import /opt/easyfsmod/easyvm-agent.xml >> $D 2>&1; echo "rc=$?" >> $D
  - /usr/sbin/svcadm enable site/easyvm-agent:default >> $D 2>&1 || true; sleep 5
  - echo "== SMF agent healthz (must be OK for autostart on reboot) ==" >> $D
  - /usr/bin/curl -s http://127.0.0.1:{port}/healthz >> $D 2>&1 && echo "SMF-HEALTH-OK" >> $D || echo "SMF-HEALTH-FAIL" >> $D
  - echo "== svcs -xv ==" >> $D; /usr/bin/svcs -xv site/easyvm-agent >> $D 2>&1 || true
  - cat /var/svc/log/site-easyvm-agent:default.log >> $D 2>&1 || true
  # DETERMINISTIC REPORT-BACK: POST the whole diagnostic to the host, which logs it into CI output.
  - /usr/bin/curl -s -X POST --data-binary @$D {report_url} || /usr/bin/wget -q -O /dev/null --post-file=$D {report_url} || true
""".format(pw=root_password, smf=smf_indented, agent_url=agent_url, agent=AGENT_INSTALL,
           port=AGENT_PORT, report_url=report_url)


def _build_seed(work: pathlib.Path, user_data: str) -> pathlib.Path:
    seed_dir = work / "seed"
    seed_dir.mkdir(parents=True, exist_ok=True)
    (seed_dir / "user-data").write_text(user_data)
    (seed_dir / "meta-data").write_text(
        "instance-id: easyfsmod-omnios\nlocal-hostname: easyfsmod-omnios\n")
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


def _ghcr_pull_vmdk(work: pathlib.Path, dest: pathlib.Path) -> bool:
    """Try to fetch the mirrored cloud vmdk from ghcr (tag easyfsmod-omnios-cloud). False if absent."""
    repo = os.environ.get("EASYFSMOD_PUBLISH_REPOSITORY", "easydev-org/easyfsmod")
    token = os.environ.get("GITHUB_TOKEN", "")
    try:
        from easyvm.oci import Registry
        reg = Registry("ghcr.io", repo, token=token)
        got = pathlib.Path(reg.pull("easyfsmod-omnios-cloud", work / ("omnios-%s.cloud.vmdk" % VERSION)))
    except Exception as e:  # noqa: BLE001
        say("ghcr pull of easyfsmod-omnios-cloud failed/absent (%s); will download from vendor" %
            str(e)[:120])
        return False
    if got.exists() and got.stat().st_size > 0:
        if got != dest:
            import shutil
            shutil.move(str(got), str(dest))
        say("cloud vmdk from ghcr cache: %d MiB" % (dest.stat().st_size >> 20))
        return True
    return False


def build_appliance(work: pathlib.Path) -> pathlib.Path:
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)

    # 1. the official installed image -> raw. PREFER the ghcr mirror (avoids re-downloading 1.1 GiB
    #    every run); fall back to the vendor URL only when the mirror is absent.
    vmdk = work / ("omnios-%s.cloud.vmdk" % VERSION)
    if not (vmdk.exists() and vmdk.stat().st_size > 0):
        if not _ghcr_pull_vmdk(work, vmdk):
            fetch(CLOUD_URL, vmdk)
            say("NOTE: mirror this once with `push_many([('easyfsmod-omnios-cloud', vmdk)])` so later "
                "runs pull it from ghcr instead of the vendor.")
    raw = work / "omnios.raw"
    if not raw.exists():
        run(["qemu-img", "convert", "-O", "raw", str(vmdk), str(raw)], step="vmdk->raw")
    say("raw: %.0f MiB apparent" % (raw.stat().st_size / 1048576))

    # 2. serve the agent over qemu user-net: guest reaches 10.0.2.2:<httpport> = host loopback.
    http_port = _free_port()
    httpdir = work / "http"
    httpdir.mkdir(parents=True, exist_ok=True)
    fetch(AGENT_URL, httpdir / "easyvm-agent")
    agent_url = "http://10.0.2.2:%d/easyvm-agent" % http_port

    # 3. NoCloud seed (root password + agent install + SMF service + report-back URL)
    root_pw = os.environ.get("EASYVM_PASSWORD", "vmpass")
    report_url = "http://10.0.2.2:%d/report" % http_port
    seed = _build_seed(work, _user_data(root_pw, agent_url, report_url))

    import http.server
    import socketserver
    import threading
    diag_out = work / "guest-diag.txt"

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(httpdir), **k)

        def do_POST(self):                      # guest POSTs its diagnostic here
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n)
            diag_out.write_bytes(body)
            say("!!!! guest report received (%d bytes) -> %s" % (len(body), diag_out))
            print("----- GUEST DIAG -----\n" + body.decode(errors="replace") + "\n----- END -----",
                  flush=True)
            self.send_response(200); self.end_headers()

        def log_message(self, *a):              # quieter, but keep GETs of the agent visible
            say("%s %s" % (self.command, self.path))

    httpd = socketserver.TCPServer(("127.0.0.1", http_port), Handler)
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
                raise SystemExit("omnios: qemu exited early (%d)" % proc.returncode)
            if _agent_up(host_port):
                say("agent answered - cloud-init installed it")
                break
            time.sleep(5)
        else:
            tail = (work / "console.log").read_text(errors="replace")[-3000:]
            raise SystemExit("omnios: agent never answered within 2400s\n%s" % tail)
        # Verify the SMF service (autostart on reboot), not just the direct-run agent. The guest's
        # runcmd POSTs a report; if it does not prove SMF started the agent, this appliance would
        # come up WITHOUT an agent on the next boot - refuse to publish that.
        import time as _t
        for _ in range(60):
            if diag_out.exists() and b"SMF-HEALTH-OK" in diag_out.read_bytes():
                say("SMF-HEALTH-OK: agent autostarts on reboot (verified in guest report)")
                break
            _t.sleep(2)
        else:
            rep = diag_out.read_text(errors="replace") if diag_out.exists() else "(no report)"
            raise SystemExit(
                "omnios: the guest did not prove SMF autostart (no SMF-HEALTH-OK in report). The disk "
                "would boot WITHOUT an agent. SMF manifest/import still wrong:\n%s" % rep[-2500:])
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
