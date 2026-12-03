# easyeditfs

在**宿主**上编辑磁盘镜像的文件系统——不挂载宿主、不 chroot，而是启动一个 appliance microvm，把目标盘作为 `/dev/vdb` 挂进去，由 **机器内的内核和它自己的 mkfs/newfs/zpool** 做文件系统操作，宿主 Python 通过 **easyvm-agent（HTTP）** 逐条驱动并取回输出。

这是 libguestfs 的思路，但 appliance 和通信都用我们自己的东西：

- 传输：`easyvm-agent`（静态 Go 二进制，easydev-org/easyvm-agent），qemu user-net 把宿主 127.0.0.1 端口转发到 guest，无需 tap/dnsmasq/iptables。
- appliance：**debian**（ext4/xfs/btrfs）+ **freebsd**（ufs/ufs2/**zfs**）。FreeBSD 而不用 NetBSD，因为只有 FreeBSD base 自带 ZFS。

## 用法

```python
from easyeditfs import Editor

# 编辑已存在的 ext4 盘
with Editor(work="/tmp/e", fs="ext4") as ed:      # 自动拉 easyeditfs-debian 镜像
    ed.open("disk.qcow2")
    ed.mount()
    print(ed.ls("/etc"))
    ed.write("/etc/motd", "hello\n")
    ed.chroot("apt-get update")                    # 在目标盘里跑命令
    ed.umount()
    ed.close("out.raw", format="raw", size_gib=128)

# 新建一个 zfs 盘
with Editor(work="/tmp/e", fs="zfs") as ed:       # 自动拉 easyeditfs-freebsd 镜像
    ed.open("blank.qcow2").mkfs()
    ed.run("zpool create -f tank /dev/vdb")
    ...
```

命令行：

```sh
easyeditfs --fs ext4 --source disk.qcow2 --output out.raw \
    --op 'ls /etc' --put ./motd:/etc/motd --get /etc/hostname:./host
```

## 支持的 fs

| fs | appliance | 工具 |
|---|---|---|
| ext4 / xfs / btrfs | debian | e2fsprogs / xfsprogs / btrfs-progs |
| ufs / ufs2 / zfs | freebsd | newfs / zpool+zfs（base 自带）|

## 依赖

宿主：`qemu-system-x86_64`、`qemu-img`、（加速用）`/dev/kvm`。qemu 是**系统依赖**（像 libguestfs 依赖系统 qemu），不是 pip 包。

## 镜像

`easyeditfs-debian` / `easyeditfs-freebsd` 由本仓库 CI 从 easyvm-microvm 的 `debian-minimal`/`freebsd-minimal` 盘启动、装入 easyvm-agent 与 fs 工具后重新发布到 ghcr。