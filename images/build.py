#!/usr/bin/env python3
"""images/build.py — 从 easyvm-microvm 的 minimal 盘造一个 easyeditfs appliance 镜像。

    python3 images/build.py --appliance debian  --work /work
    python3 images/build.py --appliance freebsd --work /work

做什么：
  1. 从 ghcr 拉 microvm 的 minimal 盘（rootfs-<appliance>-minimal-disk）和内核（linux 用
     microvm-bzImage；freebsd 用 freebsd-kern.bin）。
  2. 用 qemu user-net 启动它：宿主起一个 HTTP 服务供安装脚本，guest 通过 10.0.2.2 拉取。
  3. 安装脚本在 guest 里（root）装 easyvm-agent + 文件系统工具，写开机 unit 并启用，然后关机。
  4. 把改好的盘压成 .zst 发布（CI 里 push 到 ghcr：easyeditfs-<appliance>-disk / -kernel）。

关键：这一步是「一次性准备 appliance」，用 user-net + HTTP 把脚本送进 guest，因为此时 guest 里还
没有 agent（正是要装的）。安装完、agent 启用后，日常改盘就用 agent，不再需要这套。
"""
from __future__ import annotations

import argparse
import http.server
import os
import pathlib
import socketserver
import subprocess
import sys
import threading
import time

MACHINE = "microvm,accel=kvm:tcg,acpi=on,pic=on,rtc=on,pcie=off,graphics=off"

# 每个 appliance 的：源盘 tag、内核 tag/文件名、qemu append、把脚本送进 guest 的命令。
# guest 经 user-net 的 10.0.2.2 访问宿主；宿主 HTTP 端口固定 8791。
HOST_SERVE_PORT = 8791
SPECS = {
    "debian": {
        "disk_tag": "rootfs-debian-minimal-disk",
        "kernel_tag": "microvm-bzImage",
        "kernel_name": "microvm-bzImage",
        "append": "console=ttyS0 root=/dev/vda rw rootfstype=ext4",
        "family": "systemd",
    },
    "freebsd": {
        "disk_tag": "rootfs-freebsd-minimal-disk",
        "kernel_tag": "freebsd-kern.bin",
        "kernel_name": "freebsd-kern.bin",
        "append": "console=ttyS0 root=/dev/vda rw",
        "family": "rc",
    },
}


def say(m):
    print("images: %s" % m, flush=True)


def run(argv, **kw):
    say("$ %s" % " ".join(str(a) for a in argv[:6]))
    r = subprocess.run([str(a) for a in argv], capture_output=True, text=True, **kw)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-20:]
        raise SystemExit("失败(%d): %s\n%s" % (r.returncode, " ".join(map(str, argv[:4])), "\n".join(tail)))
    return r.stdout


def pull(tag: str, dest: pathlib.Path, token: str):
    from easyvm.oci import Registry
    repo = os.environ.get("EASYVM_PUBLISH_REPOSITORY", "easydev-org/easyvm-microvm")
    Registry("ghcr.io", repo, token=token).pull(tag, dest)


def install_script(appliance: str, token: str) -> str:
    """guest 里以 root 执行的安装脚本：装 easyvm-agent + fs 工具 + 开机的 unit。"""
    agent_url = ("https://github.com/easydev-org/easyvm-agent/releases/latest/download/"
                 + ("easyvm-agent-linux-amd64" if appliance == "debian" else "easyvm-agent-freebsd-amd64"))
    if appliance == "debian":
        return f"""#!/bin/sh
set -ux
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends e2fsprogs xfsprogs btrfs-progs dosfstools mtools util-linux curl ca-certificates
curl -fsSL {agent_url} -o /usr/local/bin/easyvm-agent
chmod 0755 /usr/local/bin/easyvm-agent
mkdir -p /usr/local/lib/systemd/system/multi-user.target.wants
cat >/usr/local/lib/systemd/system/easyvm-agent.service <<'UNIT'
[Unit]
Description=easyvm-agent
After=network.target
[Service]
User=root
Environment=AGENT_PORT=47590
ExecStart=/usr/local/bin/easyvm-agent -port 47590
Restart=always
[Install]
WantedBy=multi-user.target
UNIT
ln -sf /usr/local/lib/systemd/system/easyvm-agent.service /usr/local/lib/systemd/system/multi-user.target.wants/easyvm-agent.service
sync
echo EASYEDITFS-IMAGE-READY > /dev/console
systemctl poweroff || poweroff || true
"""
    else:  # freebsd
        return f"""#!/bin/sh
set -ux
env ASSUME_ALWAYS_YES=yes pkg bootstrap -y || true
env ASSUME_ALWAYS_YES=yes pkg install -y curl ca_root_nss || true
fetch -o /usr/local/bin/easyvm-agent {agent_url} || curl -fsSL {agent_url} -o /usr/local/bin/easyvm-agent
chmod 0755 /usr/local/bin/easyvm-agent
cat >>/etc/rc.local <<'RC'
AGENT_PORT=47590 /usr/local/bin/easyvm-agent -port 47590 >/var/log/easyvm-agent.log 2>&1 &
RC
chmod 0755 /etc/rc.local
sync; sync; sync
echo EASYEDITFS-IMAGE-READY > /dev/console
sleep 1; shutdown -p now || poweroff || true
"""


class _Handler(http.server.BaseHTTPRequestHandler):
    body = b""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *a):
        pass


def serve_once(script: str):
    _Handler.body = script.encode()
    httpd = socketserver.TCPServer(("0.0.0.0", HOST_SERVE_PORT), _Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--appliance", required=True, choices=["debian", "freebsd"])
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    a = ap.parse_args()
    work = pathlib.Path(a.work)
    work.mkdir(parents=True, exist_ok=True)
    spec = SPECS[a.appliance]
    token = os.environ.get("GITHUB_TOKEN", "")

    raw = work / ("easyeditfs-%s.raw" % a.appliance)
    kernel = work / spec["kernel_name"]
    if not raw.exists():
        packed = work / (spec["disk_tag"] + ".raw.zst")
        say("拉 %s" % spec["disk_tag"])
        pull(spec["disk_tag"], packed, token)
        run(["zstd", "-d", "-q", "-f", "--sparse", packed, "-o", raw])
    if not kernel.exists():
        say("拉内核 %s" % spec["kernel_tag"])
        pull(spec["kernel_tag"], kernel, token)

    script = install_script(a.appliance, token)
    httpd = serve_once(script)
    say("宿主机在 :%d 供安装脚本" % HOST_SERVE_PORT)

    # guest 里：经 user-net 拉脚本并执行。用一个 systemd/rc 的启动命令？——最小盘里没有我们的一次性
    # 单元。所以这里不靠 guest 自启动脚本，而是：让 guest 启动后由宿主 SSH 进去跑 curl|sh。但最小盘
    # 有 sshd（vmuser/admin1）。用 qemu user-net 的 hostfwd 把 guest:22 转发到宿主端口，再 ssh 执行。
    ssh_port = 2222
    console = work / ("%s-console.log" % a.appliance)
    argv = [
        "qemu-system-x86_64", "-machine", MACHINE.replace("kvm:tcg", os.environ.get("EASYEDITFS_ACCEL", "kvm:tcg")),
        "-cpu", "max", "-smp", "4", "-m", "2048",
        "-serial", "file:%s" % console, "-display", "none",
        "-drive", "file=%s,if=none,format=raw,discard=unmap,id=appl" % raw,
        "-device", "virtio-blk-device,drive=appl",
        "-netdev", "user,id=n0,hostfwd=tcp:127.0.0.1:%d-:22" % ssh_port,
        "-device", "virtio-net-device,netdev=n0",
        "-kernel", str(kernel), "-append", spec["append"],
    ]
    say("启动 appliance（装 agent）")
    proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        _wait_and_install(a.appliance, console, ssh_port, script, work)
    finally:
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=10)
        httpd.shutdown()

    # 发布：压缩
    allocated = raw.stat().st_blocks * 512 / 1048576
    say("压缩 %s (%.0f MiB) -> .zst" % (raw.name, allocated))
    packed = raw.with_name(raw.name + ".zst")
    run(["zstd", "-T0", "-12", "-q", "-f", "-o", packed, raw])
    say("完成：%s (%d MiB 上线)" % (packed.name, packed.stat().st_size >> 20))
    return 0


def _wait_and_install(appliance: str, console: pathlib.Path, ssh_port: int, script: str, work: pathlib.Path):
    """等 guest 起来、sshd 可连，然后 ssh 进去执行安装脚本（脚本里最后会关机）。"""
    import socket
    deadline = time.time() + 600
    while time.time() < deadline:
        try:
            s = socket.create_connection(("127.0.0.1", ssh_port), timeout=3)
            s.close()
            break
        except OSError:
            time.sleep(3)
    else:
        tail = console.read_text(errors="replace")[-2000:] if console.exists() else "(无)"
        raise SystemExit("guest sshd 未就绪。console:\n%s" % tail)

    # 安装脚本已在宿主 :8791，guest 用 10.0.2.2 访问。ssh 用 vmuser/admin1（最小盘的账号）。
    remote = "curl -fsSL http://10.0.2.2:%d/ | sh" % HOST_SERVE_PORT
    ssh = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
           "-o", "ConnectTimeout=10", "-p", str(ssh_port),
           "-o", "PasswordAuthentication=yes"]
    # 需要 sshpass 或密钥。用 sshpass if available.
    pw = os.environ.get("EASYEDITFS_SSH_PASS", "admin1")
    cmd = ssh + ["vmuser@127.0.0.1", remote]
    if _which("sshpass"):
        cmd = ["sshpass", "-p", pw] + cmd
    say("ssh 进 guest 执行安装")
    run(cmd)
    say("guest 已在安装后关机")


def _which(x):
    import shutil
    return shutil.which(x)


if __name__ == "__main__":
    sys.exit(main())