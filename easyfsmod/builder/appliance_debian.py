"""easyfsmod — build a COMPLETE Debian appliance with q35+OVMF firmware self-boot.

Unlike the old microvm+`-kernel` debian appliance (booted with `-kernel vmlinuz`), this builds a
GPT disk that the UEFI firmware boots by itself — the SAME shape as the FreeBSD/NetBSD/OpenBSD/
DragonFly/illumos/Solaris appliances:

    GPT: p1 ESP (160 MiB, FAT32, GRUB BOOTX64.EFI) + p2 ext4 root (complete Debian trixie)
    GRUB (standalone, memdisk grub.cfg) -> linux /boot/vmlinuz-* root=/dev/vda2 rw -> initramfs
    systemd -> systemd-networkd (DHCP 10.0.2.15) -> easyvm-agent dials 10.0.2.2:47590 (proto v2)

It is a COMPLETE Debian (debootstrap trixie: apt/dpkg/chroot/mount + full userland), so it works as
a chrootos-style base too (mount any disk, chroot in, use the distro's own tools).

Requires (build host): debootstrap, grub-efi-amd64-bin (grub-mkstandalone), mtools, dosfstools,
e2fsprogs, sgdisk. Root build needs chroot + network for `apt-get install linux-image-amd64
initramfs-tools` inside the tree.
"""
from __future__ import annotations

import os
import pathlib
import subprocess

AGENT_INSTALL = "/usr/local/bin/easyvm-agent"
AGENT_CONNECT = "10.0.2.2:47590"
ESP_MIB = 160
ROOT_MIB = int(os.environ.get("EASYFSMOD_DEBIAN_ROOT_MB", "1600"))
VARIANT = os.environ.get("EASYFSMOD_DEBIAN_VARIANT", "trixie")
MIRROR = os.environ.get("EASYFSMOD_DEBIAN_MIRROR", "http://deb.debian.org/debian")


def say(m: str) -> None:
    print("appliance_debian: %s" % m, flush=True)


def _run(argv, **kw):
    r = subprocess.run(argv, capture_output=True, text=True, **kw)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-12:]
        raise SystemExit("appliance_debian: %s failed (%d):\n%s"
                         % (" ".join(argv[:3]), r.returncode, "\n".join(tail)))
    return r


def _chroot(tree: pathlib.Path, cmd: str) -> None:
    mount = [
        ["mount", "-t", "proc", "proc", str(tree / "proc")],
        ["mount", "-t", "sysfs", "sys", str(tree / "sys")],
        ["mount", "--bind", "/dev", str(tree / "dev")],
        ["mount", "--bind", "/dev/pts", str(tree / "dev/pts")],
    ]
    # The build host's resolver — the guest's 10.0.2.3 only exists under qemu user-net, NOT during the
    # debootstrap chroot. Without the host resolv.conf, `apt-get update` inside chroot hangs/fails.
    resolv = tree / "etc/resolv.conf"
    saved = resolv.read_bytes() if resolv.exists() else None
    try:
        import shutil
        shutil.copyfile("/etc/resolv.conf", resolv)
    except OSError:
        pass
    for m in mount:
        subprocess.run(m, capture_output=True)
    try:
        _run(["chroot", str(tree), "/bin/bash", "-c", cmd])
    finally:
        for m in reversed(mount):
            subprocess.run(["umount", m[-1]], capture_output=True)
        # restore the guest resolv.conf (10.0.2.3) so the shipped disk uses qemu's DNS at runtime.
        if saved is not None:
            resolv.write_bytes(saved)


def build_debian_appliance(work: pathlib.Path, *, size_mb: int | None = None) -> pathlib.Path:
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    tree = work / "root"
    root_mib = size_mb or ROOT_MIB

    # 1) debootstrap a COMPLETE Debian (apter installed for later tool installs).
    if not (tree / "etc/os-release").exists():
        if tree.exists():
            import shutil
            shutil.rmtree(tree)
        tree.mkdir(parents=True, exist_ok=True)
        say("debootstrap %s -> %s" % (VARIANT, tree))
        _run(["debootstrap", "--arch=amd64", "--variant=minbase",
              "--include=systemd,systemd-sysv,dbus,iproute2,isc-dhcp-client,"
              "e2fsprogs,xfsprogs,btrfs-progs,util-linux,kmod,ca-certificates,curl,"
              "procps,psmisc,pciutils",
              VARIANT, str(tree), MIRROR])

    # 2) network + hostname + root password.
    (tree / "etc/hostname").write_text("easyfsmod-debian\n")
    with open(tree / "etc/hosts", "a") as f:
        f.write("127.0.1.1 easyfsmod-debian\n")
    (tree / "etc/resolv.conf").write_text("nameserver 10.0.2.3\nnameserver 1.1.1.1\n")
    netdir = tree / "etc/systemd/network"
    netdir.mkdir(parents=True, exist_ok=True)
    (netdir / "10-easyvm.network").write_text("[Match]\nType=ether\n\n[Network]\nDHCP=yes\n")

    # 3) agent (static linux binary) + systemd unit.
    agent_src = _fetch_agent(work)
    install_dst = tree / AGENT_INSTALL.lstrip("/")
    install_dst.parent.mkdir(parents=True, exist_ok=True)
    install_dst.write_bytes(pathlib.Path(agent_src).read_bytes())
    install_dst.chmod(0o755)
    unitdir = tree / "usr/local/lib/systemd/system"
    unitdir.mkdir(parents=True, exist_ok=True)
    (unitdir / "easyvm-agent.service").write_text(
        "[Unit]\nDescription=easyvm-agent - reverse-channel agent for host-side disk editing\n"
        "After=network-online.target\nWants=network-online.target\n\n"
        "[Service]\nExecStart=%s -connect %s\nRestart=always\nRestartSec=1\n\n"
        "[Install]\nWantedBy=multi-user.target\n" % (AGENT_INSTALL, AGENT_CONNECT))

    # 4) kernel + initramfs + enable units (needs chroot + apt).
    say("install kernel + initramfs inside the tree")
    (tree / "etc/apt/sources.list").write_text(
        "deb %s %s main\ndeb %s %s-updates main\n" % (MIRROR, VARIANT, MIRROR, VARIANT))
    (tree / "etc/initramfs-tools").mkdir(parents=True, exist_ok=True)
    (tree / "etc/initramfs-tools/modules").write_text(
        "virtio_pci\nvirtio_ring\nvirtio_blk\nvirtio_scsi\next4\nsr_mod\nsd_mod\nusb-storage\nxhci-pci\n")
    with open(tree / "etc/fstab", "w") as f:
        f.write("/dev/vda2 / ext4 defaults 0 1\n"
                "proc /proc proc defaults 0 0\n"
                "sysfs /sys sysfs defaults 0 0\n"
                "devtmpfs /dev devtmpfs defaults 0 0\n")
    _chroot(tree, r"""
set -e
export DEBIAN_FRONTEND=noninteractive
# apt index can fail transiently on pod DNS; retry a few times before giving up.
for i in 1 2 3 4 5; do apt-get update -qq >/tmp/aptlog 2>&1 && break; sleep 5; done
apt-get install -y -qq linux-image-amd64 initramfs-tools grub-common >/tmp/aptlog 2>&1 || { cat /tmp/aptlog; exit 1; }
echo 'root:vmpass1' | chpasswd
systemctl enable systemd-networkd >/dev/null 2>&1
systemctl enable systemd-networkd-wait-online.service >/dev/null 2>&1 || true
mkdir -p /etc/systemd/system/network-online.target.wants
ln -sf /usr/lib/systemd/system/systemd-networkd-wait-online.service /etc/systemd/system/network-online.target.wants/systemd-networkd-wait-online.service
systemctl enable easyvm-agent.service >/dev/null 2>&1
systemctl enable serial-getty@ttyS0.service >/dev/null 2>&1 || true
update-initramfs -u -k all >/tmp/iu.log 2>&1 || { cat /tmp/iu.log; exit 1; }
""")

    # 5) GRUB standalone BOOTX64.EFI embedding a grub.cfg that loads THIS tree's kernel by filename.
    krel = sorted(p.name[len("vmlinuz-"):] for p in (tree / "boot").glob("vmlinuz-*"))[-1]
    efidir = work / "efibuild"
    (efidir / "boot/grub").mkdir(parents=True, exist_ok=True)
    (efidir / "boot/grub/grub.cfg").write_text(
        "set timeout=3\nset default=0\n"
        "serial --unit=0 --speed=115200\nterminal_input serial console\nterminal_output serial console\n"
        "menuentry \"FileOS Debian (complete)\" {\n"
        "    search --no-floppy --set=root --file /boot/vmlinuz-%s\n"
        "    linux /boot/vmlinuz-%s root=/dev/vda2 rootfstype=ext4 rw console=ttyS0,115200\n"
        "    initrd /boot/initrd.img-%s\n}\n" % (krel, krel, krel))
    efi = efidir / "BOOTX64.EFI"
    _run(["grub-mkstandalone", "--format=x86_64-efi", "--output=%s" % efi,
          "--modules=part_gpt part_msdos fat ext2 search search_fs_file serial terminal linux normal configfile echo",
          "--locales=", "--fonts=",
          "boot/grub/grub.cfg=%s" % (efidir / "boot/grub/grub.cfg")])

    # 5.5) SLIM: strip to {chroot + agent + network + fs-edit}. Aggressive by default (E2E-proven:
    # boot->agent->DHCP->chroot->mkfs/mount). Opt out with EASYFSMOD_SLIM=0 to keep a full desktop-ish
    # userland. This is what shrinks the published disk (~853 MiB -> ~384 MiB tree).
    if os.environ.get("EASYFSMOD_SLIM", "aggressive") != "0":
        from ..slim import slim_aggressive
        slim_aggressive(tree, "debian")

    # 6) assemble GPT: p1 ESP(FAT32, BOOTX64.EFI) + p2 ext4 root.
    say("assemble GPT disk")
    root_img = work / "root.img"
    _run(["truncate", "-s", "%dM" % root_mib, str(root_img)])
    _run(["mke2fs", "-q", "-t", "ext4", "-F", "-L", "root", "-d", str(tree), str(root_img)])
    esp_img = work / "esp.img"
    _run(["truncate", "-s", "%dM" % ESP_MIB, str(esp_img)])
    _run(["mkfs.vfat", "-F32", "-n", "EFI", str(esp_img)])
    for d in ("::/EFI", "::/EFI/BOOT"):
        subprocess.run(["mmd", "-i", str(esp_img), d], capture_output=True)
    _run(["mcopy", "-i", str(esp_img), str(efi), "::/EFI/BOOT/BOOTX64.EFI"])

    img = work / "easyfsmod-debian.raw"
    esp_sect = 2048
    esp_cnt = ESP_MIB * 2048
    root_start = esp_sect + esp_cnt
    root_cnt = root_img.stat().st_size // 512
    total = root_start + root_cnt + 2048
    _run(["truncate", "-s", str(total * 512), str(img)])
    _run(["sgdisk", "-a", "1", "-o", str(img)])
    _run(["sgdisk", str(img), "-n", "1:%d:%d" % (esp_sect, esp_sect + esp_cnt - 1), "-t", "1:ef00", "-c", "1:EFI"])
    _run(["sgdisk", str(img), "-n", "2:%d:%d" % (root_start, root_start + root_cnt - 1), "-t", "2:8300", "-c", "2:root"])
    _run(["dd", "if=%s" % esp_img, "of=%s" % img, "bs=512", "seek=%d" % esp_sect, "conv=notrunc", "status=none"])
    _run(["dd", "if=%s" % root_img, "of=%s" % img, "bs=512", "seek=%d" % root_start, "conv=notrunc", "status=none"])

    # 7) compress + clean.
    packed = img.with_name(img.name + ".zst")
    _run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(img)])
    img.unlink(missing_ok=True)
    say("done: %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
    return packed


def _fetch_agent(work: pathlib.Path) -> pathlib.Path:
    """Static linux easyvm-agent. Prefer a local copy, else download from the release."""
    for cand in (work / "easyvm-agent-linux-amd64", work / "easyvm-agent"):
        if cand.exists() and cand.stat().st_size > 0:
            return cand
    dest = work / "easyvm-agent-linux-amd64"
    url = ("https://github.com/easydev-org/easyvm-agent/releases/latest/download/"
           "easyvm-agent-linux-amd64")
    say("fetch %s" % url)
    import urllib.request
    with urllib.request.urlopen(url, timeout=600) as r, open(dest, "wb") as f:
        f.write(r.read())
    return dest


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="appliance_debian.py")
    ap.add_argument("work_pos", nargs="?", default=None)
    ap.add_argument("--work", default=None)
    ap.add_argument("--size-mb", type=int, default=None)
    a = ap.parse_args()
    work = pathlib.Path(a.work or a.work_pos or os.environ.get("EASYVM_WORK", "/work"))
    build_debian_appliance(work, size_mb=a.size_mb)
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
