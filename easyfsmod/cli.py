"""easyfsmod.cli — 命令行入口。

    # 编辑一个已存在的 ext4 盘：挂载、列目录、写文件、读回、输出稀疏 raw
    easyfsmod --fs ext4 --source disk.qcow2 --output out.raw \
        --op 'ls /etc' --op 'cat /etc/hostname' \
        --put ./motd:/etc/motd

    # 新建一个 zfs 盘：mkfs 后挂载并放文件，输出 qcow2
    easyfsmod --fs zfs --source blank.qcow2 --mkfs --output out.qcow2 --output-format qcow2 \
        --op 'zfs create tank/data' --put ./data:/tank/data/x

每个 --op 是 appliance guest 里的一条 shell 命令（root），通过 easyvm-agent 逐条执行、取输出、失败即停。
--put 本地文件:目标路径  把宿主文件写进目标盘；--get 目标路径:本地文件  把目标盘文件读回宿主。
"""
from __future__ import annotations

import argparse
import os
import pathlib
import sys

from .editor import Editor


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="easyfsmod",
                                 description="在 appliance microvm 里编辑磁盘镜像的文件系统")
    ap.add_argument("--work", default=os.environ.get("EASYFSMOD_WORK",
                                                      os.path.join(os.getcwd(), ".easyfsmod")),
                    help="工作目录（qemu 临时文件、镜像缓存）")
    ap.add_argument("--fs", required=True,
                    choices=["ext4", "xfs", "btrfs", "ufs", "ufs2", "zfs", "ffs", "ffs2",
                             "illumos-zfs", "illumos-ufs", "openbsd-ffs", "solaris-zfs", "solaris-ufs", "apfs",
                             "ext4-alpine", "xfs-alpine", "btrfs-alpine"],
                    help="目标盘的文件系统，决定用哪个 appliance（debian/freebsd/openbsd/omnios/macos/alpine）")
    ap.add_argument("--source", required=True, help="要编辑的盘（qcow2/raw）")
    ap.add_argument("--source-format", default="qcow2", choices=["qcow2", "raw", "vmdk", "vdi"])
    ap.add_argument("--partition", default=None,
                    help="目标盘是带分区表的整盘时，挂哪个分区：分区号(如 2) 或 auto（按 fs 自动找根分区）。"
                         "不给则挂整盘（裸文件系统盘）")
    ap.add_argument("--mkfs", action="store_true", help="先 mkfs 目标盘（新建文件系统）")
    ap.add_argument("--label", default=None, help="mkfs 卷标")
    ap.add_argument("--op", action="append", default=[], help="guest 内执行的一条 shell 命令（可重复）")
    ap.add_argument("--op-file", default=None, help="一个文件，每行一条命令，按顺序执行")
    ap.add_argument("--put", action="append", default=[], metavar="本地:目标路径",
                    help="把本地文件写进目标盘（可重复）")
    ap.add_argument("--get", action="append", default=[], metavar="目标路径:本地",
                    help="把目标盘文件读回本地（可重复）")
    ap.add_argument("--output", required=True, help="输出的盘")
    ap.add_argument("--output-format", default="raw", choices=["raw", "qcow2"])
    ap.add_argument("--size-gib", type=int, default=None, help="把输出 raw 补到该 GiB（稀疏）")
    ap.add_argument("--zstd", action="store_true", help="压缩输出为 .zst")
    a = ap.parse_args(argv)

    ops = list(a.op)
    if a.op_file:
        ops += [ln for ln in pathlib.Path(a.op_file).read_text().splitlines() if ln.strip()]

    try:
        part = a.partition
        if part is not None and part != "auto":
            part = int(part)  # 数字字符串 → int；无效值这里抛出，给清晰报错
        with Editor(a.work, fs=a.fs, partition=part) as ed:
            ed.open(a.source, format=a.source_format)
            if a.mkfs:
                ed.mkfs(label=a.label)
            ed.mount()
            for line in ops:
                code, out = ed.run(line)
                sys.stdout.write(out)
                if code != 0:
                    sys.stderr.write("命令失败(%d): %s\n" % (code, line))
                    return 1
            for pair in a.put:
                local, _, dest = pair.partition(":")
                if not dest:
                    sys.stderr.write("--put 需要 本地:目标路径，收到 %r\n" % pair)
                    return 1
                ed.copy_in(local, dest)
            for pair in a.get:
                src, _, local = pair.partition(":")
                if not local:
                    sys.stderr.write("--get 需要 目标路径:本地，收到 %r\n" % pair)
                    return 1
                ed.copy_out(src, local)
            ed.umount()
            result = ed.close(a.output, format=a.output_format, size_gib=a.size_gib, zstd=a.zstd)
    except SystemExit as e:
        sys.stderr.write("easyfsmod: %s\n" % e)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())