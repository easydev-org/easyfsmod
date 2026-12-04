"""从 LXC debian rootfs 造 easyfsmod 的 debian appliance——纯文件写入，不 chroot、不启动 guest。

    build_debian_appliance(work) -> work/easyfsmod-debian.raw（128 或 8 GiB 稀疏 ext4）

= 只做四件事，全部是“写文件” ==========================================================
  1. 解 LXC debian rootfs（自带 apt、systemd、e2fsprogs /sbin/mkfs.ext4、网络栈）。
  2. 写网络：qemu user-net 给的 DHCP（[Match] Type=ether, DHCP=yes）+ resolv.conf(10.0.2.3) +
     hostname + 真实 machine-id。
  3. 注入 easyvm-agent 二进制 + systemd unit（agent_inject.inject_debian）。
  4. mke2fs -d 成 ext4 稀疏盘。

= 不装任何包 ==========================================================================
debian rootfs 自带 e2fsprogs（mkfs.ext4）。btrfs/xfs 的 mkfs 工具不预装——appliance 第一次用某 fs 时
由 agent 在 guest 里 apt 装一次，写进 appliance 盘（本盘 rw），之后复用（见 editor._ensure_mkfs_tool）。
这样造镜像是纯文件写入（无 chroot、无 boot、无 daemon），且运行时不重复装。
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import uuid

from easyvm.rootfs import mke2fs_image, unpack_image
from .guestcfg import fetch_tarball, lxc_rootfs_url
from .agent_inject import inject_debian


def say(m):
    print("appliance_debian: %s" % m, flush=True)


def _put(path: pathlib.Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.exists():
        path.unlink()
    path.write_text(text)
    path.chmod(mode)


def build_debian_appliance(work: pathlib.Path, *, size_mb: int | None = None) -> pathlib.Path:
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    tree = work / "root"
    # 1) 解 LXC debian rootfs（与 microvm 同一上游）。
    if not (tree / "etc/os-release").exists():
        if tree.exists():
            import shutil
            shutil.rmtree(tree)
        img = work / "rootfs.tar"
        url = lxc_rootfs_url("debian", "trixie", variant="default")
        if not img.exists():
            fetch_tarball(url, img)
        unpack_image(img, tree)
        say("解包 debian/trixie -> %s" % tree)

    # 2) 网络：qemu user-net（DHCP 10.0.2.x）+ DNS 10.0.2.3。
    _put(tree / "etc/systemd/network/10-easyvm.network",
         "[Match]\nType=ether\n\n[Network]\nDHCP=yes\n")
    # 中和发行版自带的 eth0.network（若强绑别的名），让我们的 DHCP 生效。
    _put(tree / "etc/systemd/network/eth0.network",
         "[Match]\nType=ether\n\n[Network]\nDHCP=yes\n")
    _put(tree / "etc/resolv.conf", "nameserver 10.0.2.3\nnameserver 1.1.1.1\n")
    _put(tree / "etc/hostname", "easyfsmod\n")
    _put(tree / "etc/machine-id", uuid.uuid4().hex + "\n")

    # 3) agent 二进制 + unit（纯文件）。
    inject_debian(tree, work)

    # 3.5) 精简：删掉与「文件系统读写/挂载」无关的大目录（locale/doc/man/udev/apt 缓存/编辑器…）。
    # appliance 只跑 agent + mkfs/mount，这些字节从不被触碰；删后 makefs 的盘与 zst 都显著变小。
    # 见 easyfsmod.slim（一次删除一处，e2e 是反向证明）。
    from ..slim import slim_and_report
    slim_and_report(tree, "debian")

    # 4) mke2fs 成稀疏 ext4。appliance 只需几 GiB（fs 工具运行时装，ext4 base 自带）。
    size = size_mb or int(os.environ.get("EASYFSMOD_APPLIANCE_MB", "8192"))
    raw = work / "easyfsmod-debian.raw"
    mke2fs_image(tree, raw, size_mb=size)
    say("mke2fs: %s (%d MiB)" % (raw.name, size))

    # 压缩成 .zst（稀疏，线上小）。
    packed = raw.with_name(raw.name + ".zst")
    subprocess.run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(raw)], check=True)
    raw.unlink()
    say("完成：%s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed