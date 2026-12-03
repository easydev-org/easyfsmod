"""把 easyvm-agent 和文件系统工具装进 appliance 的 root tree（构建期，chroot/离线，不启动 guest）。

debian / freebsd 两条：
  debian  root 里 apt 装 e2fsprogs/xfsprogs/btrfs-progs，拷 easyvm-agent(linux)，写
          /usr/local/lib/systemd/system/easyvm-agent.service 并在 multi-user.target.wants 里启用。
  freebsd 拷 easyvm-agent(freebsd)，写 /etc/rc.local 启动（base 已自带 newfs/zfs/makefs，无需装包）。

agent 二进制从 easydev-org/easyvm-agent 的 release 拉（固定 URL），缓存在 <work>。
"""
from __future__ import annotations

import os
import pathlib
import urllib.request

AGENT_INSTALL = "/usr/local/bin/easyvm-agent"
AGENT_PORT = 47590
RELEASE = ("https://github.com/easydev-org/easyvm-agent/releases/latest/download/")


def fetch_agent(work: pathlib.Path, goos: str) -> pathlib.Path:
    """拉对应平台的 easyvm-agent 静态二进制到 <work>，返回路径（有缓存）。"""
    dest = work / ("easyvm-agent-%s-amd64" % goos)
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    url = RELEASE + ("easyvm-agent-%s-amd64" % goos) + (".exe" if goos == "windows" else "")
    print("agent_inject: 拉 %s" % url, flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "easyfsmod"})
    with urllib.request.urlopen(req, timeout=180) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    dest.chmod(0o755)
    return dest


def _write(path: pathlib.Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.exists():
        path.unlink()
    path.write_text(text)
    path.chmod(mode)


def inject_debian(root: pathlib.Path, work: pathlib.Path) -> None:
    """debian appliance 的 root tree：装文件系统工具 + easyvm-agent + systemd unit。

    = fs 工具在“造镜像”时一次装好，运行时不现装 ==========================================
    e2fsprogs/xfsprogs/btrfs-progs/dosfstools/mtools/util-linux 是 appliance 的本职工具：
    mkfs/mount 目标盘靠它们。在构建期 chroot apt 一次装进镜像，开箱即用——运行时不再 apt 现装
    （现装依赖 guest 联网、慢、且可能失败，MEASURED：每次起 appliance 都装 xfsprogs 是浪费）。
    """
    # 1) 文件系统工具（构建期 chroot apt，CI 容器是 root 且有网络）。
    from easyvm.rootfs import chroot
    try:
        chroot(root, ["/bin/sh", "-c",
                      "export DEBIAN_FRONTEND=noninteractive; apt-get update -y >/dev/null 2>&1; "
                      "apt-get install -y --no-install-recommends "
                      "e2fsprogs xfsprogs btrfs-progs dosfstools mtools util-linux"],
               step="apt 装 fs 工具")
        print("agent_inject: debian 已装 fs 工具", flush=True)
    except Exception as e:  # noqa: BLE001 - 装失败就明确报，不静默
        raise SystemExit("debian appliance 装 fs 工具失败: %s" % e)
    # 2) agent 二进制。
    binary = fetch_agent(work, "linux")
    bindst = root / AGENT_INSTALL.lstrip("/")
    bindst.parent.mkdir(parents=True, exist_ok=True)
    bindst.write_bytes(binary.read_bytes())
    bindst.chmod(0o755)
    # 3) systemd unit，放在 /usr/local/lib/systemd/system（systemd 搜索路径，debian/nixos 通用）。
    unit = (
        "[Unit]\nDescription=easyvm-agent - HTTP agent for host-side disk editing\n"
        "After=network.target\n\n"
        "[Service]\nUser=root\nEnvironment=AGENT_PORT=%d\n"
        "ExecStart=%s -port %d\nRestart=always\nRestartSec=1\n\n"
        "[Install]\nWantedBy=multi-user.target\n" % (AGENT_PORT, AGENT_INSTALL, AGENT_PORT))
    _write(root / "usr/local/lib/systemd/system/easyvm-agent.service", unit)
    wants = root / "usr/local/lib/systemd/system/multi-user.target.wants"
    wants.mkdir(parents=True, exist_ok=True)
    link = wants / "easyvm-agent.service"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to("/usr/local/lib/systemd/system/easyvm-agent.service")
    print("agent_inject: debian 已写入 agent", flush=True)


def inject_freebsd(root: pathlib.Path, work: pathlib.Path) -> None:
    """freebsd appliance 的 root tree：拷 agent + rc.local 启动（newfs/zfs/makefs 在 base）。"""
    binary = fetch_agent(work, "freebsd")
    bindst = root / AGENT_INSTALL.lstrip("/")
    bindst.parent.mkdir(parents=True, exist_ok=True)
    bindst.write_bytes(binary.read_bytes())
    bindst.chmod(0o755)
    rc = root / "etc/rc.local"
    prev = rc.read_text() if rc.exists() else "#!/bin/sh\n"
    if "easyvm-agent" not in prev:
        body = prev if prev.startswith("#!") else "#!/bin/sh\n" + prev
        body += ("AGENT_PORT=%d %s -port %d >/var/log/easyvm-agent.log 2>&1 &\n"
                 % (AGENT_PORT, AGENT_INSTALL, AGENT_PORT))
        _write(rc, body, mode=0o755)
    else:
        _write(rc, prev, mode=0o755)
    # 确保 rc 跑 rc.local（NetBSD 需 rc_local=YES；FreeBSD 只要可执行）。
    rcc = root / "etc/rc.conf"
    t = rcc.read_text() if rcc.exists() else ""
    if 'rc_local="YES"' not in t and "rc_local=YES" not in t:
        rcc.parent.mkdir(parents=True, exist_ok=True)
        rcc.write_text(t + '\nrc_local="YES"\n')
    print("agent_inject: freebsd 已装 agent（rc.local）", flush=True)