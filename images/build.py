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

from easyfsmod.builder import freebsd  # noqa: E402


def say(m):
    print("images: %s" % m, flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--appliance", required=True, choices=["debian", "freebsd", "netbsd", "alpine"])
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    a = ap.parse_args()
    work = pathlib.Path(a.work)
    work.mkdir(parents=True, exist_ok=True)

    if a.appliance == "debian":
        say("构建 debian appliance（解 LXC tree + 写文件 + agent + mke2fs，无 chroot/无 boot）")
        from easyfsmod.builder.appliance_debian import build_debian_appliance
        build_debian_appliance(work)
    elif a.appliance == "alpine":
        say("构建 alpine appliance（minirootfs + chroot apk 装 fs 工具 + agent + mke2fs + slim）")
        from easyfsmod.builder.appliance_alpine import build_alpine_appliance
        packed = build_alpine_appliance(work)
        dst = work / "easyfsmod-alpine.raw.zst"
        if packed.exists() and packed != dst:
            packed.rename(dst)
        say("alpine 完成：%s" % dst.name)
    elif a.appliance == "netbsd":
        from easyfsmod.builder import netbsd as _nb
        if os.environ.get("EASYFSMOD_NETBSD_RESCUE", "").lower() in ("1", "yes", "true"):
            say("netbsd rescue-only（kernel + /rescue + 最小 /etc + agent）")
            packed = _nb.build_rescue_appliance(work)
        else:
            say("构建 netbsd appliance（sets + toolchain makefs + 注入 agent）")
            packed = _nb.build_appliance(work)
        dst = work / "easyfsmod-netbsd.raw.zst"
        if packed.exists() and packed != dst:
            packed.rename(dst)
        say("netbsd 完成：%s" % dst.name)
    else:
        say("构建 freebsd appliance（sets + toolchain makefs + 注入 agent）")
        from easyfsmod.builder import freebsd as _fb
        if os.environ.get("EASYFSMOD_FREEBSD_RESCUE", "").lower() in ("1", "yes", "true"):
            say("rescue-only（kernel + /rescue + 最小 /etc + agent）")
            packed = _fb.build_rescue_appliance(work)
        else:
            packed = _fb.build_appliance(work)
        dst = work / "easyfsmod-freebsd.raw.zst"
        if packed.exists() and packed != dst:
            packed.rename(dst)
        say("freebsd 完成：%s" % dst.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())