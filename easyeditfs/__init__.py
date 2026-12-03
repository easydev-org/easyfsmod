"""easyeditfs — edit a disk image's filesystem from the host, by driving an appliance's easyvm-agent.

    from easyeditfs import Editor
    with Editor(work="/tmp/e", fs="ext4",
                kernel=".../vmlinuz", appliance_disk=".../debian.raw") as ed:
        ed.open("disk.qcow2").mount()                # /dev/vdb already has a fs -> mount
        ed.write("/etc/motd", "hello\\n")
        print(ed.ls("/etc"))
        ed.umount().close("out.raw", format="raw", size_gib=128)

    # or make a fresh filesystem first:
    with Editor(..., fs="zfs", kernel=".../freebsd-kern.bin", appliance_disk=".../freebsd.raw") as ed:
        ed.open("blank.qcow2").mkfs().mount() ...

THE SCRIPT RUNS ON THE HOST. There is no daemon and no QEMU Guest Agent: the library starts qemu
directly, attaches the target disk as /dev/vdb, and talks to `easyvm-agent` (a static Go HTTP agent,
easydev-org/easyvm-agent) that the APPLIANCE boots. The appliance's own kernel and mkfs/newfs/zpool do
the filesystem work, so ext4/xfs/btrfs are edited by a Debian appliance and UFS2/ZFS by a FreeBSD one.

WHAT NEEDS TO BE ON THE HOST: `qemu-system-x86_64`, `qemu-img`, and (for speed) `/dev/kvm`; TCG is a
fallback. The appliance IMAGE supplies the fs tools and the agent; it is published to ghcr as
`easyeditfs-debian` / `easyeditfs-freebsd` (see `easyeditfs/images.py`).
"""
from .agent import Agent, AgentError
from .launch import Appliance
from .editor import Editor
from .appliance import family_for, mkfs_command

__all__ = ["Editor", "Appliance", "Agent", "AgentError", "family_for", "mkfs_command"]
__version__ = "0.1.0"