"""easyfsmod.macos — boot a minimal macOS Recovery as the APFS appliance, edit an APFS volume.

= WHY RECOVERY, AND WHY NOT AN INSTALL ==================================================

APFS read-write with Apple's own tooling exists only in a macOS userland: `diskutil` mounts the
volume, and the files are edited through the mounted path. libguestfs's APFS support is effectively
read-only and carries the wrong tools, so the only reliable appliance for APFS is A macOS userland.

This module takes the SMALLEST such userland — macOS Recovery — and uses it as a boot disk for one
job: mount an EXISTING APFS volume and expose file read/write over easyvm-agent. It does NOT install
macOS (that is easyvm-macos's `startosinstall` leg, a different driver). It does not erase anything.

= HOW OUR SCRIPT GETS TO RUN INSTEAD OF THE RECOVERY MENU ==============================

Recovery boots `rc.cdrom.sh`, whose FIRST block is a comment header, and whose own path ends at
`/usr/libexec/recoveryosd` — the "Reinstall macOS / Disk Utility / ..." menu. We rewrite both, with a
replacement of the SAME LENGTH inside the DMG's compressed data fork:

    rc.cdrom.sh's comment block  ->  one line that curls a bootstrap from the host and runs it
    /usr/libexec/recoveryosd     ->  /private/etc/rc.cdrom.sh

So the menu never appears: at the moment Recovery would draw it, it runs OUR bootstrap instead.

= THE BOOTSTRAP RUNS SYNCHRONOUSLY, WHICH IS MEASURED, NOT ASSUMED ===================

MEASURED (easyvm-macos): `diskutil` from a FORKED/background subshell inside `rc.cdrom.sh` answers
`DiskArbitration framework being unavailable` for 6+ minutes; the SAME `diskutil` run SYNCHRONOUSLY in
that same context answers correctly at t=0. So the bootstrap mounts the target volume in the
synchronous path, THEN starts the agent. The agent only does file-level ops on the already-mounted
path — it never calls `diskutil`.

= THE CHANNEL =========================================================================

QEMU user-net: the guest reaches the host at 10.0.2.2 (an alias for the host's loopback). So the
bootstrap is baked to fetch from `http://10.0.2.2:<HTTP_PORT>/easyfsmod-macos.sh`, the host serves that
and the darwin agent over a small HTTP server bound to 127.0.0.1:<HTTP_PORT>, and the agent LISTENS on
<AGENT_PORT> inside the guest, which qemu forwards to a host-local port (`hostfwd`). That is the same
shape every other easyfsmod appliance uses — no daemon, no reverse channel, no tap.
"""
from __future__ import annotations

import plistlib
import struct
import zlib

# The darwin agent LISTENS here; qemu `hostfwd` forwards 127.0.0.1:<hostport> -> guest:<AGENT_PORT>.
AGENT_PORT = 47590
# The host HTTP server that serves the bootstrap + agent to Recovery at 10.0.2.2. BAKED into the DMG
# patch, so it must be the same at build and run time (like openbsd's :80). Override with
# EASYFSMOD_MACOS_HTTP_PORT, but a rebuild is needed if you change it.
HTTP_PORT = 47591

# AppleSMC OSK — the key qemu's isa-applesmc device presents to XNU. Same constant easyvm-macos uses.
OSK = ("ourhardworkbythesewordsguardedpleasedontsteal(c)AppleComputerInc")

# The CPU model easyvm-macos boots Sonoma Recovery with. Named the same way so a change is visible.
CPU_MODEL = ("Skylake-Client-v4,vendor=GenuineIntel,vmx=off,vmware-cpuid-freq=on,-pdpe1gb,"
             "+invtsc,+ssse3,+sse4.2,+popcnt,+avx,+avx2,+aes,+fma,+bmi1,+bmi2,+smep,+xsave,"
             "+xsaveopt,+xgetbv1,+movbe,+rdrand,check")

# The volume the bootstrap mounts the target at, and Editor uses as its root. Fixed so the host and
# the guest agree without a handshake.
MOUNT_POINT = "/Volumes/easyfsmod"

# Assets pulled from easydev-org/easyvm-macos (one tag, one file), the same artifacts its install leg
# uses. The Recovery image is Apple's; the firmware is OpenCore + its OVMF; the agent is our darwin
# build. None is republished here — the runtime image just carries the bytes.
ASSETS = {
    # macOS 15 (Sequoia) recovery: MEASURED to boot to Recovery on this runner (easyvm-macos's
    # macos-15 install succeeded 2026-12-02), whereas the 14 (Sonoma) image stalls mid-boot here
    # (easyvm-macos's own macos-14 leg fails today with "the guest never reached the share"). APFS
    # editing does not care which macOS userland runs, so we use the recovery that boots.
    # Override with EASYFSMOD_MACOS_RECOVERY_TAG (e.g. macos-recovery-sonoma).
    "recovery.dmg": os.environ.get("EASYFSMOD_MACOS_RECOVERY_TAG", "macos-recovery-sequoia"),
    "boot.img": "macos-firmware-15-boot",
    "macos.rom": "macos-firmware-15-rom",
    "macos.vars.template": "macos-firmware-15-vars",
    "easyvm-agent-macos-amd64": "macos-asset-easyvm-agent",
}

# = THE DMG PATCH ======================================================================
#
# Verbatim from the Sonoma Recovery image's rc.cdrom.sh, so the replacement is the exact same length.
SCRIPT_ORIGINAL = b'''#
# launchd passes the "boot mode" to us, if one is set for this boot
#
# in certain boot modes, we tell diskarbitrationd not to automatically
# mount any other volumes. This has to happen here, before launchd
# starts all the daemons, so we can be sure it is set before diskarbitrationd
# starts up.
'''

RECOVERY_ORIGINAL = b"/usr/libexec/recoveryosd"
RECOVERY_REPLACEMENT = b"/private/etc/rc.cdrom.sh"

UDRW = 0x00000001
UDZO = 0x80000005

SCRIPT_NAME = "easyfsmod-macos.sh"


def _be32(d: bytes, o: int) -> int:
    return struct.unpack_from(">I", d, o)[0]


def _be64(d: bytes, o: int) -> int:
    return struct.unpack_from(">Q", d, o)[0]


def _find_all(d: bytes, n: bytes):
    start = 0
    while True:
        o = d.find(n, start)
        if o < 0:
            return
        yield o
        start = o + 1


def bootstrap_line(share_url: str) -> bytes:
    """The one line that replaces rc.cdrom.sh's header: fetch and run our bootstrap, once.

    It retries (the network is not up at the very first instant), guards against a re-exec of
    rc.cdrom.sh, and runs the script in the SAME synchronous context that can see the disks.
    """
    body = ("[ -e /tmp/efs ]||{ :>/tmp/efs; n=0;while [ $n -lt 120 ];do "
            "curl -fsS -m5 '%s/%s' -o /tmp/efs.sh&&{ sh /tmp/efs.sh;break;};"
            "n=$((n+1));sleep 3;done; }\n" % (share_url.rstrip("/"), SCRIPT_NAME)).encode()
    if len(body) + 2 > len(SCRIPT_ORIGINAL):
        raise ValueError("bootstrap is %d bytes, the block only holds %d"
                         % (len(body), len(SCRIPT_ORIGINAL) - 2))
    pad = len(SCRIPT_ORIGINAL) - len(body)
    return body + b"#" + b" " * (pad - 2) + b"\n"


def patch_image(path: str, share_url: str) -> None:
    """Patch `path` in place so Recovery runs a bootstrap fetched from `share_url`. Raises on any doubt.

    Both targets live inside a zlib-compressed run of the DMG's data fork. The trailer is not rewritten,
    so the replacement is padded to the ORIGINAL's exact length and the recompressed run must fit its
    original slot. Every step is checked; a half-patched Recovery still boots and still looks normal,
    which is the worst failure — so a patch that cannot be verified is refused.
    """
    repl = bootstrap_line(share_url)
    assert len(repl) == len(SCRIPT_ORIGINAL)
    assert len(RECOVERY_REPLACEMENT) == len(RECOVERY_ORIGINAL)
    patches = (
        ("rc.cdrom.sh bootstrap", SCRIPT_ORIGINAL, repl),
        ("recoveryosd launch path", RECOVERY_ORIGINAL, RECOVERY_REPLACEMENT),
    )

    with open(path, "r+b") as img:
        img.seek(0, 2)
        size = img.tell()
        if size < 512:
            raise ValueError("not a DMG: only %d bytes" % size)
        img.seek(size - 512)
        koly = img.read(512)
        if koly[:4] != b"koly":
            raise ValueError("no UDIF koly trailer: not a DMG image")

        data_fork = _be64(koly, 24)
        xml_off = _be64(koly, 216)
        xml_len = _be64(koly, 224)
        img.seek(xml_off)
        plist = plistlib.loads(img.read(xml_len))

        matches = {name: [] for name, _, _ in patches}
        chunks = {}

        for bi, blkx in enumerate(plist["resource-fork"]["blkx"]):
            mish = blkx["Data"]
            if mish[:4] != b"mish":
                continue
            data_off = _be64(mish, 24)
            for ri in range((len(mish) - 204) // 40):
                e = 204 + ri * 40
                run_type = _be32(mish, e)
                if run_type not in (UDRW, UDZO):
                    continue
                sectors = _be64(mish, e + 16)
                coff = _be64(mish, e + 24)
                clen = _be64(mish, e + 32)
                poff = data_fork + data_off + coff
                img.seek(poff)
                stored = img.read(clen)
                if len(stored) != clen:
                    raise ValueError("short read in chunk %d/%d" % (bi, ri))
                decoded = stored if run_type == UDRW else zlib.decompress(stored)
                if len(decoded) != sectors * 512:
                    raise ValueError("chunk %d/%d size mismatch" % (bi, ri))
                key = (bi, ri)
                found = False
                for name, original, _ in patches:
                    for o in _find_all(decoded, original):
                        matches[name].append((key, o))
                        found = True
                if found:
                    chunks[key] = dict(run_type=run_type, sectors=sectors,
                                       poff=poff, clen=clen, decoded=decoded)

        for name, _, _ in patches:
            if len(matches[name]) != 1:
                raise ValueError("expected exactly one %s, found %d"
                                 % (name, len(matches[name])))

        for key, ch in chunks.items():
            patched = bytearray(ch["decoded"])
            for name, original, replacement in patches:
                for mk, o in matches[name]:
                    if mk != key:
                        continue
                    end = o + len(original)
                    if bytes(patched[o:end]) != original:
                        raise ValueError("%s moved before patching" % name)
                    patched[o:end] = replacement
            patched = bytes(patched)
            if len(patched) != len(ch["decoded"]):
                raise ValueError("patched chunk changed logical size")
            if ch["run_type"] == UDRW:
                stored = patched
                if len(stored) != ch["clen"]:
                    raise ValueError("raw chunk changed physical size")
            else:
                compressed = zlib.compress(patched, 9)
                if len(compressed) > ch["clen"]:
                    raise ValueError("chunk %d/%d grew from %d to %d compressed bytes"
                                     % (key[0], key[1], ch["clen"], len(compressed)))
                stored = compressed + b"\0" * (ch["clen"] - len(compressed))
            img.seek(ch["poff"])
            img.write(stored)


def bootstrap_script(share_url: str) -> str:
    """The script Recovery runs, synchronously, instead of drawing its menu.

    It waits for DiskArbitration, picks the target virtio-blk disk (NOT the recovery media), mounts its
    first APFS volume at MOUNT_POINT WITHOUT erasing, then starts the agent LISTENING on AGENT_PORT so
    qemu's hostfwd reaches it. No install, no erase, no `startosinstall`.
    """
    _script = r'''#!/bin/sh
# easyfsmod: run INSIDE macOS Recovery to turn it into an APFS-editing appliance.
# Synchronous by design: diskutil needs the rc.cdrom.sh DiskArbitration session, not a forked one.
PATH=/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin
export PATH
SHARE="__SHARE__"
MOUNT="__MOUNT__"
LOG=/var/log/easyfsmod-macos.log
exec >> "$LOG" 2>&1
say() { echo "[efs] $*" >&2; echo "[efs] $*" > /dev/console 2>/dev/null || :; }

say "starting $(date)"

# 1 - WAIT FOR DiskArbitration. Until it answers, `diskutil list` prints the framework error.
n=0
while :; do
    if diskutil list physical >/tmp/efs.disks 2>/dev/null && ! grep -qi "DiskArbitration" /tmp/efs.disks; then
        break
    fi
    n=$((n + 1))
    [ "$n" -ge 150 ] && { say "DiskArbitration never came up"; exit 1; }
    sleep 2
done
say "disk layer is up"

# 2 - PICK THE TARGET: a writable VirtIO block disk >= 1 GiB. That excludes OpenCore's boot.img
#     (268 MB) and the read-only recovery USB, without naming a disk number that changes per boot.
DISK=""
for dev in $(diskutil list physical 2>/dev/null | sed -nE 's#^/dev/(disk[0-9]+).*#\1#p'); do
    info=$(diskutil info "/dev/$dev" 2>/dev/null) || continue
    printf '%s\n' "$info" | grep -qi "VirtIO" || continue
    printf '%s\n' "$info" | grep -Eq '^[[:space:]]*(Read-Only (Media|Device)|(Media|Device) Read-Only):[[:space:]]*Yes' && continue
    size=$(printf '%s\n' "$info" | sed -nE 's/.*Disk Size:.*\(([0-9]+) Bytes\).*/\1/p' | head -n1)
    case "$size" in ''|*[!0-9]*) continue ;; esac
    [ "$size" -ge $((1024 * 1024 * 1024)) ] || continue
    say "candidate /dev/$dev ($size bytes)"
    DISK="$dev"
done
[ -n "$DISK" ] || { say "no writable VirtIO disk >= 1 GiB"; exit 1; }
say "target is /dev/$DISK"
# report the disk name so the host can address it (mkfs). The agent reads this small file.
echo "/dev/$DISK" > /tmp/efs.targetdisk
echo "/dev/$DISK" > /var/log/efs.targetdisk

# 3 - MOUNT AN EXISTING APFS VOLUME (DO NOT ERASE). If the disk has no volume yet (fresh blank disk),
#     record that and still start the agent; the host can create + mount a volume in the agent session
#     (DiskArbitration is up by then). Editing an existing volume is the normal case — no mkfs.
VOL=$(diskutil list "/dev/$DISK" 2>/dev/null | sed -nE 's#^[[:space:]]*[0-9]+:.*(disk[0-9]+s[0-9]+).*#\1#p' | head -n1)
if [ -n "$VOL" ]; then
    say "target volume is /dev/$VOL"
    mkdir -p "$MOUNT"
    if diskutil mount -mountPoint "$MOUNT" "/dev/$VOL" 2>/dev/null || diskutil mount "/dev/$VOL" 2>/dev/null; then
        # a couple of mount point spellings are possible; make sure it is at MOUNT.
        mount | grep -q " on $MOUNT " || diskutil mount -mountPoint "$MOUNT" "/dev/$VOL" 2>/dev/null || true
        say "mounted $VOL at $MOUNT"
        echo mounted > /tmp/efs.mountstate
    else
        say "volume $VOL exists but mount failed; leaving to the host"
        echo unmounted > /tmp/efs.mountstate
    fi
else
    say "no APFS volume on /dev/$DISK yet (blank target); host will create one"
    echo novolume > /tmp/efs.mountstate
fi

# 4 - INSTALL + START THE AGENT. It LISTENS on AGENT_PORT; qemu hostfwd reaches it from the host.
AGENT=/usr/local/bin/easyvm-agent
mkdir -p /usr/local/bin /var/log
curl -fsS --max-time 120 "$SHARE/easyvm-agent-macos-amd64" -o "$AGENT.new" || { say "agent fetch failed"; exit 1; }
chmod 755 "$AGENT.new"
mv "$AGENT.new" "$AGENT"
say "agent installed; starting on port __AGENT_PORT__"
"$AGENT" -port __AGENT_PORT__ >/var/log/easyvm-agent.log 2>&1 &
say "agent started"
'''  # (do NOT use %-format here: the shell script has printf %s / sed %% sequences)
    return (_script
            .replace("__SHARE__", share_url.rstrip("/"))
            .replace("__MOUNT__", MOUNT_POINT)
            .replace("__AGENT_PORT__", str(AGENT_PORT)))