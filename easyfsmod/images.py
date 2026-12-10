"""easyfsmod.images — 按目标文件系统选 appliance，并用本地的 appliance 盘 + 内核启动它。

    debian    ext4, xfs, btrfs     自带 e2fsprogs + easyvm-agent（xfsprogs/btrfs-progs 运行时装）
    freebsd   ufs, ufs2, zfs       自带 newfs/zpool/zfs + easyvm-agent

= 只认本地文件，不去 ghcr 拉 =============================================================
easyfsmod 是库/工具，启动 appliance 只需要“一个 appliance 盘 + 一个内核”的本地路径。盘从哪来是
**部署期的事**（运行时镜像已内置；或用户自己准备），不是库的职责——所以这里不依赖 easyvm-client、
不联网拉 OCI，只按 fs 找本地文件。

目录约定（EASYFSMOD_APPLIANCE_DIR，默认运行时镜像里 /opt/easyfsmod）：
    <dir>/debian/easyfsmod-debian.raw   和  <dir>/debian/vmlinuz
    <dir>/freebsd/easyfsmod-freebsd.raw 和  <dir>/freebsd/kernel
"""
from __future__ import annotations

import os
import pathlib

# fs -> (appliance, 内核文件名, append 行)
IMAGES = {
    "ext4":  ("debian",  "vmlinuz", "console=ttyS0 root=/dev/vda rw rootfstype=ext4"),
    "xfs":   ("debian",  "vmlinuz", "console=ttyS0 root=/dev/vda rw rootfstype=ext4"),
    "btrfs": ("debian",  "vmlinuz", "console=ttyS0 root=/dev/vda rw rootfstype=ext4"),
    # FreeBSD 用 PVH 内核直接启动，根用 vtbd0（virtio-blk 的 FreeBSD 名），控制台是 comconsole。
    # （Linux 的 root=/dev/vda console=ttyS0 写法 FreeBSD 不认，会停在 mountroot> 提示符。）
    "ufs":   ("freebsd", "kernel",  "console=comconsole vfs.root.mountfrom=ufs:/dev/vtbd0"),
    "ufs2":  ("freebsd", "kernel",  "console=comconsole vfs.root.mountfrom=ufs:/dev/vtbd0"),
    "zfs":   ("freebsd", "kernel",  "console=comconsole vfs.root.mountfrom=ufs:/dev/vtbd0"),
    # NetBSD 同样 microvm + PVH 直启，virtio-blk 叫 ld0（根）/ ld1（目标），控制台 console=com。
    "ffs":   ("netbsd",  "kernel",  "root=ld0a console=com rw"),
    "ffs2":  ("netbsd",  "kernel",  "root=ld0a console=com rw"),
    # illumos(OmniOS) 用 q35+OVMF 从盘自引导（无 kernel/无 -append）。独立命名避免与 FreeBSD 的
    # zfs/ufs 冲突；omnios appliance 用 illumos 自己的 zpool/zfs/ufs 工具。
    "illumos-zfs": ("omnios", "", ""),
    "illumos-ufs": ("omnios", "", ""),
    # OpenBSD 用 q35+OVMF 从盘自引导（无 kernel）。根用 OpenBSD 自己的 newfs(FFS 4.2BSD)。
    "openbsd-ffs": ("openbsd", "", ""),
    # Oracle Solaris 11.4 用 q35+OVMF 从盘自引导（ZFS rpool 根）。appliance 盘是完整 Solaris 系统，
    # 带 zpool/zfs/zdb/format 等原生工具。注意：Solaris 的 vtionet 驱动不认 qemu virtio-net-pci，
    # 所以 launch.py 对 solaris 用 e1000 网卡（见 Appliance(nic=...)）。
    "solaris-zfs": ("solaris", "", ""),
    "solaris-ufs": ("solaris", "", ""),
    # APFS 用「最小 macOS Recovery 启动盘」当 appliance（q35 + OpenCore + OVMF + AppleSMC）。
    # Recovery 只做一件事：同步 mount 已有 APFS 卷 → 起 darwin agent → host 用 file 读写。
    # 它不是安装流程（不做 startosinstall / erase），只是一个最小的 macOS 用户态。
    "apfs": ("macos", "", ""),
    # alpine appliance: the same fs work as debian (ext4/xfs/btrfs) but on a ~10x smaller root
    # (minirootfs + busybox/openrc + musl). Same microvm kernel + append; only the root disk differs.
    # Opt into it with the `-alpine` fs aliases.
    "ext4-alpine":  ("alpine", "vmlinuz", "console=ttyS0 root=/dev/vda rw rootfstype=ext4"),
    "xfs-alpine":   ("alpine", "vmlinuz", "console=ttyS0 root=/dev/vda rw rootfstype=ext4"),
    "btrfs-alpine": ("alpine", "vmlinuz", "console=ttyS0 root=/dev/vda rw rootfstype=ext4"),
}


def image_for(fs: str) -> dict:
    """fs -> appliance 标识 + append；不碰文件（路径由 appliance_paths 给）。"""
    fs = fs.lower()
    if fs not in IMAGES:
        raise SystemExit("easyfsmod: no appliance for fs %r; known: %s"
                         % (fs, ", ".join(sorted(IMAGES))))
    appliance, kern_name, append = IMAGES[fs]
    return {"appliance": appliance, "kernel_name": kern_name, "append": append}


def macos_asset_paths(work: pathlib.Path | str | None = None) -> dict[str, pathlib.Path]:
    """Locate the macOS appliance assets (recovery.dmg / boot.img / macos.rom / macos.vars / agent).

    Looked up the same way as other appliances: <work>/macos/, then $EASYFSMOD_APPLIANCE_DIR/macos/.
    Unlike the single-disk appliances this is a SET of files; a missing one is named so the deployment
    can be fixed (the runtime :macos image carries all of them under /opt/easyfsmod/macos).
    """
    from .macos import ASSETS
    roots = []
    if work is not None:
        roots.append(pathlib.Path(work) / "macos")
    env = os.environ.get("EASYFSMOD_APPLIANCE_DIR")
    if env:
        roots.append(pathlib.Path(env) / "macos")
    # publish name in ASSETS is `macos.vars.template`; on disk the runtime image may carry `macos.vars`.
    disk_names = {"macos.vars.template": ("macos.vars", "macos.vars.template")}
    for r in roots:
        found: dict[str, pathlib.Path] = {}
        for logical in ASSETS:
            names = disk_names.get(logical, (logical,))
            for n in names:
                if (r / n).exists():
                    # 统一暴露为磁盘上的真名（launch 用 `macos.vars`，不是发布名 `.template`）。
                    found[n] = r / n
                    break
        # the plausible minimum: recovery + boot + rom + vars + agent
        if all(any(k in found for k in disk_names.get(lg, (lg,))) for lg in ASSETS):
            return found
    raise SystemExit(
        "easyfsmod: 找不到 macOS appliance 资产（查过 %s）。\n"
        "需要 recovery.dmg / boot.img / macos.rom / macos.vars / easyvm-agent-macos-amd64，"
        "运行时 :macos 镜像已内置到 $EASYFSMOD_APPLIANCE_DIR/macos/。" %
        ", ".join(str(r) for r in roots))


def appliance_paths(appliance: str, work: pathlib.Path | str | None = None) -> tuple[pathlib.Path, pathlib.Path]:
    """返回本地的 (appliance 盘, 内核) 路径。只找本地，不联网。

    查找顺序：
      1) <work>/<appliance>/...  （调用方临时放处）
      2) $EASYFSMOD_APPLIANCE_DIR/<appliance>/...  （运行时镜像内置）
    都给不出就报错，提示“需要本地 appliance 盘+内核”（部署期提供，不由库拉取）。
    """
    kern_name = "vmlinuz" if appliance in ("debian", "alpine") else "kernel"
    raw_name = "easyfsmod-%s.raw" % appliance
    # firmware appliances (openbsd/illumos/omnios/solaris/macos) have NO kernel artifact: the appliance
    # disk carries its own bootloader (or, for macos, is a patched Recovery booted by OpenCore+OVMF).
    needs_kernel = appliance not in ("openbsd", "illumos", "omnios", "solaris", "macos")
    roots = []
    if work is not None:
        roots.append(pathlib.Path(work) / appliance)
    env = os.environ.get("EASYFSMOD_APPLIANCE_DIR")
    if env:
        roots.append(pathlib.Path(env) / appliance)
    for r in roots:
        raw, kern = r / raw_name, r / kern_name
        have_raw = raw.exists()
        have_kern = kern.exists() if needs_kernel else True
        if have_raw and have_kern:
            return raw, (kern if needs_kernel else None)
        # 压缩盘（*_appliance.raw.zst）：运行时镜像里 freebsd 盘是稀疏 128G，直接 COPY 进 docker
        # 会把稀疏洞实体化成巨大体积；所以镜像里放 .zst（~200MiB），这里首次使用时解压到 <work>。
        zst = r / (raw_name + ".zst")
        if zst.exists() and have_kern:
            out = pathlib.Path(work or os.environ.get("EASYFSMOD_WORK", "/tmp")) / appliance
            out.mkdir(parents=True, exist_ok=True)
            target = out / raw_name
            if not target.exists():
                import subprocess
                subprocess.run(["zstd", "-d", "-q", "-f", "--sparse", str(zst), "-o", str(target)],
                               check=True)
            return target, (kern if needs_kernel else None)
    raise SystemExit(
        "easyfsmod: 找不到 %s appliance 的本地盘/内核（查过 %s）。\n"
        "appliance 盘与内核是部署期提供的（运行时镜像已内置到 $EASYFSMOD_APPLIANCE_DIR），"
        "easyfsmod 不联网拉取。" % (appliance, ", ".join(str(r) for r in roots) or "(无路径)"))