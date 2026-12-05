# easyfsmod

在**宿主**上编辑磁盘镜像的文件系统——不挂载宿主、不 chroot，而是启动一个 appliance microvm，把目标盘作为 `/dev/vdb` 挂进去，由 **机器内的内核和它自己的 mkfs/newfs/zpool** 做文件系统操作，宿主 Python 通过 **easyvm-agent（协议 v2，protobuf）** 逐条驱动并取回输出。

这是 libguestfs 的思路，但 appliance 和通信都用我们自己的东西：

- 传输：`easyvm-agent`（静态 Go 二进制，easydev-org/easyvm-agent），**反向通道**：guest 里的 agent 主动 `-connect 10.0.2.2:47590`（qemu user-net 的 host 别名，映射到宿主 loopback），宿主跑 `ReverseAgentServer` 接受这条连接，用协议 v2（varint + protobuf Frame）驱动。无需 tap/dnsmasq/iptables/hostfwd。
- appliance：**debian**（ext4/xfs/btrfs）+ **freebsd**（ufs/ufs2/**zfs**）+ **netbsd**（ffs/ffs2）+ **omnios**（illumos-zfs/ufs）+ **openbsd**（openbsd-ffs）+ **macos**（apfs）。

## 用法

```python
from easyfsmod import Editor

# 编辑已存在的 ext4 盘
with Editor(work="/tmp/e", fs="ext4") as ed:      # 自动拉 easyfsmod-debian 镜像
    ed.open("disk.qcow2")
    ed.mount()
    print(ed.ls("/etc"))
    ed.write("/etc/motd", "hello\n")
    ed.chroot("apt-get update")                    # 在目标盘里跑命令
    ed.umount()
    ed.close("out.raw", format="raw", size_gib=128)

# 新建一个 zfs 盘
with Editor(work="/tmp/e", fs="zfs") as ed:       # 自动拉 easyfsmod-freebsd 镜像
    ed.open("blank.qcow2").mkfs()
    ed.run("zpool create -f tank /dev/vdb")
    ...
```

命令行：

```sh
easyfsmod --fs ext4 --source disk.qcow2 --output out.raw \
    --op 'ls /etc' --put ./motd:/etc/motd --get /etc/hostname:./host
```

## 支持的 fs

| fs | appliance | 工具 |
|---|---|---|
| ext4 / xfs / btrfs | debian | e2fsprogs / xfsprogs / btrfs-progs |
| ext4 / xfs / btrfs（-alpine）| alpine | 同上，内置；musl + busybox + openrc，盘仅 ~6 MiB |
| ufs / ufs2 / zfs | freebsd | newfs / zpool+zfs（base 自带）|
| ffs / ffs2 | netbsd | newfs（FFSv2，base 自带；先 disklabel 4.2BSD）|
| illumos-zfs / illumos-ufs | omnios | zpool/zfs、newfs（OmniOS 自带；q35+OVMF 固件启动）|
| openbsd-ffs | openbsd | disklabel + newfs（OpenBSD FFS；q35+OVMF 固件启动）|
| apfs | macos | macOS Recovery 的 `diskutil`（最小 macOS 用户态；q35+OpenCore+OVMF 启动）|

### appliance 的两种启动模型

- **microvm + `-kernel` 直启**（Linux / FreeBSD / NetBSD）：qemu `-machine microvm`，内核直启。
  Linux 用 `acpi=on`（ACPI 发现 virtio-mmio，且多核）；FreeBSD / NetBSD 用 `acpi=off`（PVH +
  virtio-mmio，靠 MPTable 多核）。
- **q35 + OVMF 固件从盘自引导**（OpenBSD / illumos）：这两个没有 PVH/`-kernel` 入口，appliance 盘
  自带 bootloader，固件（OVMF）引导它。需要宿主 `ovmf`，并设 `EASYFSMOD_OVMF_CODE` / `EASYFSMOD_OVMF_VARS`
  （vars 必须可写，运行时用副本）。
- **q35 + OpenCore + OVMF + AppleSMC 启动 macOS Recovery**（macOS/APFS）：见下。

### macOS / APFS appliance（最小 macOS Recovery，不是安装）

APFS 的可靠读写只有 Apple 自己的用户态能做（`diskutil` + 挂载点；libguestfs 对 APFS 基本只读）。
所以 macOS appliance = **最小的 macOS Recovery 启动盘**，只做一件事：**同步 mount 一个已有 APFS 卷 →
起 darwin agent → host 用 file 读写**。它**不是**安装流程（不跑 `startosinstall`、不 erase，除非显式 `--mkfs`）。

启动模型：q35 + OpenCore（`boot.img`，virtio 盘 bootindex=0）+ OpenCore 的 OVMF（`macos.rom`/`macos.vars`
pflash）+ `isa-applesmc,osk=...` + patched Recovery（只读 USB）+ 目标 APFS 盘（virtio-blk bootindex=1）。

**注入链路（与 easyvm-macos 的 install 腿同源，但只取“起 agent”这一段）：**
1. 构建期把 Recovery 的 `rc.cdrom.sh` 注释头替换成「fetch 并运行我们的 bootstrap」一行，并把
   `/usr/libexec/recoveryosd` 替换成 `/private/etc/rc.cdrom.sh`（DMG 压缩块内**等长**改写，见
   `easyfsmod.macos.patch_image`）。于是 Recovery 不画菜单，而是跑我们的 bootstrap。
2. bootstrap **同步**运行（MEASURED：`diskutil` 在 `rc.cdrom.sh` 的后台子 shell 里会 `DiskArbitration
   framework being unavailable` 6+ 分钟，同步运行则 t=0 就好）：等 DiskArbitration → 选目标 virtio 盘
   （排除 OpenCore 的 `boot.img` 和只读 Recovery USB）→ `diskutil mount` 已有 APFS 卷到 `/Volumes/easyfsmod`
   → 从 `http://10.0.2.2:<HTTP_PORT>` 取 darwin agent 并 `-port 47590` 监听。
3. qemu user-net 的 `hostfwd` 把 host 端口转发到 guest:`47590`，host 侧 `easyfsmod.agent` 的 `HttpAgent` 直接 `GET/PUT /file`。
   （**例外**：macOS 的 darwin agent 是 easyvm-agent v0.1.0，仍带 HTTP 监听；Linux/BSD 已迁到 v2 反向通道，不用 hostfwd。）

资产（`recovery.dmg`/`boot.img`/`macos.rom`/`macos.vars`/`easyvm-agent-macos-amd64`）来自
`ghcr.io/easydev-org/easyvm-macos`（一 tag 一文件，与 easyvm-macos 安装腿同一批字节）；Recovery 是 Apple 的，
本仓库**只 patch 不重发**。`:macos` 运行时镜像内置这套资产（`/opt/easyfsmod/macos`）。
`--fs apfs` 时 `Editor` 的 `mount()` 是「确认 Recovery 已挂载」；若目标盘还没有卷（空盘），在 agent 会话里
用 `diskutil eraseDisk` 建卷再挂。

### OpenBSD / illumos appliance 怎么做出来的（不预装镜像，而是官方安装）

- **OpenBSD**：不再跑 ISO autoinstall——改为 **appliance 自举（self-bootstrap）**。首次用原版
  `install79.iso`（EFI 引导 + HTTP sets + `install.site` 注入 agent）装出一张母盘；此后每次构建直接
  **用这张母盘的 OpenBSD 工具对空白 8G 盘自举**（母盘在 guest 里就是 sd1）：
  `fdisk -gy -b 532480`（GPT + 260MB ESP）→ `disklabel -w -A -T('/ *')`（单根吃满）→ `newfs` →
  解 `base79.tgz` → **从母盘 `/etc` 种子账号/组库**（base79 不含 `master.passwd`/`group`/`pwd.db`/`motd`，
  这些由安装器从 ramdisk 拷入，无独立 etc set）→ 装 agent + `rc.local` → `/etc/boot.conf`(`set tty com0`)
  /`rc.conf`(`rc_configured=YES`)/`fstab`/`hostname.vio0` → `MAKEDEV all`（base 不含 /dev 节点）→
  `installboot -p` + `installboot`（写 BIOS + EFI loader 到 ESP）。全程零登录、零 ISO。
  MEASURED：POC run 47312677260 二启 agent answered；正式 openbsd-image run 47314557697 全绿；
  e2e run 47315400644 `openbsd-ffs PASSED`。构建时先拉 ghcr 母盘，无母盘才回退 ISO autoinstall（首次兜底）。
- **illumos（OmniOS）**：官方有装好的 `omnios-*.cloud.vmdk`。启动一次 + NoCloud(cloud-init) seed：
  设 root 密码、wget agent、注册 SMF 服务 `site/easyvm-agent`。cloud vmdk 镜像到 ghcr
  （`easyfsmod-omnios-cloud`）避免每次重下 1.1GB。

### 分区盘（GPT/MBR）

目标盘若是**带分区表的整盘**（如 `vda1`=EFI + `vda2`=根），直接 `mount` 整盘会 `bad superblock`。
用 `partition` 指定挂哪个分区：

```python
Editor(work, fs="btrfs", partition="auto")   # 扫分区，按 fs 自动找根分区（跳过 EFI）
Editor(work, fs="ext4",  partition=2)        # 显式挂第 2 个分区
Editor(work, fs="ext4")                      # 不给 = 挂整盘（裸文件系统盘）
```

`partition="auto"` 用 `blkid` 按 fstype 匹配，多个候选时优先「能当根」的那个（挂上后含 `etc/`，或
btrfs 顶层有 `@`）。定位到分区后，btrfs 的子卷探测照常进行。CLI 用 `--partition 2` / `--partition auto`。

在 guest 里新建分区盘时，分区建完要调 `ed.prepare_partitions()` 再 mkfs——appliance 没有 udev/mdev，
`/dev/vdbN` 不会自动出现（会 `bad superblock`）；该方法用 `blockdev --rereadpt` + 按 sysfs 的
`major:minor` `mknod` 出分区节点，返回可用分区列表。


### 边界：谁的文件系统，用谁的 guest 去改

原则是**不拿 A 系统的工具写 B 系统的盘**——同族不等于同一实现，用错工具可能损坏盘：

- **FreeBSD UFS2** ✅ 本仓库 freebsd appliance（自家 newfs/fsck/mount，已 e2e 全绿）。
- **ZFS**：FreeBSD 用的是 **OpenZFS**，与 **illumos（OpenIndiana/SmartOS）同源**，数据池通常可 `zpool import`
  互通；**Oracle Solaris 的 ZFS 已分叉**（停在 pool v28 后走自己的路），新特性可能不认。
- **NetBSD FFS2 / OpenBSD FFS**：与 UFS2 同属 4.4BSD FFS 家族、magic 甚至相同，但 inode 布局、
  feature 标志、扩展属性、soft updates、dirhash 等有差异，**不建议**用 FreeBSD 的 newfs/fsck 去写。
  NetBSD/OpenBSD 盘应各自用 NetBSD/OpenBSD appliance（各自内核 + `newfs_ffs`/`disklabel`）。
- **Solaris UFS**：又是另一套布局，与 FreeBSD UFS2 不通用。

NetBSD / OpenBSD / illumos 现在也各有独立 appliance（netbsd / openbsd / omnios），各自内核 + 用户态工具。


## 依赖

宿主：`qemu-system-x86_64`、`qemu-img`、（加速用）`/dev/kvm`。qemu 是**系统依赖**（像 libguestfs 依赖系统 qemu），不是 pip 包。

## 镜像

`easyfsmod-debian/alpine/freebsd/netbsd/omnios/openbsd/macos` 由本仓库 CI 各自构建并发布到 ghcr：
- debian/freebsd/netbsd：纯离线拼盘（解 LXC/BSD sets + makefs/mke2fs + 注入 easyvm-agent）；
- alpine：alpine minirootfs(3.25) + chroot apk 装 fs 工具 + openrc 服务 + mke2fs；整盘压缩仅 ~5.9 MiB（已剥除 apk 及其 libssl/libcrypto）
  （debian 同功能的盘 45 MiB，小 ~7.6 倍）。`--fs ext4-alpine` 等变体选它。
- omnios：官方 cloud vmdk + 一次 cloud-init 注入 agent；
- openbsd：母盘自举（appliance 自带 OpenBSD 工具对空白盘 fdisk/disklabel/newfs/tar/installboot，"母盘→新盘"闭环）；
- macos：从 easyvm-macos 拉 patched Recovery + OpenCore/OVMF + darwin agent（一 tag 一文件），Recovery 只 patch 不重发。
## 运行时镜像（开箱即用，无需宿主装 qemu）

方案 2：镜像内置 `qemu-system-x86`、`qemu-img`、`easyfsmod`，以及**一套 appliance 盘 + 内核**
（预置在 `/opt/easyfsmod/<appliance>`，不联网拉）。**每个 appliance 一个独立镜像**（不在一个镜像里塞两套）：

```
ghcr.io/easydev-org/easyfsmod:debian    # ext4 / xfs / btrfs（也即 :latest）
ghcr.io/easydev-org/easyfsmod:alpine    # ext4/xfs/btrfs 的 -alpine 变体（appliance 盘仅 ~6 MiB 压缩）
ghcr.io/easydev-org/easyfsmod:freebsd   # ufs / ufs2 / zfs
ghcr.io/easydev-org/easyfsmod:netbsd    # ffs / ffs2（NetBSD 原生 FFSv2）
ghcr.io/easydev-org/easyfsmod:omnios    # illumos-zfs / illumos-ufs（OmniOS, q35+OVMF 固件启动）
ghcr.io/easydev-org/easyfsmod:openbsd   # openbsd-ffs（OpenBSD, q35+OVMF 固件启动）
ghcr.io/easydev-org/easyfsmod:macos     # apfs（macOS Recovery, q35+OpenCore+OVMF+AppleSMC）
```

OpenBSD / illumos / macOS 的镜像没有 kernel（OpenBSD/illumos 盘自带 bootloader，q35+OVMF 固件启动；
macOS 是 patched Recovery + OpenCore，q35+OpenCore+OVMF 启动）。运行时同样需要宿主
`--device /dev/kvm`，并让 OVMF 可用（镜像内已含 debian 发行版的 OVMF；或设 `EASYFSMOD_OVMF_CODE/VARS`）。

用法（目标盘用 -v 挂进来，每次编辑按需起一次 appliance、用完关；qemu 不常驻，因为块设备不能运行中热插拔）：

```sh
# ext4/xfs/btrfs
docker run --rm --device /dev/kvm \
  -v "$PWD/disk.qcow2":/work/in.qcow2 -v "$PWD/out":/work/out \
  ghcr.io/easydev-org/easyfsmod:debian \
  --fs ext4 --source /work/in.qcow2 --output /work/out/out.raw \
  --op 'ls /etc' --put ./motd:/etc/motd

# ufs/ufs2/zfs —— 换 :freebsd 镜像即可
docker run --rm --device /dev/kvm \
  -v "$PWD/disk.raw":/work/in.raw -v "$PWD/out":/work/out \
  ghcr.io/easydev-org/easyfsmod:freebsd \
  --fs ufs2 --source /work/in.raw --output /work/out/out.raw --op 'ls /etc'
```

需要宿主 `--device /dev/kvm`（无 KVM 则 QEMU 退 TCG，慢）。

`easyfsmod` 本身是零 Python 依赖的库/CLI：appliance 盘和内核是**部署期提供**的本地文件，库不联网拉取。
