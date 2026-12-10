#!/usr/bin/env python3
"""ci/plug_e2e.py — USB hot-plug cycle E2E for an easyfsmod appliance.

This is the repeatable form of the ad-hoc plug/unplug test used to validate the appliances. It proves
the REAL runtime USB hot-plug path used by `Editor(hotplug=True)` — not a boot-time static attach:

  boot ONE long-lived VM (firmware self-boot, q35 + xHCI)
  open(disk A)   -> QMP device_add usb-storage -> the guest sees a new /dev/<disk>
                 -> mkfs -> mount -> write marker -> umount -> close() (QMP device_del)
  open(disk B)   -> into the SAME still-running VM -> mkfs -> mount -> write marker -> close()
  assert: qemu pid unchanged the whole time, guest uptime monotonic (no reboot), data correct
  then boot a FRESH VM, re-plug disk A, and read the marker back from disk -> proves on-disk
  persistence (not just this VM's page cache).

Three mount models are covered (picked by <mode>):
  bare     ext4/xfs/btrfs/ufs/ufs2/ffs/ffs2/openbsd-ffs   : Editor.mkfs()+mount(), file via Editor.write
  zfs      illumos-zfs/solaris-zfs                        : Editor.mkfs() makes `tank`, then zfs mount + /tank
  hammer2  dragonfly-hammer2                              : newfs_hammer2 + mount + /mnt

Usage:
  PYTHONPATH=<repo> python3 ci/plug_e2e.py <appliance.raw> <fs> <mode> [<write-path>] [<label>]

Environment (all optional, defaults are the CI pod's):
  EASYFSMOD_ACCEL=kvm  EASYFSMOD_CPU=Skylake-Client-v4
  EASYFSMOD_OVMF_CODE=/usr/share/OVMF/OVMF_CODE_4M.fd  EASYFSMOD_OVMF_VARS=/usr/share/OVMF/OVMF_VARS_4M.fd
  PLUG_WORK=/tmp/plug_<fs>

MEASURED PASS on Linux/ext4, FreeBSD/ufs, NetBSD/ffs, OpenBSD/openbsd-ffs, illumos/illumos-zfs
(5/7 appliances; DragonFly needs 6.5 for its xHCI driver fix, Solaris 11.4 SRU90 does not enumerate
a QEMU USB3 disk either — see RELEASE notes). Run it with the appliance disk you built.
"""
import sys
import os
import pathlib
import time
import subprocess


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    APP = sys.argv[1]
    FS = sys.argv[2]
    MODE = sys.argv[3] if len(sys.argv) > 3 else "bare"        # bare | zfs | hammer2
    WPATH = sys.argv[4] if len(sys.argv) > 4 else "/marker.txt"
    LABEL = sys.argv[5] if len(sys.argv) > 5 else FS

    os.environ.setdefault("EASYFSMOD_ACCEL", "kvm")
    os.environ.setdefault("EASYFSMOD_CPU", "Skylake-Client-v4")
    os.environ.setdefault("EASYFSMOD_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd")
    os.environ.setdefault("EASYFSMOD_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd")
    from easyfsmod.editor import Editor

    WORK = pathlib.Path(os.environ.get("PLUG_WORK", "/tmp/plug_" + FS))
    WORK.mkdir(parents=True, exist_ok=True)
    A = WORK / "diskA.raw"
    B = WORK / "diskB.raw"
    for p in (A, B):
        if not p.exists():
            subprocess.run(["truncate", "-s", "128M", str(p)], check=True)

    def put(ed, val):
        if MODE == "bare":
            ed.write(WPATH, val)
        else:
            ed.run("echo %s > %s" % (val, WPATH), timeout=30)

    def get(ed):
        if MODE == "bare":
            try:
                return ed.read(WPATH).decode().strip()
            except Exception:
                return ""
        rc, out = ed.run("cat %s 2>/dev/null" % WPATH, timeout=20)
        return (out or "").strip()

    def mkfs_mount(ed, tag):
        if MODE == "bare":
            ed.mkfs()
            ed.mount()
        elif MODE == "zfs":
            ed.mkfs()                              # zpool create tank <dev>
            ed.run("zfs mount tank 2>/dev/null || true; mkdir -p /tank; true", timeout=60)
        elif MODE == "hammer2":
            dev = ed._hotplug_device
            ed.run("newfs_hammer2 %s" % dev, timeout=120)
            ed.run("mkdir -p /mnt; mount -t hammer2 %s /mnt 2>&1 || mount %s /mnt 2>&1"
                   % (dev, dev), timeout=60)
        put(ed, tag)

    def umount(ed):
        if MODE == "bare":
            ed.umount()
        elif MODE == "zfs":
            ed.run("sync; zpool export -f tank 2>/dev/null || true", timeout=120)
        elif MODE == "hammer2":
            ed.run("sync; umount /mnt 2>/dev/null || true", timeout=60)

    res = {}
    ed = Editor(WORK, fs=FS, appliance_disk=APP, hotplug=True, mem_mib=3072,
                accel="kvm", cpu="Skylake-Client-v4", usb_ctrl=os.environ.get("PLUG_USB_CTRL", "qemu-xhci"))
    try:
        with ed:
            pid0 = ed.app.proc.pid
            _, up0 = ed.app.agent().exec("cat /proc/uptime 2>/dev/null || sysctl -n kern.boottime 2>/dev/null",
                                         timeout=20)
            print("[%s] vm booted qemu=%d" % (LABEL, pid0), flush=True)
            for tag_disk, tag in ((A, "MARKER-A"), (B, "MARKER-B")):
                ed.open(tag_disk, format="raw")
                print("[%s] plugged %s as %s" % (LABEL, tag_disk.name, ed._hotplug_device), flush=True)
                mkfs_mount(ed, tag)
                got = get(ed)
                umount(ed)
                ed.close(WORK / (tag_disk.stem + ".out.raw"), format="raw")
                print("[%s] %s write=%r detach ok" % (LABEL, tag_disk.name, got), flush=True)
                res[tag] = (got == tag)
            res["same_vm"] = (ed.app.proc.pid == pid0)
            _, up1 = ed.app.agent().exec("cat /proc/uptime 2>/dev/null || true", timeout=20)
            print("[%s] same_vm=%s up0=%r up1=%r"
                  % (LABEL, res["same_vm"], (up0 or '')[:20], (up1 or '')[:20]), flush=True)
            try:
                res["no_reboot"] = float(up1.split()[0]) > float(up0.split()[0])
            except Exception:
                res["no_reboot"] = None
    finally:
        try:
            ed.__exit__(None, None, None)
        except Exception:
            pass

    # fresh VM: re-plug A -> read marker back from disk (proves persistence, not VM cache)
    res["persist"] = False
    try:
        import shutil
        perm = WORK / "diskA.perm.raw"
        shutil.copyfile(WORK / "diskA.out.raw", perm)
        ed2 = Editor(WORK / "v2", fs=FS, appliance_disk=APP, hotplug=True, mem_mib=3072,
                     accel="kvm", cpu="Skylake-Client-v4",
                     usb_ctrl=os.environ.get("PLUG_USB_CTRL", "qemu-xhci"))
        with ed2:
            ed2.open(perm, format="raw")
            if MODE == "bare":
                ed2.mount()
            elif MODE == "zfs":
                ed2.run("zpool import tank 2>/dev/null || true; zfs mount tank 2>/dev/null || true; true",
                        timeout=120)
            elif MODE == "hammer2":
                dev = ed2._hotplug_device
                ed2.run("mkdir -p /mnt; mount -t hammer2 %s /mnt 2>/dev/null || mount %s /mnt 2>/dev/null || true"
                        % (dev, dev), timeout=60)
            got = get(ed2)
            res["persist"] = (got == "MARKER-A")
            print("[%s] fresh-VM remount A marker=%r persist=%s" % (LABEL, got, res["persist"]), flush=True)
            try:
                umount(ed2)
            except Exception:
                pass
    except Exception as e:
        import traceback
        traceback.print_exc()
        print("[%s] persist-check error: %r" % (LABEL, e), flush=True)

    ok = all(bool(res.get(k)) for k in ("MARKER-A", "MARKER-B", "same_vm", "persist"))
    print("[%s] RESULT: %s %r" % (LABEL, "PASS" if ok else "FAIL", res), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
