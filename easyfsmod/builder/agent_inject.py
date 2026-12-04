"""把 easyvm-agent 装进 appliance 的 root tree（纯文件写入，不 chroot、不启动 guest）。

debian  fs 工具（e2fsprogs/xfsprogs/btrfs-progs 等）由 pkgdistro 的 debian 构建阶段（已有的装包步骤）
        一并装进 tree；这里只拷 easyvm-agent(linux) + 写 systemd unit 并启用。
freebsd 拷 easyvm-agent(freebsd)，写 /etc/rc.local 启动（base 自带 newfs/zfs/makefs，无需装包）。

agent 二进制从 easydev-org/easyvm-agent 的 release 拉（固定 URL），缓存在 <work>。
"""
from __future__ import annotations

import os
import pathlib
import urllib.request

AGENT_INSTALL = "/usr/local/bin/easyvm-agent"
AGENT_PORT = 47590
# = THE REVERSE CHANNEL: -connect 10.0.2.2:<port> =======================================
#
# easyvm-agent v0.0.8+ has ONE transport: it DIALS OUT (`-connect host:port`) and speaks protocol v2.
# Under qemu user-net the guest reaches the host at 10.0.2.2 (slirp's host alias), so the unit bakes
# `-connect 10.0.2.2:47590`; the host runs ReverseAgentServer on 127.0.0.1:47590 (see easyfsmod.agent).
# `latest` is correct again — there is no HTTP-only build to avoid any more.
AGENT_RELEASE = os.environ.get("EASYFSMOD_AGENT_RELEASE", "latest")
RELEASE = ("https://github.com/easydev-org/easyvm-agent/releases/%s/download/" % AGENT_RELEASE)
# The address the guest dials: 10.0.2.2 is qemu user-net's host loopback alias.
AGENT_CONNECT = os.environ.get("EASYFSMOD_AGENT_CONNECT", "10.0.2.2:%d" % AGENT_PORT)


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
    """debian appliance 的 root tree：只写 easyvm-agent + systemd unit。

    fs 工具（e2fsprogs/xfsprogs/btrfs-progs/dosfstools/mtools/util-linux）由 pkgdistro 的 debian
    构建阶段的 packages 列表一并装进 tree（不再在这里 chroot）。这里纯文件写入 agent + unit。
    """
    # agent 二进制。
    binary = fetch_agent(work, "linux")
    bindst = root / AGENT_INSTALL.lstrip("/")
    bindst.parent.mkdir(parents=True, exist_ok=True)
    bindst.write_bytes(binary.read_bytes())
    bindst.chmod(0o755)
    # 3) systemd unit，放在 /usr/local/lib/systemd/system（systemd 搜索路径，debian/nixos 通用）。
    #    v2 反向通道：agent 主动 dial 10.0.2.2:<port>（host 的 ReverseAgentServer 在此监听）。
    unit = (
        "[Unit]\nDescription=easyvm-agent - reverse-channel agent for host-side disk editing\n"
        "After=network-online.target\nWants=network-online.target\n\n"
        "[Service]\nUser=root\n"
        "ExecStart=%s -connect %s\nRestart=always\nRestartSec=1\n\n"
        "[Install]\nWantedBy=multi-user.target\n" % (AGENT_INSTALL, AGENT_CONNECT))
    _write(root / "usr/local/lib/systemd/system/easyvm-agent.service", unit)
    wants = root / "usr/local/lib/systemd/system/multi-user.target.wants"
    wants.mkdir(parents=True, exist_ok=True)
    link = wants / "easyvm-agent.service"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to("/usr/local/lib/systemd/system/easyvm-agent.service")
    print("agent_inject: debian 已写入 agent", flush=True)


def inject_freebsd(root: pathlib.Path, work: pathlib.Path) -> None:
    """freebsd appliance：拷 agent + 用标准 rc.d 服务在开机启动（rc.conf xxx_enable=YES）。

    用 rc.d（和 sshd 同一机制），不用 rc.local——rc.local 在多用户末尾、时序不稳；rc.d 由 rc 按
    rc.conf 的 enable 启动，可靠。agent 启动时 echo 到 console，便于诊断。
    """
    binary = fetch_agent(work, "freebsd")
    bindst = root / AGENT_INSTALL.lstrip("/")
    bindst.parent.mkdir(parents=True, exist_ok=True)
    bindst.write_bytes(binary.read_bytes())
    bindst.chmod(0o755)

    rcscript = (
        "#!/bin/sh\n"
        "#\n"
        "# PROVIDE: easyvm_agent\n"
        "# REQUIRE: NETWORKING\n"
        "# KEYWORD: shutdown\n"
        "#\n"
        ". /etc/rc.subr\n"
        "name=\"easyvm_agent\"\n"
        "rcvar=\"easyvm_agent_enable\"\n"
        "\n"
        ": ${easyvm_agent_enable:=\"NO\"}\n"
        ": ${easyvm_agent_connect:=\"%s\"}\n"
        "\n"
        "command=\"%s\"\n"
        "command_args=\"-connect ${easyvm_agent_connect}\"\n"
        "start_cmd=\"easyvm_agent_start\"\n"
        "\n"
        "easyvm_agent_start()\n"
        "{\n"
        "    echo \"easyvm-agent: connecting ${easyvm_agent_connect}\" > /dev/console\n"
        "    /usr/sbin/daemon -f -p /var/run/easyvm_agent.pid \\\n"
        "        -o /var/log/easyvm-agent.log ${command} ${command_args}\n"
        "}\n"
        "\n"
        "load_rc_config $name\n"
        "run_rc_command \"$1\"\n" % (AGENT_CONNECT, AGENT_INSTALL))
    rcd = root / "usr/local/etc/rc.d/easyvm_agent"
    _write(rcd, rcscript, mode=0o755)

    rcc = root / "etc/rc.conf"
    t = rcc.read_text() if rcc.exists() else ""
    if "easyvm_agent_enable" not in t:
        rcc.parent.mkdir(parents=True, exist_ok=True)
        rcc.write_text(t + '\neasyvm_agent_enable="YES"\n')
    print("agent_inject: freebsd 已装 rc.d 服务 easyvm_agent（rc.conf 启用）", flush=True)


def inject_netbsd(root: pathlib.Path, work: pathlib.Path) -> None:
    """netbsd appliance：拷 agent + 用 NetBSD rc.d 服务在开机启动。

    NetBSD 的 rc 只跑 /etc/rc.d（不是 /usr/local/etc/rc.d），且 rcvar 就是服务名本身、rc.conf 里写
    `easyvm_agent=YES`（没有 FreeBSD 的 `_enable` 后缀）。用自定义 start_cmd 把 agent 放后台。
    """
    binary = fetch_agent(work, "netbsd")
    bindst = root / AGENT_INSTALL.lstrip("/")
    bindst.parent.mkdir(parents=True, exist_ok=True)
    bindst.write_bytes(binary.read_bytes())
    bindst.chmod(0o755)

    rcscript = (
        "#!/bin/sh\n"
        "#\n"
        "# PROVIDE: easyvm_agent\n"
        "# REQUIRE: NETWORKING\n"
        "#\n"
        ". /etc/rc.subr\n"
        "name=\"easyvm_agent\"\n"
        "rcvar=\"easyvm_agent\"\n"
        "\n"
        ": ${easyvm_agent:=NO}\n"
        ": ${easyvm_agent_connect:=%s}\n"
        "\n"
        "command=\"%s\"\n"
        "command_args=\"-connect ${easyvm_agent_connect}\"\n"
        "start_cmd=\"easyvm_agent_start\"\n"
        "\n"
        "easyvm_agent_start()\n"
        "{\n"
        "    echo \"easyvm-agent: connecting ${easyvm_agent_connect}\" > /dev/console\n"
        "    ${command} ${command_args} > /var/log/easyvm-agent.log 2>&1 &\n"
        "}\n"
        "\n"
        "load_rc_config $name\n"
        "run_rc_command \"$1\"\n" % (AGENT_CONNECT, AGENT_INSTALL))
    rcd = root / "etc/rc.d/easyvm_agent"
    _write(rcd, rcscript, mode=0o755)

    rcc = root / "etc/rc.conf"
    t = rcc.read_text() if rcc.exists() else ""
    if "easyvm_agent=" not in t:
        rcc.parent.mkdir(parents=True, exist_ok=True)
        rcc.write_text(t + '\neasyvm_agent="YES"\n')
    print("agent_inject: netbsd 已装 rc.d 服务 /etc/rc.d/easyvm_agent（rc.conf easyvm_agent=YES）",
          flush=True)


def inject_alpine(root: pathlib.Path, work: pathlib.Path) -> None:
    """alpine appliance：拷 agent + 写 OpenRC 服务（/etc/init.d/easyvm-agent）+ 加入默认 runlevel。

    与 debian 的 systemd unit 同一个意思：开机由 init 拉起 agent 的 v2 反向通道（dial 10.0.2.2）。
    OpenRC 的 runlevel 是 /etc/runlevels/default/ 里的符号链接，指向 /etc/init.d/ 的服务脚本。
    """
    binary = fetch_agent(work, "linux")   # linux/amd64 静态 Go 二进制，在 musl/alpine 上直接跑
    bindst = root / AGENT_INSTALL.lstrip("/")
    bindst.parent.mkdir(parents=True, exist_ok=True)
    bindst.write_bytes(binary.read_bytes())
    bindst.chmod(0o755)

    script = (
        "#!/sbin/openrc-run\n"
        "# easyvm-agent: v2 reverse channel; the agent DIALS 10.0.2.2:%(port)d (host ReverseAgentServer).\n"
        "name=\"easyvm-agent\"\n"
        "description=\"easyvm-agent (reverse channel) for host-side disk editing\"\n"
        "command=\"%(agent)s\"\n"
        "command_args=\"-connect %(connect)s\"\n"
        "command_background=true\n"
        "pidfile=\"/run/easyvm-agent.pid\"\n"
        "output_log=\"/var/log/easyvm-agent.log\"\n"
        "error_log=\"/var/log/easyvm-agent.log\"\n"
        "depend() { need net; after firewall; }\n"
    ) % {"port": AGENT_PORT, "agent": AGENT_INSTALL, "connect": AGENT_CONNECT}
    initd = root / "etc/init.d/easyvm-agent"
    _write(initd, script, mode=0o755)

    default = root / "etc/runlevels/default"
    default.mkdir(parents=True, exist_ok=True)
    link = default / "easyvm-agent"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to("/etc/init.d/easyvm-agent")
    print("agent_inject: alpine 已装 OpenRC 服务 easyvm-agent（default runlevel）", flush=True)
