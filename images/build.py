#!/usr/bin/env python3
"""images/build.py — 从 vendor tree 构建 easyfsmod 的 appliance 镜像（debian / freebsd）。

    python3 images/build.py --appliance debian  --work /work
    python3 images/build.py --appliance freebsd --work /work

这是「从头搬运 microvm 的 debian/freebsd 流程」——完全离线构建（没有 guest 启动、没有 ssh）：
  debian   解 LXC debian tree → chroot apt 装 e2fsprogs/xfsprogs/btrfs-progs → 写 easyvm-agent +
           systemd unit → mke2fs 成 128 GiB 稀疏 ext4。
  freebsd  下 FreeBSD release sets → makefs(UFS2, 用 FreeBSD toolchain 的 makefs) → 写 easyvm-agent
           + rc.local → 稀疏化到 128 GiB。

产物（CI 推 ghcr）：
  easyfsmod-debian-disk  / easyfsmod-debian-kernel (microvm-bzImage)
  easyfsmod-freebsd-disk / easyfsmod-freebsd-kernel (freebsd-kern.bin)
"""
from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from easyfsmod.builder import pkgdistro, freebsd  # noqa: E402


def say(m):
    print("images: %s" % m, flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--appliance", required=True, choices=["debian", "freebsd"])
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    a = ap.parse_args()
    work = pathlib.Path(a.work)
    work.mkdir(parents=True, exist_ok=True)

    if a.appliance == "debian":
        say("构建 debian appliance（chroot apt + 注入 agent + mke2fs）")
        # pkgdistro.build 走 debian 分支：解 tree → apt → configure_guest → inject_debian → mke2fs。
        os.environ["DISTRO"] = "debian"
        pkgdistro.build(work, "debian")
        # 产物：rootfs.qcow2（pkgdistro 命名）→ 我们的 easyfsmod-debian 盘。压成稀疏 raw.zst。
        qcow2 = work / "debian.qcow2"
        raw = work / "easyfsmod-debian.raw"
        subprocess.run(["qemu-img", "convert", "-f", "qcow2", "-O", "raw", "-S", "0",
                        str(qcow2), str(raw)], check=True)
        packed = raw.with_name(raw.name + ".zst")
        subprocess.run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(raw)], check=True)
        say("debian 完成：%s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    else:
        say("构建 freebsd appliance（sets + toolchain makefs + 注入 agent）")
        # freebsd.main 走 sets → configure → inject_freebsd → makefs → sparse → freebsd.raw.zst。
        # 它需要 FreeBSD toolchain 的 makefs（CI 里先跑 freebsd-toolchain.py --work）。
        rc = freebsd.main()
        if rc != 0:
            raise SystemExit("freebsd 构建失败 (%d)" % rc)
        # freebsd.main 产出 freebsd.raw.zst；改名成 easyfsmod-freebsd.raw.zst。
        src = work / "freebsd.raw.zst"
        dst = work / "easyfsmod-freebsd.raw.zst"
        if src.exists() and src != dst:
            src.rename(dst)
        say("freebsd 完成：%s" % dst.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())