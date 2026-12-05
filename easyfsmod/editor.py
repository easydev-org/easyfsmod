"""easyfsmod.editor — the host-side SDK: open a disk image, edit its filesystem, write it back.

    from easyfsmod import Editor

    with Editor(work="/tmp/edit", fs="ext4",
                kernel=".../vmlinuz", appliance_disk=".../debian.raw") as ed:
        ed.open("disk.qcow2", format="qcow2")     # attached as /dev/vdb
        ed.mkfs()                                  # mkfs on the TARGET, chosen by `fs`
        ed.mount()                                 # /dev/vdb -> /mnt
        print(ed.ls("/etc"))                       # list a directory in the TARGET
        ed.write("/etc/motd", "hello\\n")           # write a file in the TARGET
        print(ed.read("/etc/hostname"))            # read a file back
        ed.chroot("apt-get update && apt-get install -y nginx")   # run IN the target
        ed.umount()
        ed.close("new.raw", format="raw", sparse=True, size_gib=128)

EVERY METHOD IS ONE REQUEST to easyvm-agent in the appliance guest, over HTTP - the script stays on
the HOST. `ls` is `sh -c 'ls -la /mnt/etc'`; `write` is `guest-file-write` into `/mnt/etc/motd`; `chroot`
is `sh -c 'chroot /mnt ...'`. The appliance's own kernel and its own tools do the filesystem work, so
ext4/btrfs/xfs are edited by a Linux appliance and UFS2/ZFS by a FreeBSD one - never reimplemented on
the host.

WHY `fs` CHOOSES THE APPLIANCE: see `easyfsmod.appliance`. `mkfs()` here is `appliance.mkfs(fs)`; a
Linux appliance answers ext4/btrfs/xfs, a FreeBSD appliance answers ufs/ufs2/zfs, and asking the wrong
one is a clear error, not a silent wrong filesystem.
"""
from __future__ import annotations

import pathlib
import shlex
import subprocess

from .launch import Appliance

MOUNT_POINT = "/mnt"


class Editor:
    def __init__(self, work: pathlib.Path | str, *, fs: str,
                 kernel: pathlib.Path | str | None = None,
                 appliance_disk: pathlib.Path | str | None = None,
                 append: str | None = None,
                 mount_point: str = MOUNT_POINT, mem_mib: int = 2048,
                 accel: str | None = None, cpu: str | None = None,
                 partition: int | str | None = None,
                 device: str | None = None,
                 hotplug: bool = False):
        self.work = pathlib.Path(work)
        # hotplug: ONE long-lived VM for many disks. Instead of boot-per-disk (microvm ~1s but still a
        # full stop/start), the VM boots ONCE under q35 + an xHCI controller, and each `open(source)` /
        # `close(out)` hot-plugs / unplugs the disk over QMP as `usb-storage` (the cross-OS path: every
        # OS sees it as a USB SCSI disk). open() detects the new /dev/sdX (Linux/OpenBSD: sd, FreeBSD:
        # da, NetBSD: sd, illumos: scsa2usb disk). See Appliance.hotplug_disk.
        self.hotplug = hotplug
        self._hotplug_dev_id: str | None = None
        self._hotplug_node: str | None = None
        self._hotplug_device: str | None = None   # the guest device name (e.g. /dev/sda)
        # `-alpine` aliases pick the alpine appliance but the FILESYSTEM is still ext4/xfs/btrfs; the
        # alias is about WHICH root disk boots, not which fs to make. Keep the original for image_for,
        # normalize `fs` so every mkfs/mount path sees the base fs name.
        self.appliance_flavor = None
        fs_alias = fs
        if fs.endswith("-alpine"):
            self.appliance_flavor = "alpine"
            fs = fs[: -len("-alpine")]
        self.fs = fs
        self.mount_point = mount_point
        if fs == "apfs":
            # macOS: the Recovery bootstrap already mounted the target APFS volume; editor.mount() is
            # then a no-op and file ops address MOUNT_POINT (the Recovery path), not /mnt.
            from .macos import MOUNT_POINT as _MP
            self.mount_point = _MP        # 目标盘可能是「带分区表的整盘」（GPT: /dev/vdb1 EFI + /dev/vdb2 根）。此时直接 mount 整盘会
        # `bad superblock`——必须挂到某个分区上。
        #   partition=None     挂整盘（现状；裸文件系统盘 / 新建盘）
        #   partition=N        挂 /dev/vdbN（FreeBSD GPT 是 /dev/vtbd1pN）
        #   partition="auto"   扫分区：按 fstype==fs 匹配，优先能挂到根（含 etc/ 或 btrfs 的 @）的那个
        self._partition = partition
        self._resolved_device: str | None = None
        from .images import image_for
        self._appliance_name = image_for(fs_alias)["appliance"]   # debian / freebsd / alpine
        # 不给 kernel / appliance_disk 时，按 fs 自动选镜像并从 ghcr 拉取（debian 对应 ext4/xfs/btrfs，
        # freebsd 对应 ufs/ufs2/zfs）。显式传路径则直接用（本地测试/自定义镜像）。
        self._macos_assets = None
        self._macos_target_disk = None
        self._omnis_roots = None
        if self._appliance_name == "macos":
            from .images import macos_asset_paths
            from .macos import bootstrap_script, HTTP_PORT
            self._macos_assets = macos_asset_paths(self.work)
            kernel = kernel or ""
            appliance_disk = appliance_disk or ""
            append = append or ""
            # the bootstrap baked into the patched Recovery fetches from 10.0.2.2:<HTTP_PORT>
            self._macos_bootstrap_text = bootstrap_script("http://10.0.2.2:%d" % HTTP_PORT)
        elif (kernel is None or appliance_disk is None or append is None) and \
                self._appliance_name not in ("openbsd", "illumos", "omnios"):
            # firmware/macos appliances have NO kernel (kernel is legitimately None); do not treat that
            # None as "auto-resolve" — the caller passes appliance_disk explicitly (or it was resolved).
            from .images import image_for, appliance_paths
            spec = image_for(fs_alias)
            raw, kpath = appliance_paths(spec["appliance"], self.work)
            kernel = kernel or kpath
            appliance_disk = appliance_disk or raw
            append = append or spec["append"]
        self._kernel = kernel
        self._appliance_disk = appliance_disk
        self._append = append
        self._accel = accel
        self._cpu = cpu
        self._mem = mem_mib
        if self._appliance_name == "macos" and mem_mib == 2048:
            # Recovery wants more than a BSD appliance; easyvm-macos boots Sonoma Recovery with 12 GiB
            # (`-m 12288`), and that is measured working on a 16 GiB runner. 2048 is the shared default,
            # so lift it only for macOS unless the caller chose otherwise.
            self._mem = 12288
        # 目标盘在 guest 里的设备名：Linux vda/vdb（根占 vda，目标 vdb）；FreeBSD vtbd0/vtbd1；
        # NetBSD ld0/ld1（根占 ld0，目标第二个 virtio-blk = ld1）。用错名字 mkfs/mount 会找不到设备。
        self._device = device or {
            "freebsd": "/dev/vtbd1", "netbsd": "/dev/ld1",
            # illumos/OmniOS: virtio-blk 盘名在 guest 里探测（见 _resolve_omnis_device）；先给占位。
            "omnios": "/dev/rdsk/c1t1d0",
            # OpenBSD: appliance 根 sd0，目标第二块 virtio-blk = sd1（OpenBSD 叫 sd*）。
            "openbsd": "/dev/sd1",
            # macOS: 目标盘由 Recovery 的 bootstrap 挂到 MOUNT_POINT（/Volumes/easyfsmod），不需要设备名。
            "macos": "",
        }.get(self._appliance_name, "/dev/vdb")
        self.target: pathlib.Path | None = None
        self.target_fmt = "qcow2"
        self.app: Appliance | None = None
        self.agent = None
        self._mounted = False
        self._in_context = False

    # ------------------------------------------------------------------ open / start

    def open(self, source: pathlib.Path | str, *, format: str = "qcow2") -> "Editor":
        """Attach the disk to EDIT. Boot-per-disk (default) or hotplug into a live VM (hotplug=True)."""
        if format not in ("qcow2", "raw", "vmdk", "vdi"):
            raise SystemExit("easyfsmod: unsupported source format %r" % format)
        self.target = pathlib.Path(source)
        self.target_fmt = format
        if not self.target.exists():
            raise SystemExit("easyfsmod: no source disk at %s" % self.target)
        if self.hotplug:
            if self.app is None:
                self.start(target=None)
            self._hotplug_attach()
            return self
        # 若已经在 `with Editor(...)` 里（__enter__ 已跑，但那时 target 还没设所以没 boot），
        # 这里补 boot。这样两种写法都能用：
        #   with Editor(...) as ed: ed.open(d).mount()      # open 时 boot
        #   ed = Editor(...).open(d); with ed: ...           # open 后 with 时 boot
        if self._in_context and self.app is None:
            self.start()
        return self

    def _hotplug_attach(self) -> None:
        """Hot-plug self.target into the live VM and discover its guest device name."""
        # a UNIQUE node name per open(): reusing one would collide if a previous blockdev-del did
        # not finish (QMP "node already exists"). busy count is enough.
        self._hotplug_seq = getattr(self, "_hotplug_seq", 0) + 1
        node = "hpx%d" % self._hotplug_seq
        self._hotplug_node = node
        before = set(self._guest_disk_list())
        # illumos: the boot disks (c1t0d0 etc.) are present from boot; record them ONCE so a later
        # open() can tell the hot-plugged disk apart even when it REUSES a cXtYdZ name (illumos /dev
        # nodes do not disappear on unplug, so a before/after diff is empty on the 2nd disk).
        if self._appliance_name == "omnios" and self._omnis_roots is None:
            self._omnis_roots = set(before)
        self._hotplug_dev_id = self.app.hotplug_disk(self.target, fmt=self.target_fmt, node=node)
        # illumos enumerates a new USB disk slowly (~10s) and needs devfsadm to create /dev nodes;
        # give it a head start, then devfsadm + probe each round until it appears.
        if self._appliance_name == "omnios":
            __import__("time").sleep(10)
        # wait for a NEW disk name that was not present before (NOT "sorted last": the appliance's own
        # /dev/vda sorts after /dev/sda and would be picked by mistake).
        deadline = __import__("time").time() + 90
        dev = None
        while __import__("time").time() < deadline:
            try:
                if self._appliance_name == "omnios":
                    # illumos needs devfsadm to materialise /dev nodes for a newly enumerated USB disk;
                    # run it each round (idempotent) until the disk shows up.
                    self.run("/usr/sbin/devfsadm -C 2>/dev/null || /usr/sbin/devfsadm 2>/dev/null || true",
                             timeout=60)
                    if __import__("os").environ.get("EASYFSMOD_DEBUG"):
                        _c, _o = self.run("ls -1 /dev/rdsk 2>/dev/null | head -40; echo @@; "
                                          "ls -1 /dev/cfg 2>/dev/null | head -40")
                        print("easyfsmod[dbg] rdsk/cfg: %s" % _o.replace("\n", " "), flush=True)
                now = set(self._guest_disk_list())
            except Exception as _e:  # noqa: BLE001  (agent may briefly drop during the hotplug event)
                if __import__("os").environ.get("EASYFSMOD_DEBUG"):
                    print("easyfsmod[dbg] probe raised: %r" % (_e,), flush=True)
                __import__("time").sleep(1)
                continue
            if self._appliance_name == "omnios":
                # the hot-plugged disk is any non-root disk (name may be reused across plugs)
                cand = now - (self._omnis_roots or set())
                new = cand
            else:
                new = now - before
            if __import__("os").environ.get("EASYFSMOD_DEBUG"):
                print("easyfsmod[dbg]: now=%s roots=%s cand=%s" % (sorted(now),
                      sorted(self._omnis_roots or set()), sorted(new)), flush=True)
            if new:
                dev = self._dev_path(sorted(new)[0])
                break
            __import__("time").sleep(1.0)
        if not dev:
            raise SystemExit("easyfsmod: hot-plugged disk never appeared in the guest")
        # OpenBSD does not auto-create device nodes for a new disk; MAKEDEV the disk and its 'a'
        # partition (mount uses /dev/sdNaN, mkfs uses the whole /dev/sdN). Keep _device as the whole
        # disk; _resolve_device() appends 'a' for mount.
        if self._appliance_name == "openbsd" and dev.startswith("/dev/sd"):
            base = dev.rsplit("/", 1)[-1]
            self.run("cd /dev && sh MAKEDEV %s 2>/dev/null || true; sh MAKEDEV %sa 2>/dev/null || true"
                     % (base, base))
        self._hotplug_device = dev
        self._device = dev   # whole disk (e.g. /dev/sd1); mount resolves /dev/sd1a

    @staticmethod
    def _dev_path(name: str) -> str:
        if name.startswith("/dev"):
            return name
        if name.startswith("c"):        # illumos rdsk cXtYdZs0
            return "/dev/rdsk/" + name
        return "/dev/" + name

    def _hotplug_detach(self) -> None:
        if self.app is None or self._hotplug_dev_id is None:
            return
        # illumos: the target carries a ZFS pool (`tank`). Pulling the disk with the pool still
        # imported wedges the SCSI/ZFS stack and the agent stops answering — which broke the SECOND
        # open() (its probe loop raised every round). Export/destroy non-root pools FIRST so the disk
        # is quiescent before device_del. (`rpool` is the boot pool, never touch it.)
        if self._appliance_name == "omnios":
            try:
                self.run("for p in $(zpool list -H -o name 2>/dev/null | grep -v '^rpool$'); do "
                         "zpool export -f \"$p\" 2>/dev/null || zpool destroy -f \"$p\" 2>/dev/null || true; "
                         "done; true", timeout=120)
            except Exception:  # noqa: BLE001
                pass
        self.app.unplug_disk(self._hotplug_dev_id, node=self._hotplug_node or "hpx")
        if self._appliance_name == "omnios":
            # Clear the now-dangling /dev/rdsk/cXtYdZ node (devfsadm -C removes nodes whose device
            # is gone); otherwise the SECOND open() would match this stale node before the new disk
            # is enumerated and mkfs/zpool would hit a dead device.
            try:
                self.run("/usr/sbin/devfsadm -C 2>/dev/null || true", timeout=60)
            except Exception:  # noqa: BLE001
                pass
        # The guest must ALSO forget THIS disk before the next open(): the guest's view lags the QMP
        # detach (FreeBSD CAM /dev/daN, illumos /dev/rdsk/cXtYdZ after devfsadm). Wait for THIS disk's
        # own name to disappear — NOT "the list is empty" (the boot disk never goes away).
        attached = self._hotplug_device or ""
        # the bare name we detect (e.g. sd1, da0, c3t0d0) — strip /dev[/rdsk]/ and any trailing slice/a
        base = attached.rsplit("/", 1)[-1]
        for suf in ("a", "s0", "p1"):
            if base.endswith(suf) and len(base) > len(suf):
                base = base[: -len(suf)]
        def _bare(nm: str) -> str:
            b = nm.rsplit("/", 1)[-1]
            for suf in ("a", "s0", "p1"):
                if b.endswith(suf) and len(b) > len(suf):
                    b = b[: -len(suf)]
            return b
        deadline = __import__("time").time() + 40
        while base and __import__("time").time() < deadline:
            try:
                # illumos: /dev nodes do NOT disappear on unplug (that is exactly why attach uses the
                # root set, not a before/after diff), so waiting for the name to vanish would just
                # burn 40s. The zpool export above already quiesced the disk; skip the wait.
                if self._appliance_name == "omnios":
                    break
                # compare BARE names on both sides: FreeBSD's list holds `/dev/da0`, not `da0`.
                if base not in {_bare(x) for x in self._guest_disk_list()}:
                    break
                if self._appliance_name == "freebsd":
                    self.run("/sbin/camcontrol rescan all 2>/dev/null || true", timeout=15)
            except Exception:  # noqa: BLE001
                pass
            __import__("time").sleep(1)
        self._hotplug_dev_id = None
        self._hotplug_node = None
        self._hotplug_device = None

    def _guest_disk_list(self) -> list[str]:
        """Disks the guest currently sees. Pick the probe BY OS (a wrong-but-rc0 probe on another OS
        would shadow the right one, e.g. illumos `sysctl hw.disknames` returns something)."""
        app = self._appliance_name
        if app == "omnios":
            # illumos `sed` does not reliably support -E; strip the trailing slice with plain BRE.
            cmd = ("ls /dev/rdsk 2>/dev/null | sed 's/s[0-9]*$//' | sort -u "
                   "| grep -E '^c[0-9]+t[0-9]+d[0-9]+$' | head -40")
        elif app in ("openbsd", "netbsd"):
            # rescue-only trees have no grep/xargs and possibly no sed -E; run the RAW sysctl and parse
            # here (hw.disknames looks like "sd0:hash,cd0:,sd1:").
            code, out = self.run("sysctl -n hw.disknames 2>/dev/null")
            import re as _re
            names = []
            # hw.disknames: "sd0:hash,cd0:,sd1:" (OpenBSD) or "ld0,sd0" / "ld0 sd0" (NetBSD). Split on
            # commas AND whitespace, then strip the ":hash" or ":".
            for part in _re.split(r"[,\s]+", out):
                nm = part.split(":")[0].strip()
                if (nm.startswith("sd") or nm.startswith("ld")) and nm[2:].isdigit():
                    names.append(nm)
            return names
        elif app == "freebsd":
            # rescue-only FreeBSD has no grep/xargs; plain `ls` lists the USB SCSI disks as /dev/daN.
            cmd = "ls -1 /dev/da[0-9]* 2>/dev/null"
        else:  # linux / alpine
            cmd = "ls /sys/block 2>/dev/null | grep -E '^(sd|vd)'"
        code, out = self.run(cmd)
        if code != 0:
            return []
        return [x.strip() for x in out.split() if x.strip()]

    def _count_guest_disks(self) -> int:
        return len(self._guest_disk_list())

    def _new_guest_disk(self, n_before: int) -> str | None:
        names = self._guest_disk_list()
        if len(names) <= n_before:
            return None
        # the newly appeared one is the extra; map to a mountable device path
        name = sorted(names)[-1]
        if name.startswith("sd") and not name.startswith("/dev"):
            dev = "/dev/" + name
        elif name.startswith("da"):
            dev = "/dev/" + name
        elif name.startswith("vd"):
            dev = "/dev/" + name
        elif name.startswith("c"):   # illumos rdsk cXtYdZs0
            dev = "/dev/rdsk/" + name
        else:
            dev = name
        return dev

    def start(self, *, target: pathlib.Path | str | None = "auto") -> "Editor":
        if target == "auto":
            target = self.target
        if target is None and not self.hotplug:
            raise SystemExit("easyfsmod: call open(<disk>) before start()")
        import os
        boot_mode, machine = "direct", None
        ovmf_code = os.environ.get("EASYFSMOD_OVMF_CODE")
        ovmf_vars = os.environ.get("EASYFSMOD_OVMF_VARS")
        if self.hotplug:
            # q35 + xHCI, no target at boot; disks come via hotplug_disk(). Firmware-boot OSes
            # (openbsd/illumos) keep their own bootloader (boot_mode="firmware"); direct-boot ones
            # (debian/alpine) use -kernel; FreeBSD/NetBSD need a q35 kernel (see their confs) — the
            # machine is q35 for all, since the xHCI controller is a PCI device.
            machine = "q35,accel=kvm:tcg,vmport=off"
            if self._appliance_name in ("openbsd", "illumos", "omnios"):
                boot_mode = "firmware"
        elif self._appliance_name in ("openbsd", "illumos", "omnios"):
            # 这两个没有 PVH/`-kernel` 入口：必须 q35 + UEFI 固件，从 appliance 盘自己的 bootloader 启动。
            boot_mode = "firmware"
            machine = "q35,accel=kvm:tcg,vmport=off"
        elif self._appliance_name == "macos":
            # APFS: 最小 macOS Recovery 启动盘（q35 + OpenCore + OVMF + AppleSMC）。
            boot_mode = "macos"
            machine = "q35,accel=kvm:tcg,vmport=off"
        elif self._appliance_name in ("freebsd", "netbsd"):
            # FreeBSD/NetBSD PVH 内核用 acpi=off（VIRTIO over MMIO 才认得出 vtbd0/ld0）。
            machine = "microvm,accel=kvm:tcg,acpi=off,pic=on,rtc=on,pcie=off,graphics=off"
        # macOS 的 bootstrap 脚本：写到 work 里，launch 的 HTTP server 会 serve 它。
        macos_bootstrap = None
        if boot_mode == "macos":
            macos_bootstrap = self.work / "macos-bootstrap.sh"
            macos_bootstrap.write_text(self._macos_bootstrap_text)
        self.app = Appliance(self.work,
                             kernel=self._kernel if boot_mode == "direct" else None,
                             appliance_disk=self._appliance_disk,
                             target=target, target_format=self.target_fmt,
                             append=self._append, mem_mib=self._mem,
                             accel=self._accel, cpu=self._cpu, machine=machine,
                             boot_mode=boot_mode, ovmf_code=ovmf_code, ovmf_vars=ovmf_vars,
                             macos_assets=self._macos_assets, macos_bootstrap=macos_bootstrap,
                             hotplug_usb=self.hotplug)
        if self._appliance_name == "macos":
            # MEASURED (easyvm-macos): Recovery takes up to ~25 minutes from power-on to its network
            # being up ("BOOT_BUDGET = 25*60"). Under user-net the agent only answers after the bootstrap
            # runs, which is after XNU reaches rc.cdrom.sh — so a 6-minute wait is far too short.
            self.app.start(agent_timeout=float(os.environ.get("EASYFSMOD_MACOS_BOOT_SECONDS", "1800")))
        else:
            self.app.start()
        self.agent = self.app.agent()
        if self._appliance_name == "macos":
            # the bootstrap wrote the target disk it picked; read it for mkfs addressing.
            try:
                code, out = self.agent.exec("cat /tmp/efs.targetdisk 2>/dev/null || cat /var/log/efs.targetdisk 2>/dev/null", timeout=30)
                if code == 0 and out.strip():
                    self._macos_target_disk = out.strip().splitlines()[-1].strip()
            except Exception:  # noqa: BLE001
                pass
        return self

    # ------------------------------------------------------------------ guest shell

    def run(self, line: str, *, timeout: float = 30 * 60) -> "tuple[int, str]":
        """Run a shell line in the APPLIANCE (not the target). Returns (status, output)."""
        if self.agent is None:
            raise SystemExit("easyfsmod: start() first")
        return self.agent.exec(line, timeout=timeout)

    def _must(self, line: str, what: str, *, timeout: float = 30 * 60) -> str:
        status, out = self.run(line, timeout=timeout)
        if status != 0:
            raise SystemExit("easyfsmod: %s failed (%d): %s\n%s" % (what, status, line, out[-2000:]))
        return out

    # ------------------------------------------------------------------ filesystem

    def mkfs(self, *, label: str | None = None, extra: str = "") -> "Editor":
        """Make the target filesystem on /dev/vdb, using the appliance's tools for `self.fs`.

        = 工具在 guest 里按需装（造镜像只写 agent，不预装 fs 工具） ========================
        debian appliance 只保证 easyvm-agent 在跑；mkfs.btrfs/mkfs.xfs 需要 btrfs-progs/xfsprogs，
        ext4 的 mkfs.ext4 来自 base 的 e2fsprogs。第一次用某 fs 时在 guest 里 apt 装上（镜像有
        user-net 即可），幂等：已存在就跳过。
        """
        self._ensure_mkfs_tool()
        from .appliance import mkfs_command
        # macOS: APFS 用 Apple 的 `diskutil eraseVolume APFS`（只有在需要新建卷时才用；编辑已有卷不需要
        # mkfs）。Recovery 的 diskutil 在 bootstrap 的同步上下文里可用，但 agent 会话里不可靠，故这里
        # 明确走 diskutil（简单 shell 命令，DiskArbitration 在 agent 已起时可重试）。
        if self._appliance_name == "macos":
            if not self._macos_target_disk:
                raise SystemExit("easyfsmod: macOS mkfs 需要目标盘在 guest 里的 disk（未探测到）")
            line = ("diskutil eraseVolume APFS %s /dev/%s"
                    % (label or "easyfsmod", self._macos_target_disk))
            self._must(line, "mkfs(apfs)", timeout=60 * 30)
            return self
        # omnios 探测目标盘 cXtYd0；openbsd 的 mkfs 要用「整盘」/dev/sd1（mkfs_command 内部转 rsd+加a），
        # 不能用 _resolve_device()（它给的是挂载用的 /dev/sd1a）；netbsd 同理：mkfs_command 内部
        # 把 /dev/ldN 转成 /dev/rldN 再拼 'a'，若传进去的已是 /dev/ld1a 会变成 /dev/rld1aa（实测
        # `newfs /dev/rld1aad: No such file`）。所以 netbsd 也用整盘 self._device。
        if self._appliance_name in ("openbsd", "netbsd"):
            dev = self._device
        else:
            dev = self._resolve_device()
        line = mkfs_command(self.fs, dev, label=label, extra=extra)
        self._must(line, "mkfs(%s)" % self.fs, timeout=2 * 60 * 60)
        return self

    def _ensure_mkfs_tool(self) -> None:
        """确保 guest 里有该 fs 的 mkfs 工具（debian：apt 装 e2fsprogs/xfsprogs/btrfs-progs）。

        MEASURED: 新 debian appliance（纯文件构建，未预装 e2fsprogs）里 `mkfs.ext4: not found`——
        LXC debian rootfs 的 base 不自带 e2fsprogs。所以 ext4 也要确保。幂等：命令存在就不装；
        装到 appliance 盘（rw），下次复用。bsd 的 newfs/zpool 在 base（不用装）。
        """
        # fs -> 需要的 debian 包（None 表示 BSD base 自带，不用 apt）
        need = {"ext4": "e2fsprogs", "btrfs": "btrfs-progs", "xfs": "xfsprogs",
                "ufs": None, "ufs2": None, "zfs": None}.get(self.fs)
        if not need:
            return
        # alpine: the fs tools are BAKED INTO the appliance at build time (appliance_alpine.py), so
        # there is nothing to install and no package manager to clean — the disk is already minimal.
        if self._appliance_name == "alpine":
            self._must("command -v mkfs.%s >/dev/null 2>&1" % self.fs,
                       "check mkfs.%s present in alpine appliance" % self.fs, timeout=60)
            return
        # 装完工具后就地清理：apt 数据库/缓存 + 新装包里带的文档/翻译/man——让 appliance 盘保持干净。
        # 这是「运行期装完工具后清理」，不是构建期：工具装进本盘（rw）后，包管理器数据库对后续运行无用。
        from .slim import PKG_CLEAN
        clean = "; ".join("rm -rf /%s" % p for p in PKG_CLEAN)
        self._must("command -v mkfs.%s >/dev/null 2>&1 || "
                   "(export DEBIAN_FRONTEND=noninteractive; apt-get update -y >/dev/null 2>&1; "
                   "apt-get install -y --no-install-recommends %s)"
                   % (self.fs, need),
                   "确保 mkfs.%s 工具" % self.fs, timeout=15 * 60)
        # 装好后（无论刚装还是已在）都清一次：幂等，且把 apt 期间长出的 lists/cache 清掉。
        self.run("%s; rm -rf /usr/share/doc/* /usr/share/man/* /usr/share/locale/* "
                 "/usr/share/info/* 2>/dev/null; true" % clean, timeout=5 * 60)

    def mount(self, *, subvol: str | None = None) -> "Editor":
        """挂载目标到 mount_point。

        = 分区表（关键）=========================================================================
        目标盘可能是带 GPT 的整盘（/dev/vdb1 EFI + /dev/vdb2 根）。直接 `mount /dev/vdb` 会
        `bad superblock`——必须先定位根分区。`partition` 参数控制：
          None      挂整盘（裸文件系统盘）
          N         挂第 N 个分区
          "auto"    用 blkid 扫 /proc/partitions 的分区，按 fstype 匹配 fs、优先能当根的分区
        解析出的设备存 self._resolved_device，mount/umount 都用它。

        = btrfs 的子卷问题（关键）=================================================================
        已装系统的 btrfs 盘根通常不在顶层（subvolid=5），而在一个子卷里（`@`、`@root`、`@rootfs` 等；
        manjaro/cachyos/anduinos 用 `@`）。`mount <dev> /mnt` 只挂顶层（空的，没有 /etc），
        找不到系统文件。所以 btrfs 必须先挂顶层 → 找根子卷 → 用 `-o subvol=<name>` 重挂。
        ext4/xfs 直接挂。传 `subvol=` 可显式指定，跳过探测。
        """
        if self._appliance_name == "macos":
            # Recovery 的 bootstrap 已尝试同步 mount 目标 APFS 卷。若目标盘还没有卷（新盘/空盘），
            # bootstrap 只记录状态并照常起 agent —— 这里（agent 会话里 DiskArbitration 已起）建卷再挂。
            code, st = self.run("cat /tmp/efs.mountstate 2>/dev/null")
            state = st.strip()
            if state == "mounted":
                self._mounted = True
                return self
            # novolume / unmounted / 空：在目标盘上建 APFS 卷并挂到 MOUNT_POINT。
            disk = self._macos_target_disk
            if not disk:
                raise SystemExit("easyfsmod: macOS 目标盘未探测到（bootstrap 未写 /tmp/efs.targetdisk）")
            self._must("diskutil eraseDisk APFS easyfsmod GPT %s" % disk, "create APFS volume", timeout=600)
            # eraseDisk 会自己挂到 /Volumes/easyfsmod；确认挂点。
            self.run("mkdir -p %s" % self.mount_point)
            self.run("diskutil mount -mountPoint %s %s 2>/dev/null || true" % (self.mount_point, disk))
            self._must("[ -d %s ]" % self.mount_point, "check apfs mount")
            self._mounted = True
            return self
        self._must("mkdir -p %s" % self.mount_point, "mkdir mount point")
        dev = self._resolve_device()
        if self.fs == "btrfs":
            self._mount_btrfs(dev, subvol)
        else:
            self._must("mount %s %s" % (dev, self.mount_point), "mount " + dev)
        self._mounted = True
        return self

    # ------------------------------------------------------------------ partition resolution

    def prepare_partitions(self) -> list[str]:
        """确保目标盘的分区设备节点存在（rereadpt + mknod），返回分区列表。

        在 guest 里对整盘分区（parted/sfdisk）后、或读回带分区的盘前，先调它：appliance 没有 udev，
        /dev/vdbN 不会被自动创建；不建节点，mkfs/mount 都会 `could not find special device` /
        `bad superblock`。返回的分区可直接 mkfs/mount。
        """
        return self._partition_devices()

    def _partition_devices(self) -> list[str]:
        """枚举目标盘（self._device）上真实存在的分区设备。Linux /dev/vdbN；FreeBSD /dev/vtbd1pN；NetBSD /dev/ld1<letter>。"""
        base = self._device
        if self._appliance_name == "netbsd":
            # NetBSD 用 disklabel：分区是 ld1a, ld1b ... ld1p。内核读到 disklabel 会自动建这些节点，
            # 无需 mknod。只返回真实存在的。
            letters = "abcdefghijklmnop"
            cand = ["%s%s" % (base, c) for c in letters]
            st, out = self.run("for d in %s; do [ -e \"$d\" ] && echo \"$d\"; done" % " ".join(cand))
            return [t for t in out.split() if t.startswith(base)]
        if self._appliance_name == "freebsd":
            cand = ["%sp%d" % (base, i) for i in range(1, 17)]
            st, out = self.run("for d in %s; do [ -e \"$d\" ] && echo \"$d\"; done" % " ".join(cand))
            return [t for t in out.split() if t.startswith(base)]
        disk = base.rsplit("/", 1)[-1]   # /dev/vdb -> vdb（不能用 lstrip('/dev/')：会按字符集剥掉 v！）
        # appliance 里没有 udev/mdev 建分区节点，内核对 attach 的整盘也可能没扫分区表。三步：
        #   1) blockdev --rereadpt / partprobe 让内核重读分区表；
        #   2) 用 sysfs /sys/block/<disk>/<part>/dev（内容 "major:minor"）枚举分区——
        #      MEASURED：guest 的 awk 匹配 [0-9]+$ 失效（返回空），所以不用 awk/partitions，用 sysfs；
        #   3) 缺 /dev/<part> 就 mknod b major minor。
        self.run(
            "blockdev --rereadpt %s 2>/dev/null; partprobe %s 2>/dev/null; "
            "partx -u %s 2>/dev/null; true" % (base, base, base))
        self.run(
            "for d in /sys/block/%s/%s[0-9]*/dev; do "
            "  [ -e \"$d\" ] || continue; "
            "  n=$(basename $(dirname \"$d\")); "
            "  dev=$(cat \"$d\"); "                       # 254:17
            "  [ -e /dev/$n ] || mknod /dev/$n b ${dev%%:*} ${dev##*:}; "
            "done; true" % (disk, disk))
        # 只返回真实存在的分区。
        st, out2 = self.run(
            "for d in /dev/%s[0-9]*; do [ -e \"$d\" ] && echo \"$d\"; done" % disk)
        names = [t.strip() for t in out2.split() if t.strip()]
        return sorted(set(names), key=lambda s: (len(s), s))

    def _partition_diagnostics(self) -> str:
        disk = self._device.rsplit('/', 1)[-1]
        st, out = self.run(
            "for d in /dev/%s[0-9]*; do "
            "  echo \"== $d ==\"; blkid $d 2>&1; "
            "  echo -n 'mount ro: '; mkdir -p /tmp/_p; umount /tmp/_p 2>/dev/null; "
            "  mount -o ro $d /tmp/_p 2>&1 && { echo OK; ls /tmp/_p | head; umount /tmp/_p; } || echo FAIL; "
            "done" % disk)
        return out[-2500:]

    def _blkid_type(self, dev: str) -> str | None:
        # blkid 对刚 mknod 出来的分区可能因缓存/未探测返回空，先 `blkid -p` 探测，再读 TYPE。
        st, out = self.run("blkid -p -o value -s TYPE %s 2>/dev/null; "
                           "blkid -o value -s TYPE %s 2>/dev/null" % (dev, dev))
        for line in out.splitlines():
            t = line.strip()
            if t:
                return t
        return None

    def _resolve_omnis_device(self) -> str:
        """illumos: find the TARGET virtio-blk disk (not the appliance root) and return /dev/rdsk/<name>.

        Names are cXtYd0 with X = controller slot (root is c1t0d0 in the measured appliance; the target
        lands on another c, e.g. c3t0d0). The root disk is the one backing rpool; we get it from
        `zpool status rpool` (or `df /`) and exclude it, picking the other virtio-blk disk.
        """
        st, out = self.run(
            "format </dev/null 2>/dev/null | sed -n 's/^.*\\(c[0-9][0-9]*t[0-9][0-9]*d[0-9][0-9]*\\) .*/\\1/p'; "
            "echo '@@@'; zpool status -P rpool 2>/dev/null; echo '@@@'; df / 2>/dev/null")
        parts = out.split("@@@")
        listout = parts[0]
        rootinfo = " ".join(parts[1:])
        import re
        disks = list(dict.fromkeys(re.findall(r"c\d+t\d+d\d+", listout)))
        # root disk = any cXtYdZ named in zpool status rpool / df / output
        roots = set(re.findall(r"c\d+t\d+d\d+", rootinfo))
        cand = [d for d in disks if d not in roots]
        if len(cand) != 1:
            # fall back: the target is the non-root; if ambiguous, error with detail
            raise SystemExit(
                "easyfsmod: illumos 目标盘探测失败（disks=%r root=%r）。用 Editor(device=...) 显式指定。"
                % (disks, sorted(roots)))
        target = cand[0]
        dev = "/dev/rdsk/%s" % target
        print("easyfsmod: omnios 目标盘 = %s (root=%s)" % (dev, sorted(roots)), flush=True)
        return dev

    def _resolve_device(self) -> str:
        """按 self._partition 决定实际挂载的设备，缓存到 self._resolved_device。"""
        if self._resolved_device:
            return self._resolved_device
        if self._partition is None:
            # illumos/OmniOS: virtio-blk 盘名是 cXtYd0，X 取决于控制器插槽，不固定（实测目标盘是
            # c3t0d0，根盘 c1t0d0）。自动探测：format 列出所有 virtio-blk，排除根盘（df / 所在），
            # 取目标盘（/dev/rdsk/<name>）。显式 device 传入则跳过探测。
            if self._appliance_name == "omnios":
                self._resolved_device = self._resolve_omnis_device()
                return self._resolved_device
            # NetBSD FFS lives on disklabel partition 'a' (we disklabel + newfs the raw 'a' in
            # appliance.mkfs_command), so the mountable device is /dev/ld1a, not the whole disk.
            if self._appliance_name == "netbsd" and self.fs in ("ffs", "ffs2"):
                self._resolved_device = self._device + "a"
            elif self._appliance_name == "openbsd" and self.fs == "openbsd-ffs":
                # OpenBSD: mounted as /dev/sd1a (partition 'a' of the raw disk we disklabel+newfs'd).
                self._resolved_device = self._device + "a"
            else:
                self._resolved_device = self._device
            return self._resolved_device
        devs = self._partition_devices()
        if isinstance(self._partition, int):
            want = ("%sp%d" % (self._device, self._partition)
                    if self._appliance_name == "freebsd" else "%s%d" % (self._device, self._partition))
            if not any(d == want for d in devs):
                # 也可能设备还没出现；直接用（mount 时报错更明确）
                pass
            self._resolved_device = want
            return want
        # partition == "auto"：按 fstype 匹配，优先能当根的分区。
        fstype = {"ext4": "ext4", "xfs": "xfs", "btrfs": "btrfs",
                  "ufs": "ufs", "ufs2": "ufs", "zfs": "zfs_member",
                  "ffs": "ffs", "ffs2": "ffs"}.get(self.fs, self.fs)
        candidates = []
        for d in devs:
            t = self._blkid_type(d)
            if t and (t == fstype or (fstype == "ufs" and t.startswith("ufs"))):
                candidates.append(d)
        # blkid 对刚 mknod 的分区可能仍返回空（没有 udev 缓存）。兜底：逐个尝试 ro 挂载 + 校验根特征。
        if not candidates:
            for d in devs:
                st, out = self.run(
                    "mkdir -p /tmp/_probe; umount /tmp/_probe 2>/dev/null; "
                    "mount -o ro %s /tmp/_probe 2>/dev/null || exit 1; "
                    "if [ -d /tmp/_probe/etc ] || [ -d /tmp/_probe/@ ] || [ -d /tmp/_probe/@root ] "
                    "   || [ -d /tmp/_probe/usr ] || [ -d /tmp/_probe/bin ]; then echo CAND; fi; "
                    "umount /tmp/_probe 2>/dev/null || true" % d)
                if "CAND" in out:
                    candidates.append(d)
        if not candidates:
            raise SystemExit(
                "easyfsmod: partition='auto' 但 %s 上没找到 %s 分区（发现的分区: %s）。"
                "用 partition=<N> 显式指定，或 partition=None 挂整盘。\n%s"
                % (self._device, fstype, devs, self._partition_diagnostics()))
        # 多个候选（如 /boot 和 / 都是 ext4）：挑「能当根」的那个——挂上后含 etc/ 或 btrfs 有 @。
        best = candidates[0]
        for d in candidates:
            st, out = self.run("mkdir -p /tmp/_probe; "
                               "mount -o ro %s /tmp/_probe 2>/dev/null && "
                               "( [ -d /tmp/_probe/etc ] && echo ROOT || "
                               "  ( [ -d /tmp/_probe/@ ] || [ -d /tmp/_probe/@root ] ) && echo ROOT ); "
                               "umount /tmp/_probe 2>/dev/null || true" % d)
            if "ROOT" in out:
                best = d
                break
        self._resolved_device = best
        return best

    def _mount_btrfs(self, dev: str, subvol: str | None) -> None:
        # 顶层挂到临时点，找子卷（顶层 subvolid=5 里有 @/@root 等目录）。
        top = self.mount_point + "_top"
        self._must("mkdir -p %s" % top, "mkdir tmp mount")
        self._must("mount %s %s" % (dev, top), "mount btrfs top-level")
        try:
            if subvol is None:
                # 常见根子卷名，按优先级探测（目录存在即是）。
                cand = None
                for name in ("@", "@root", "@rootfs", "root", "ROOT"):
                    st, _ = self.run("[ -d %s/%s ] && echo yes" % (top, name))
                    if st == 0:
                        # 进一步：根子卷通常含 etc/ 或 bin/
                        st2, _ = self.run("[ -d %s/%s/etc ] || [ -d %s/%s/usr ] && echo yes"
                                          % (top, name, top, name))
                        if st2 == 0:
                            cand = name
                            break
                if cand is None:
                    # 顶层本身就是根（未用 @ 布局）：直接用 subvolid=5 重挂。
                    cand = ""  # 空 = 顶层
                subvol = cand
            self._must("umount %s" % top, "umount top after probe")
            if subvol:
                self._must("mount -o subvol=%s %s %s" % (subvol, dev, self.mount_point),
                           "mount btrfs subvol=%s" % subvol)
                self._must("echo mounted subvol=%s" % subvol, "note")
            else:
                # 顶层就是根
                self._must("mount %s %s" % (dev, self.mount_point), "mount btrfs top-level as root")
        except Exception:
            # 失败也要把临时挂载清掉，避免残留。
            self.run("umount %s 2>/dev/null || true" % top)
            raise

    def umount(self) -> "Editor":
        if self._mounted and self._appliance_name != "macos":
            # macOS: Recovery 的 bootstrap 负责 mount 目标卷；关机即卸载，editor 不 umount，
            # 以免与 Recovery 的挂载状态打架（且 bootstrap 是同步的，卷在 agent 生命周期内一直挂着）。
            self._must("sync; umount %s" % self.mount_point, "umount")
        self._mounted = False
        return self

    # ------------------------------------------------------------------ files, IN the target

    def ls(self, path: str = "/") -> list[str]:
        """List a directory of the TARGET. `path` is relative to the target root."""
        return self.agent.ls(self._target_path(path))

    def write(self, path: str, data: "str | bytes", *, mode: int | None = None) -> "Editor":
        """Write a file into the TARGET (through the appliance's agent, into the mounted fs)."""
        full = self._target_path(path)
        parent = os.path.dirname(full) or "/"
        self._must("mkdir -p %s" % shlex.quote(parent), "mkdir %s" % parent)
        raw = data.encode() if isinstance(data, str) else data
        self.agent.write(full, raw)
        if mode is not None:
            self._must("chmod %o %s" % (mode, shlex.quote(full)), "chmod %s" % full)
        return self

    def read(self, path: str) -> bytes:
        """Read a file from the TARGET."""
        return self.agent.read(self._target_path(path))

    def copy_in(self, local: pathlib.Path | str, dest: str) -> "Editor":
        """Copy a host file into the TARGET via a temp file inside the appliance (chunked)."""
        local = pathlib.Path(local)
        self.write(dest, local.read_bytes())
        return self

    def copy_out(self, src: str, local: pathlib.Path | str) -> pathlib.Path:
        """Copy a file out of the TARGET to the host."""
        out = pathlib.Path(local)
        out.write_bytes(self.read(src))
        return out

    def chroot(self, command: str, *, timeout: float = 60 * 60) -> "tuple[int, str]":
        """Run a command with the TARGET as root (`chroot /mnt sh -c '<command>'`)."""
        full = "chroot %s sh -c %s" % (self.mount_point, shlex.quote(command))
        return self.run(full, timeout=timeout)

    def _target_path(self, path: str) -> str:
        # `path` is rooted in the TARGET; the appliance sees it under the mount point.
        p = path if path.startswith("/") else "/" + path
        return self.mount_point.rstrip("/") + p

    # ------------------------------------------------------------------ output

    def close(self, output: pathlib.Path | str, *, format: str = "raw",
              size_gib: int | None = None, sparse: bool = True, zstd: bool = False) -> pathlib.Path:
        """Unmount, power off, and CONVERT the edited target to raw/qcow2 (optionally sparse/zstd)."""
        try:
            self.umount()
        finally:
            if self.hotplug and self.app is not None:
                # hotplug: detach just this disk, keep the VM running for the next open().
                try:
                    self._hotplug_detach()
                except Exception:  # noqa: BLE001
                    pass
            elif self.app is not None:
                self.app.stop()
                self.app = None
        out = pathlib.Path(output)
        if format not in ("raw", "qcow2"):
            raise SystemExit("easyfsmod: output format must be raw or qcow2, got %r" % format)
        # = 稀疏盘的大小取决于“怎么写”，不是“转一遍” ====================================
        #
        # MEASURED（8G ext4，sandbox pod）：
        #   初始空盘 139648 块；原地改一点点后 139656 块（+4KB）—— 原地写，稀疏保持。
        #   qemu-img convert -S 0   -> 16777224 块（~8G，撑满！当前 close 的 bug）
        #   qemu-img convert 默认   -> 8440 块（丢太多，连 fs 元数据都可能被当零丢，危险）
        #   qemu-img convert -S 4k  -> 8448 块（按 4k 丢全零簇，能省，但可能丢已分配的全零数据块）
        #
        # 所以：RAW -> RAW 且已是 raw 时，DIRECTLY 保留原文件（appliance 就是原地改的，稀疏天然保持），
        # 不再 convert。只有格式需要变（qcow2->raw / raw->qcow2）才 convert，且用 -S 4k 安全稀疏，
        # 绝不用 -S 0（那会撑满整盘）。
        if format == "raw" and self.target_fmt == "raw" and self.target.resolve() != out.resolve():
            # 原盘就是最终的稀疏 raw：直接稀疏拷贝（cp --sparse 保留洞，零重写）。
            subprocess.run(["cp", "--sparse=always", str(self.target), str(out)], check=True)
        elif format == "raw":
            tmp = out.with_suffix(out.suffix + ".tmp")
            conv = ["qemu-img", "convert", "-f", self.target_fmt, "-O", "raw"]
            if sparse:
                conv += ["-S", "4k"]  # 按 4k 丢全零簇；绝不用 -S 0
            subprocess.run(conv + [str(self.target), str(tmp)], check=True)
            tmp.rename(out)
        else:
            subprocess.run(["qemu-img", "convert", "-f", self.target_fmt, "-O", "qcow2", "-c",
                            str(self.target), str(out)], check=True)
        # 表观大小固定到 size_gib（只改 st_size，稀疏保持；不写任何块）。
        if size_gib and format == "raw":
            subprocess.run(["truncate", "-s", "%dG" % size_gib, str(out)], check=True)
        if zstd:
            packed = out.with_name(out.name + ".zst")
            subprocess.run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(out)],
                           check=True)
            out.unlink()
            return packed
        return out

    # ------------------------------------------------------------------ context manager

    def __enter__(self) -> "Editor":
        self._in_context = True
        if self.hotplug:
            # hotplug mode: boot the appliance ONCE with no target; disks are attached per open().
            if self.app is None:
                self.start(target=None)
        elif self.target is not None:
            self.start()
        return self

    def __exit__(self, *exc) -> None:
        if self.app is not None:
            try:
                self.umount()
            except Exception:  # noqa: BLE001
                pass
            self.app.stop()
            self.app = None

import os  # noqa: E402  (used by write(); kept low so the module reads top-down)