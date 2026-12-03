"""easyvm — configure a guest by BOOTING IT, not by chroot.

= THE POINT, AND WHY IT REPLACES chroot ==============================================

A distribution's own package manager, run under `chroot` on a foreign host, is a program pretending
to be on a machine it is not. Every special case this repository accumulated is a symptom of that
pretence:

    pacman --disable-sandbox      because pacman 7 drops to an `alpm` user the chroot has no account
                                  for, so every download answered "switching to sandbox user failed"
    /etc/mtab written by hand     because pacman 7 links libmount, which parses the mount table, and
                                  an empty file parses to "no filesystems" so every transaction was
                                  refused with "could not determine filesystem mount points"
    pacman-key --init             because the LXC tree carries no keyring
    /dev/null via mknod           because gpg opens it and the tree's /dev is empty
    /dev/pts, machine-id, ...     because systemd's postinst reads /proc and a chroot has none

None of those exist on a REAL machine. So the guest is booted, and the configuration runs where it
was always meant to run: INSIDE the guest, as its own root, with its own /proc and its own /dev.

= THE NAME: `easyvm-bootstrap.sh` ===================================================

EVERY LAYER OF THE BOOTSTRAP USES THIS ONE NAME, so a reader who sees any of them can find the rest:

    shared volume     <work>/shared/easyvm-bootstrap.sh   the script the host writes before the boot
    guest file        /tmp/easyvm-bootstrap.sh            where the unit/rc.local fetches it
    systemd unit      easyvm-bootstrap.service            the oneshot that fetches and runs it
    done marker       /var/lib/easyvm-bootstrapped        ConditionPathExists skips a second run
    console marker    EASYVM-BOOTSTRAP-DONE / -FAILED     the line a caller waits for

"bootstrap" NOT "seed": the script does not seed anything (there is no PRNG, no seed data); it
CONFIGURES the guest on its first boot - installs packages, enables units - which is what the word
means here. "bootstrap" alone would collide with `freebsd.py`'s bootstrap TOOLCHAIN (build-time tools),
which is why every layer carries the `easyvm-` prefix.

= HOW A SCRIPT GETS INTO A GUEST THAT HAS NO NETWORK UNTIL IT BOOTS ==================

`put_share` writes the script into the daemon's HTTP share BEFORE the boot; the boot unit is a file
this module writes into the unpacked root tree (a plain `write_text` - NOT a mount, NOT a chroot);
and the unit fetches the script from the bridge the first time the guest has an address.

    Linux      /etc/systemd/system/easyvm-bootstrap.service   WantedBy=multi-user.target
    BSD        /etc/rc.local                             called by /etc/rc at the end of boot

The unit ends by writing a marker to the console (`EASYVM-BOOTSTRAP-DONE`), so the evidence a caller waits
for is the one line the guest promises, not a picture and not a guess.

= WHAT THE CALLER PROVIDES ==========================================================

    tree       the unpacked root filesystem, already carrying the distribution's files
    family     "systemd" | "rc"  - which boot hook to write
    script     the shell that runs IN the guest (package manager, accounts, services)
    args       the qemu argv (the kernel, the disk, a tap)
    needs      files the boot needs beside the disk (the kernel image, etc.)
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import shutil
import subprocess
import sys

from easyvm.asyncvm import AsyncEasyVM, budget
from easyvm.progress import step as log_step

# THE MARKER THE GUEST ITSELF WRITES WHEN THE SCRIPT HAS FINISHED. Not the script's exit status -
# a console carries no status - but a line it prints last, so its presence means "every command
# above ran, and this one ran after them".
DONE = "EASYVM-BOOTSTRAP-DONE"
FAIL = "EASYVM-BOOTSTRAP-FAILED"
# = THE CIRCUIT BREAKER: THE SCRIPT IS ABSENT, SO NOTHING IS DONE - AND THAT IS NOT AN ERROR =====
#
# A guest that arrives at its first boot and finds NO `easyvm-bootstrap.sh` on the share has been
# handed a disk that needs no configuration (a console image with nothing to install, say). The
# old unit retried the fetch for two minutes and then FAILED, turning "there is nothing to do" into
# a 120 s hang and a red build. The breaker distinguishes the three cases the fetcher can see:
#
#     HTTP 200            the script is there -> run it
#     HTTP 404            it is DEFINITELY not there -> print SKIPPED, exit 0, do nothing
#     connection refused  the network is not up YET -> retry a bounded number of times, then FAIL
#
# SKIPPED is a SUCCESS: the disk is left exactly as the distribution shipped it.
SKIPPED = "EASYVM-BOOTSTRAP-SKIPPED"

# HOW LONG THE WHOLE CONFIGURATION MAY TAKE. A desktop is hundreds of packages over a bridge; the
# install legs this replaces measured twenty minutes for the package step alone.
SEED_BUDGET = int(os.environ.get("EASYVM_SEED_BUDGET", str(45 * 60)))
# HOW LONG THE GUEST MAY TAKE TO REACH THE POINT WHERE IT CAN FETCH. A cold boot of a full desktop
# image is two to four minutes.
BOOT_BUDGET = 10 * 60

# THE BRIDGE, WRITTEN LITERALLY BECAUSE THE GUEST HAS NEVER HEARD OF `daemon`. This is the same
# constant `easyvm.BRIDGE_IP` names; it is repeated here so the boot unit is buildable without
# importing the client at run time.
BRIDGE = "172.30.0.1"
BRIDGE_PORT = "8080"


def _write(path: pathlib.Path, text: str, mode: int = 0o644) -> None:
    """Write, REPLACING a dangling symlink first.

    MEASURED: `/etc/resolv.conf` in an unpacked tree is a symlink to
    `/run/systemd/resolve/resolv.conf`, which does not exist there - and `write_text` follows the link
    and raises FileNotFoundError on a directory nothing made. A distribution's `/etc` is full of such
    links; every write into it unlinks first.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        path.unlink()
    path.write_text(text)
    path.chmod(mode)


def arm_systemd(tree: pathlib.Path, *, url: str, name: str = "easyvm-bootstrap",
                fallback_login: bool = False) -> None:
    """Write a oneshot unit that fetches `url` and runs it as root on first boot.

    = THE UNIT IS ENABLED BY A SYMLINK, WHICH IS A FILE OPERATION ======================
    #
    # `systemctl enable` writes `/etc/systemd/system/<target>.wants/<unit>` -> the unit. Doing that
    # here is the same symlink `systemctl` would make, and it is a plain `os.symlink` - no mount, no
    # chroot, no running systemd. MEASURED: it is exactly what `systemctl enable` produces.
    #
    # `network-online.target` AND NOT `network.target`: the latter is reached when the network stack
    # is UP, which is before an address is leased; the fetch needs a lease.
    """
    # = THE FETCH LOGIC IS A SCRIPT, NOT INLINE IN THE UNIT ============================
    #
    # MEASURED on fedora-minimal run 46862408658: `Reached target Multi-User System` and then nothing
    # for ten minutes - the unit never ran. The Cause: an `ExecStart` that carried `%{http_code}`
    # (systemd `%`-specifiers) and a `fetch()` function, which systemd parses itself. A unit is not a
    # shell, and the safest place for shell is a FILE the unit calls. So the runner is written into the
    # tree as `/usr/local/sbin/easyvm-bootstrap-runner`, and the unit's ExecStart is one path.
    runner = tree / "usr/local/sbin/easyvm-bootstrap-runner"
    _write(runner, """#!/bin/sh
# easyvm-bootstrap runner: fetch easyvm-bootstrap.sh from the bridge, run it once. Written by seedboot.
set -x
# = A LOCK, BECAUSE THE UNIT, rc.local AND A LOGIN SHELL MAY ALL FIRE ==================
#
# fedora gets a login-shell trigger AS WELL as the unit (see arm_systemd); on any distribution a second
# invocation must not run the bootstrap a second time (two apt/dnf transactions at once). `mkdir` is
# atomic: the first wins, the rest see the dir and exit. The marker is the durable record; the lock is
# only to serialise within one boot.
LOCK=/run/easyvm-bootstrap.lock
if ! mkdir "$LOCK" 2>/dev/null; then echo "eb: another bootstrap holds $LOCK, exiting" > /dev/console; exit 0; fi
[ -f /var/lib/easyvm-bootstrapped ] && { echo "eb: already bootstrapped" > /dev/console; exit 0; }
fetch() {
    if command -v curl >/dev/null 2>&1; then
        code=$(curl -sS -o /tmp/easyvm-bootstrap.sh -w "%%{http_code}" "%(url)s" 2>/dev/null)
        [ -z "$code" ] && code=000
    elif wget -q -O /tmp/easyvm-bootstrap.sh "%(url)s" 2>/tmp/easyvm-fetch.err; then code=200
    elif grep -q 404 /tmp/easyvm-fetch.err 2>/dev/null; then code=404
    else code=000; fi
}
# = BRING THE INTERFACE UP OURSELVES, IF THE DISTRIBUTION DID NOT =====================
#
# MEASURED on opensuse-minimal run 46868205717: the lease-wait ran its full 120 s with NO address.
# opensuse's LXC rootfs does not bring eth0 up on boot even with a networkd `.network` file, so every
# fetch and every zypper package failed. So the runner asks the network stack it can find to start:
# systemd-networkd if present, else dhcpcd/udhcpc, else `ip link set up` + a manual lease. Whichever
# exists fires; a distribution that already has an address is unaffected (the lease-wait passes first).
# = SET THE ADDRESS WITH `ip`, NO NETWORK MANAGER ===================================
#
# MEASURED on opensuse-minimal run 46872198666: a static `.network` file and networkd started, yet the
# interface STILL had no `inet 172.30` - networkd was not applying the file in the microvm. Rather than
# depend on any network manager, the runner sets the known address DIRECTLY: `ip addr add` and
# `ip route add` need nothing running. This is the least a guest can do, and it is exactly the daemon's
# fixed addressing (bridge .1, guest .2, /24).
systemctl start systemd-networkd systemd-networkd.socket 2>/dev/null || true
for ifc in eth0 enp0s3 ens3 enp0s2; do
    [ -e /sys/class/net/"$ifc" ] || continue
    ip link set "$ifc" up 2>/dev/null || ifconfig "$ifc" up 2>/dev/null || true
    # THE KNOWN ADDRESS, ADDED IDEMPOTENTLY (a second add fails harmlessly).
    ip addr add 172.30.0.2/24 dev "$ifc" 2>/dev/null || true
    ip route add default via 172.30.0.1 dev "$ifc" 2>/dev/null || true
done
# DHCP CLIENTS AS A LAST RESORT, in case ip-addr-add was refused (read-only netns, etc.).
for ifc in eth0 enp0s3 ens3; do
    [ -e /sys/class/net/"$ifc" ] || continue
    if command -v dhcpcd >/dev/null 2>&1; then dhcpcd -n "$ifc" 2>/dev/null || true; fi
    if command -v udhcpc >/dev/null 2>&1; then udhcpc -i "$ifc" -b -q 2>/dev/null || true; fi
done
# EARLY NETWORK SNAPSHOT, so the reason a lease is missing is near the TOP of the log (the tail
# truncates a late dump). Written once, unconditionally.
{
  echo "=== easyvm net snapshot ==="
  ip -o link 2>&1 || true
  ip -4 addr 2>&1 || true
  systemctl is-active systemd-networkd 2>&1 || true
  systemctl is-enabled systemd-networkd 2>&1 || true
  ls -la /etc/systemd/network/ 2>&1 || true
  echo "=== end net snapshot ==="
} > /dev/console 2>&1
# WAIT FOR A LEASE: network.target is up-but-no-address; the fetch needs the bridge's 172.30.x.
j=0; while [ $j -lt 120 ]; do
    (ip -4 addr 2>/dev/null || ifconfig -a 2>/dev/null) | grep -q "inet 172.30." && break
    j=$((j+1)); sleep 1
done
if ! (ip -4 addr 2>/dev/null || ifconfig -a 2>/dev/null) | grep -q "inet 172.30."; then
    # NO LEASE: dump the network state so the reason is visible, not guessed.
    echo "--- easyvm: no lease, network diagnostic ---" > /dev/console
    { ip link 2>&1 || ifconfig -a 2>&1; } > /dev/console
    { systemctl status systemd-networkd --no-pager -l 2>&1 | tail -15; } > /dev/console
    { networkctl status 2>&1 | tail -20; } > /dev/console
    { ls -la /etc/systemd/network/ 2>&1; } > /dev/console
    echo "--- end diagnostic ---" > /dev/console
fi
i=0
while [ $i -lt 30 ]; do
    fetch
    case "$code" in
        200) break ;;
        404) echo %(skipped)s > /dev/console; exit 0 ;;
        *) i=$((i+1)); sleep 2 ;;
    esac
done
if [ "$code" != 200 ] && [ -f /opt/easyvm-bootstrap.sh ]; then
    cp /opt/easyvm-bootstrap.sh /tmp/easyvm-bootstrap.sh; code=200
fi
if [ "$code" != 200 ]; then echo %(fail)s > /dev/console; exit 1; fi
if sh -x /tmp/easyvm-bootstrap.sh; then
    touch /var/lib/easyvm-bootstrapped; echo %(done)s > /dev/console
else
    echo %(fail)s > /dev/console
fi
""" % {"url": url, "skipped": SKIPPED, "fail": FAIL, "done": DONE}, 0o755)

    unit = tree / "etc/systemd/system" / (name + ".service")
    _write(unit, """[Unit]
Description=easyvm: configure this guest on its first boot
# `network.target` is reached when the stack is UP; the runner then waits for the LEASE itself.
After=network.target
Wants=network.target
# RUN-ONCE IS ENFORCED BY THE RUNNER (an atomic /run lock + the /var/lib marker), NOT by
# ConditionPathExists. MEASURED: fedora's systemd did not start this unit even enabled, and a condition
# that reads /var before /var is mounted is one more thing systemd 257 can use to skip a unit.

[Service]
Type=oneshot
RemainAfterExit=yes
# A LINE THAT PROVES THE UNIT LOADED AND RAN, before the runner does anything: MEASURED on fedora the
# unit is enabled yet nothing appears, so this echo distinguishes "systemd never loaded it" (no line)
# from "the runner ran but its output was lost" (line present).
ExecStartPre=/bin/sh -c 'echo EASYVM-BOOTSTRAP-UNIT-STARTED > /dev/console'
# ONE PATH, NO SHELL IN THE UNIT: the fetching and the 200/404/no-network logic live in the runner.
ExecStart=/usr/local/sbin/easyvm-bootstrap-runner
StandardOutput=journal+console
StandardError=journal+console

[Install]
WantedBy=multi-user.target
""")
    wants = tree / "etc/systemd/system/multi-user.target.wants"
    wants.mkdir(parents=True, exist_ok=True)
    link = wants / (name + ".service")
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to("/etc/systemd/system/" + name + ".service")
    # ALSO ON EVERY TARGET A GUEST MIGHT REACH, so a distribution whose default target is not
    # multi-user (fedora's is graphical) cannot miss it. The runner's lock makes multiple pulls harmless.
    for tgt in ("sysinit.target.wants", "basic.target.wants", "multi-user.target.wants",
                "graphical.target.wants", "default.target.wants"):
        td = tree / "etc/systemd/system" / tgt
        td.mkdir(parents=True, exist_ok=True)
        sl = td / (name + ".service")
        if not (sl.exists() or sl.is_symlink()):
            sl.symlink_to("/etc/systemd/system/" + name + ".service")

    # = A SECOND TRIGGER VIA /etc/rc.local, BECAUSE FEDORA'S SYSTEMD IGNORES THE UNIT =====
    #
    # MEASURED on fedora-minimal run 46874083147: the unit is present AND enabled
    # (`systemd unit present=True enabled=True`), the guest reaches `multi-user.target` and
    # `Login Prompts`, yet `easyvm-bootstrap.service` NEVER runs and the console never shows its output.
    # Every other systemd row (debian, ubuntu, opensuse) runs it. Rather than keep chasing one
    # distribution's systemd, the SAME runner is also wired through `/etc/rc.local`, which
    # `rc-local.service` (part of systemd) executes on every systemd guest when the file is executable.
    # The runner's `/var/lib/easyvm-bootstrapped` marker makes a double invocation harmless: the second
    # one sees the marker and exits.
    rcl = tree / "etc/rc.local"
    runner_call = "/usr/local/sbin/easyvm-bootstrap-runner"
    if rcl.exists():
        body = rcl.read_text(errors="replace")
        if runner_call not in body:
            rcl.write_text(body.rstrip("\n") + "\n" + runner_call + "\nexit 0\n")
            rcl.chmod(0o755)
    else:
        _write(rcl, "#!/bin/sh\n" + runner_call + "\nexit 0\n", 0o755)
    # rc-local.service is shipped but only starts a target that wants it; enable it so it runs.
    for base in ("/usr/lib/systemd/system/", "/lib/systemd/system/"):
        if (tree / base / "rc-local.service").exists():
            rw = tree / "etc/systemd/system/multi-user.target.wants/rc-local.service"
            if not (rw.exists() or rw.is_symlink()):
                rw.symlink_to(base + "rc-local.service")
            break

    # = A THIRD TRIGGER THAT DOES NOT DEPEND ON systemd AT ALL: A LOGIN SHELL =============
    #
    # MEASURED on fedora-minimal (run 46880829581): the unit is enabled in BOTH multi-user and sysinit
    # .target.wants, yet even its ExecStartPre echo never appears - fedora's systemd simply does not load
    # this unit, whatever the file says. A LOGIN SHELL is not at that mercy: when root logs in on the
    # serial console, `/etc/profile.d` runs, and that is a place fedora honours. So serial-getty
    # autologins root and a profile hook runs the SAME runner.
    #
    # ONLY WHEN `fallback_login` IS SET (fedora), because arming root autologin on every systemd guest
    # would let the profile hook race the unit on the guests whose unit DOES work. The runner is
    # idempotent (marker + lock), but the race is not worth creating where nothing is broken.
    if fallback_login:
        gg = tree / "etc/systemd/system/serial-getty@ttyS0.service.d"
        gg.mkdir(parents=True, exist_ok=True)
        # THE AGETTY PATH DIFFERS: fedora's is /usr/bin/agetty, debian's /sbin/agetty. The override
        # clears ExecStart and re-adds it with the RIGHT binary, found in the tree.
        agetty = "/usr/bin/agetty" if (tree / "usr/bin/agetty").exists() else "/sbin/agetty"
        _write(gg / "50-easyvm-autologin.conf",
               "[Service]\nExecStart=\nExecStart=-%s --autologin root --keep-baud 115200,57600,38400,9600 %%I $TERM\n"
               % agetty)
        _write(tree / "etc/profile.d/99-easyvm-bootstrap.sh",
               "# First-boot runner from a login shell, for a guest whose systemd ignores the unit.\n"
               "[ -f /var/lib/easyvm-bootstrapped ] && return 0 2>/dev/null\n"
               "[ \"$(id -u)\" = 0 ] || return 0 2>/dev/null\n"
               "case \"$(tty 2>/dev/null)\" in /dev/ttyS0|/dev/console) "
               "/usr/local/sbin/easyvm-bootstrap-runner ;; esac\n")


def arm_rc(tree: pathlib.Path, *, url: str, fetch: str = "fetch", rc_conf_key: str = "rc_local_enable",
           rc_conf: str = "rc.conf") -> None:
    """Write `/etc/rc.local` for a BSD: fetch `url` and run it on first boot.

    = `rc.local` IS THE ONE HOOK EVERY BSD rc HAS ======================================
    #
    # FreeBSD's `/etc/rc` runs `/etc/rc.local` if it is EXECUTABLE, and so does NetBSD's. It is the
    # distribution's own "run this last" hook, which is why no unit and no editing of rc.d is needed.
    #
    # THE FETCHER IS THE BASE SYSTEM'S OWN, because a BSD from release sets has no `curl`:
    #   FreeBSD  /usr/bin/fetch  - MEASURED present in `base.txz`
    #   NetBSD   /usr/bin/ftp    - present in `base.tar.xz`; `ftp -o <file> <url>` is its form
    """
    body = """#!/bin/sh
# Written by easyvm's seedboot.py. Fetches easyvm-bootstrap.sh and runs it as root, once.
# = THE CIRCUIT BREAKER (SEE `SKIPPED`) ==============================================
# A 404 means the script is DEFINITELY NOT on the share: print SKIPPED and do nothing. A failed
# CONNECT means the network is not up yet: retry a FEW times, then FAIL. The old loop retried 60x2s
# and treated a missing file the same as a slow one, so "nothing to do" was a two-minute hang.
[ -f /var/lib/easyvm-bootstrapped ] && exit 0
mkdir -p /var/lib
set -x
i=0
while [ $i -lt 12 ]; do
  out=$(%s -o /tmp/easyvm-bootstrap.sh "%s" 2>&1) && break
  case "$out" in
    *404*|*"Not Found"*|*"not found"*) echo %s > /dev/console; exit 0 ;;
  esac
  i=$((i+1)); sleep 2
done
[ -s /tmp/easyvm-bootstrap.sh ] || { echo %s > /dev/console; exit 1; }
sh /tmp/easyvm-bootstrap.sh && { touch /var/lib/easyvm-bootstrapped; echo %s > /dev/console; } || echo %s > /dev/console
exit 0
""" % (fetch, url, SKIPPED, FAIL, DONE, FAIL)
    _write(tree / "etc/rc.local", body, 0o755)
    # THE HOOK IS RUN ONLY WHEN ENABLED ON SOME rc's; FreeBSD runs it unconditionally when executable,
    # NetBSD follows `rc_local_enable`. Writing the flag is harmless where it is unused.
    conf = tree / "etc" / rc_conf
    if conf.exists():
        text = conf.read_text(errors="replace")
        if rc_conf_key + "=" not in text:
            conf.write_text(text + '%s="YES"\n' % rc_conf_key)


# = ONE FETCHER, THREE INITS ==========================================================
#
# The fetch-and-dispatch logic is the same in every init hook: ask for the script, tell 200 from 404
# from no-network, run it once, print the marker. Only the WRAPPER differs (a systemd unit, an OpenRC
# init script, a runit service). This shell function is included verbatim in the OpenRC and runit
# bodies; the systemd unit inlines the same case statement in its `ExecStart` because a unit has no
# place for a helper.
_FETCH_FN = """fetch_bootstrap() {
    if command -v curl >/dev/null 2>&1; then
        code=$(curl -sS -o /tmp/easyvm-bootstrap.sh -w "%%{http_code}" "%(url)s" 2>/dev/null)
        [ -z "$code" ] && code=000
    else
        if wget -q -O /tmp/easyvm-bootstrap.sh "%(url)s" 2>/tmp/easyvm-fetch.err; then code=200
        elif grep -q 404 /tmp/easyvm-fetch.err 2>/dev/null; then code=404
        else code=000; fi
    fi
}"""


def arm_openrc(tree: pathlib.Path, *, url: str) -> None:
    """OpenRC (alpine): an init script in the `default` runlevel that fetches and runs the script.

    ALPINE DOES NOT RUN systemd, so a unit written into an OpenRC tree is a file nothing reads and the
    guest reports SKIPPED forever. OpenRC runs every `/etc/init.d/<name>` symlinked into a runlevel;
    `default` is the one reached after `boot` (where networking takes its lease).
    """
    body = """#!/sbin/openrc-run
# Written by easyvm's seedboot.py (openrc). Fetches easyvm-bootstrap.sh and runs it as root, once.
description="easyvm: configure this guest on its first boot"
depend() { after localmount; }
%(fetch)s
start() {
    ebegin "easyvm bootstrap"
    [ -f /var/lib/easyvm-bootstrapped ] && { eend 0 "already bootstrapped"; return 0; }
    i=0
    while [ $i -lt 30 ]; do
        fetch_bootstrap
        case "$code" in
            200) break ;;
            404) echo %(skipped)s > /dev/console; eend 0 "no script on the share - skipped"; return 0 ;;
            *) i=$((i+1)); sleep 2 ;;
        esac
    done
    if [ "$code" != 200 ] && [ -f /opt/easyvm-bootstrap.sh ]; then
        cp /opt/easyvm-bootstrap.sh /tmp/easyvm-bootstrap.sh; code=200
    fi
    if [ "$code" != 200 ]; then echo %(fail)s > /dev/console; eend 1 "fetch failed"; return 1; fi
    if sh /tmp/easyvm-bootstrap.sh; then
        touch /var/lib/easyvm-bootstrapped; echo %(done)s > /dev/console; eend 0
    else
        echo %(fail)s > /dev/console; eend 1
    fi
}
""" % {"fetch": _FETCH_FN % {"url": url}, "skipped": SKIPPED, "fail": FAIL, "done": DONE}
    _write(tree / "etc/init.d/easyvm-bootstrap", body, 0o755)
    link = tree / "etc/runlevels/default/easyvm-bootstrap"
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to("/etc/init.d/easyvm-bootstrap")


def arm_runit(tree: pathlib.Path, *, url: str) -> None:
    """runit (void): a supervised service that fetches, runs once, then idles.

    VOID RUNS runit, NOT systemd AND NOT OpenRC. Services live under `/etc/sv/<name>/run` and are
    enabled by a symlink from `/var/service`. runsv RESTARTS a `run` that exits, so after the one
    bootstrap this script `exec sleep infinity` to stay up without re-running.
    """
    body = """#!/bin/sh
# Written by easyvm's seedboot.py (runit). Fetches easyvm-bootstrap.sh and runs it as root, once.
# = RUNIT's stdout GOES TO runsv, SO EVERY LINE IS ALSO ECHOED TO /dev/kmsg ==================
# /dev/kmsg reaches the serial console unconditionally (it is the kernel log), where a service's
# stdout does not. `log()` runs a command with both fds to kmsg AND to the console.
log() { "$@" </dev/null 2>&1 | tee -a /dev/kmsg >/dev/console; }
exec 2>&1
%(fetch)s
if [ -f /var/lib/easyvm-bootstrapped ]; then exec sleep infinity; fi
# = runit HAS NO `After=network.target`, SO THIS WAITS FOR A LEASE ITSELF ================
#
# MEASURED on void-minimal run 46861999985: FAILED printed ~60 s after boot - exactly the 30x2 s the
# fetch retried before giving up - because runsvdir starts services in runlevel 1, BEFORE dhcpcd has an
# address, and systemd's ordering that arch/debian rely on does not exist here. So wait for the
# interface to carry a 172.30.x address (the bridge), up to 120 s, THEN fetch.
j=0
while [ $j -lt 120 ]; do
    if (ip -4 addr 2>/dev/null || ifconfig -a 2>/dev/null) | grep -q "inet 172.30."; then break; fi
    j=$((j+1)); sleep 1
done
SER=/dev/console
have() { command -v "$1" >/dev/null 2>&1; }
if have curl; then echo "eb-fetch: using curl" > "$SER"; elif have wget; then echo "eb-fetch: using wget" > "$SER"
else
    echo "eb-fetch: NEITHER curl NOR wget - using the local copy" > "$SER"
    [ -f /opt/easyvm-bootstrap.sh ] && cp /opt/easyvm-bootstrap.sh /tmp/easyvm-bootstrap.sh && code=200 || code=000
fi
i=0
while [ "$code" != 200 ] && [ $i -lt 30 ]; do
    fetch_bootstrap
    echo "eb-fetch attempt $i code=$code" > "$SER" 2>/dev/null || true
    case "$code" in
        200) break ;;
        404) echo %(skipped)s > /dev/console; exec sleep infinity ;;
        *) i=$((i+1)); sleep 2 ;;
    esac
done
if [ "$code" != 200 ] && [ -f /opt/easyvm-bootstrap.sh ]; then
    # NO FETCHER OR NO REACHABLE SHARE: use the copy written into the disk at build time.
    echo "eb-fetch: falling back to /opt/easyvm-bootstrap.sh" > "$SER" 2>/dev/null || true
    cp /opt/easyvm-bootstrap.sh /tmp/easyvm-bootstrap.sh; code=200
fi
if [ "$code" != 200 ]; then echo %(fail)s > /dev/console; sleep 5; exec sleep infinity; fi
# RUN THE SCRIPT WITH ITS OUTPUT GOING TO THE SERIAL CONSOLE, so a failure names the command that
# failed (runsv otherwise swallows stdout). `set -x` is inside the script itself.
# RUN IT WITH ITS OUTPUT ON THE SERIAL CONSOLE, and its exit status deciding DONE/FAILED. A `run`
# script's stdout goes to runsv's log, not ttyS0, so it is redirected explicitly.
sh -x /tmp/easyvm-bootstrap.sh </dev/null > /tmp/eb.log 2>&1
rc=$?
# DUMP THE WHOLE LOG TO ttyS0 DIRECTLY. `/dev/console` and `/dev/kmsg` both failed to reach the serial
# capture under runsv; `/dev/ttyS0` is the actual serial device the daemon reads (`-serial file:`), so
# writing there is unambiguous.
SER=/dev/console
while IFS= read -r line; do echo "eb: $line" > "$SER" 2>/dev/null || true; done < /tmp/eb.log
echo "eb-rc: $rc" > "$SER" 2>/dev/null || true
if [ "$rc" = 0 ]; then
    touch /var/lib/easyvm-bootstrapped; echo %(done)s > /dev/console
else
    echo %(fail)s > /dev/console
fi
exec sleep infinity
""" % {"fetch": _FETCH_FN % {"url": url}, "skipped": SKIPPED, "fail": FAIL, "done": DONE}
    svdir = tree / "etc/sv/easyvm-bootstrap"
    svdir.mkdir(parents=True, exist_ok=True)
    _write(svdir / "run", body, 0o755)

    # = ENABLE IT WHERE runsvdir ACTUALLY SCANS ==========================================
    #
    # MEASURED on void-minimal run 46859589823: the guest booted to `easyvm-void login:` with its
    # address, but the bootstrap NEVER RAN - the service was not in the directory runsvdir reads.
    # Void's runsvdir is started by `/etc/runit/2` with `runsvdir -P /var/service`, and `/var/service`
    # is a SYMLINK to `/etc/runit/runsvdir/current` (or `default`). A link written into `/var/service`
    # only takes effect if that resolves; a link written into the SYMLINK TARGET takes effect only if
    # the symlink points there. The robust move is to write into the REAL directory runsvdir reads and
    # to ALSO make `/var/service` resolve to it.
    real = tree / "etc/runit/runsvdir/default"
    real.mkdir(parents=True, exist_ok=True)
    link = real / "easyvm-bootstrap"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to("/etc/sv/easyvm-bootstrap")

    # `/var/service` MUST RESOLVE TO the directory just written. If it is a symlink, leave it (Void's
    # own). If it is a real directory, link the service there too. If it is a DANGLING symlink, repoint
    # it at `/etc/runit/runsvdir/default` so `/var/service/<svc>` finds what we just wrote.
    var = tree / "var/service"
    if var.is_symlink():
        target = os.readlink(var)
        resolved = (tree / target.lstrip("/"))
        if not resolved.exists():
            var.unlink()
            var.symlink_to("/etc/runit/runsvdir/default")
    elif var.is_dir():
        l2 = var / "easyvm-bootstrap"
        if l2.exists() or l2.is_symlink():
            l2.unlink()
        l2.symlink_to("/etc/sv/easyvm-bootstrap")
    else:
        var.parent.mkdir(parents=True, exist_ok=True)
        var.symlink_to("/etc/runit/runsvdir/default")


def arm(tree: pathlib.Path, *, url: str, family: str, fetch: str = "fetch",
        fallback_login: bool = False, fetcher: str = "fetch") -> None:
    """Write the boot hook for `family`. One call, no mount, no chroot.

    Four init systems, because the distributions here use four:
        systemd   arch, debian, fedora, ubuntu, opensuse   an enabled oneshot unit
        openrc    alpine                                    an /etc/init.d script in `default`
        runit     void, void-musl                           an /etc/sv service under /var/service
        rc        BSD (freebsd, netbsd)                     /etc/rc.local
    """
    if family == "systemd":
        arm_systemd(tree, url=url, fallback_login=fallback_login)
    elif family == "openrc":
        arm_openrc(tree, url=url)
    elif family == "runit":
        arm_runit(tree, url=url)
    elif family == "rc":
        arm_rc(tree, url=url, fetch=fetcher)
    else:
        raise ValueError("family must be systemd|openrc|runit|rc, got %r" % (family,))


def ensure_network(tree: pathlib.Path, iface: str = "eth0") -> None:
    """Give the guest an address WITHOUT a desktop: a networkd file and the unit enabled."""
    # WRITTEN UNCONDITIONALLY: `_write` makes its parents, and a tree that is missing `etc/systemd`
    # is a tree whose unpack failed - which the caller's os-release check already refuses. Guarding
    # on `net.parent.parent.exists()` silently skipped the network file on a test tree and would skip
    # it on a real one whose layout differed.
    # = MATCH EVERY ETHERNET, NOT JUST `eth0` ============================================
    #
    # MEASURED on opensuse-minimal run 46867234986: `ensure_network` wrote `[Match] Name=eth0`, but the
    # guest got NO address and every mirror fetch failed (`cdn.opensuse.org` Connection failed) until the
    # local-copy fallback ran, then zypper could not install sshd because there was still no network.
    # A single `Name=eth0` is a guess; `Name=en* eth*` matches the virtio NIC whatever this distribution
    # calls it, so the same file configures debian, ubuntu, fedora and opensuse alike.
    # = `Type=ether` MATCHES THE NIC WHATEVER THE DISTRIBUTION CALLS IT ==================
    #
    # MEASURED on opensuse-minimal (LXC rootfs 20261202): `/etc/systemd/network/eth0.network` exists
    # with `Name=eth0` and networkd is enabled, yet the guest gets NO lease - because the microvm's
    # virtio NIC is not named `eth0` under opensuse's udev. A `Name=eth0` (or even `en*/eth*`) match is
    # still a guess at the name. `Type=ether` matches ANY ethernet device by its type, so it cannot miss.
    # = A STATIC ADDRESS, NOT DHCP =====================================================
    #
    # MEASURED on opensuse-minimal run 46871520495: even with `Type=ether` and networkd started, the
    # guest never got a DHCP lease in 120 s, so every fetch and every zypper package failed. THE
    # ADDRESSING HERE IS FIXED AND KNOWN: one guest per container, bridge `172.30.0.1`, guest
    # `172.30.0.2` (the daemon's own DHCP hands exactly these). A static address needs no DHCP client,
    # no lease timing, and no per-distribution network manager to cooperate - it is the same on every
    # guest. This is more robust than DHCP for a single fixed guest, which is what a microvm is.
    net_body = ("[Match]\nType=ether\n\n"
                "[Network]\nAddress=172.30.0.2/24\nGateway=172.30.0.1\n"
                "DNS=172.30.0.1\nDNS=1.1.1.1\n")
    net = tree / "etc/systemd/network/10-easyvm.network"
    _write(net, net_body)
    # AND NEUTRALISE A SHIPPED `eth0.network` THAT WINS OVER OURS: give it the same static config, so
    # whichever file systemd-networkd picks, the address is the same.
    existing = tree / "etc/systemd/network/eth0.network"
    if existing.exists():
        _write(existing, net_body)

    # = THE RESOLVER IS THE DAEMON, WHICH RUNS DNS ON THE BRIDGE ========================
    #
    # THE DAEMON SERVES DNS ON 172.30.0.1. So `/etc/resolv.conf` is a REAL FILE that names only that
    # address - no 1.1.1.1 fallback that a guest with no route would fail to reach, no systemd stub.
    #
    # MEASURED on opensuse-minimal: even once the address was set, zypper answered
    # `Couldn't resolve host cdn.opensuse.org` - because `systemd-resolved` had taken `/etc/resolv.conf`
    # over as a symlink to `127.0.0.53` (an empty stub with no upstream). resolved MASKS the file it was
    # asked to point at the daemon. So resolved is DISABLED here and the file is written literally.
    resolv = tree / "etc/resolv.conf"
    if resolv.is_symlink() or resolv.exists():
        resolv.unlink()
    resolv.write_text("nameserver %s\n" % BRIDGE)
    # MASK systemd-resolved so nothing rewrites resolv.conf back to the 127.0.0.53 stub on boot.
    for base in ("/usr/lib/systemd/system/", "/lib/systemd/system/"):
        if (tree / base / "systemd-resolved.service").exists():
            mask = tree / "etc/systemd/system/systemd-resolved.service"
            if mask.exists() or mask.is_symlink():
                mask.unlink()
            mask.symlink_to("/dev/null")
            break

    wants = tree / "etc/systemd/system/multi-user.target.wants"
    wants.mkdir(parents=True, exist_ok=True)
    # networkd may live under /usr/lib or /lib depending on the distribution; enable it wherever it is.
    # systemd-resolved is deliberately NOT enabled - see above.
    for unit in ("systemd-networkd.service", "systemd-networkd.socket"):
        for base in ("/usr/lib/systemd/system/", "/lib/systemd/system/"):
            if (tree / base / unit).exists():
                link = wants / unit
                if not (link.exists() or link.is_symlink()):
                    link.symlink_to(base + unit)
                break


async def run(vm: AsyncEasyVM, work: pathlib.Path, *, tree: pathlib.Path, disk: str, args: list[str],
              script: str, family: str, boot_marker: str, extra_share: dict[str, bytes] | None = None,
              boot_budget: int = BOOT_BUDGET, seed_budget: int = SEED_BUDGET,
              allow_skip: bool = False, fallback_login: bool = False,
              fetcher: str = "fetch") -> str:
    """Boot `tree` as a disk, run `script` inside the guest, and return the console text.

    `args` is the qemu argv naming the disk and kernel; the caller builds it because the machine type
    and the transports differ per protocol. `boot_marker` is a string the boot always prints (the
    kernel's own `Linux version`, or the BSD's `Copyright`), used only to tell "qemu started" from
    "qemu did not".

    `allow_skip` GOVERNS THE CIRCUIT BREAKER. `run` always writes the script to the share just before
    the boot, so a guest that reports SKIPPED found no file - an impossible state UNLESS the caller
    deliberately wrote no script. The default (False) treats SKIPPED as a FAILURE, because a build
    that silently installed nothing publishes an unusable disk. A caller that legitimately has
    nothing to do passes `allow_skip=True` and gets the console text back with no error.
    """
    work = pathlib.Path(work)
    console = work / "console.log"
    try:
        console.unlink()
    except FileNotFoundError:
        pass

    # = THE BOOT HOOK IS WRITTEN HERE, NOT BY THE CALLER ================================
    #
    # MEASURED on CI 46838073772: the guest booted, reached `Graphical Interface`, and the oneshot
    # NEVER RAN - because `archboot.write_files` called `ensure_network` and never called `arm`, so
    # `easyvm-bootstrap.service` was never written into the tree. The unit, the symlink and the fetch line
    # that the whole flow depends on existed only in this module's tests.
    #
    # SO `run` ARMS THE TREE ITSELF: it is the function that knows the URL, the family and the boot
    # that will use them, and a caller cannot forget what it is not asked to do.
    url = "http://%s:%s/shared/easyvm-bootstrap.sh" % (BRIDGE, BRIDGE_PORT)

    # = A LOCAL COPY IN THE TREE, FOR A GUEST WITH NO FETCHER ===========================
    #
    # MEASURED on void-minimal run 46864131997: `eb-fetch: NEITHER curl NOR wget` - Void's minimal
    # ROOTFS has no curl AND no enabled busybox wget, so every fetch answered code=000 and the guest
    # could never pull the script from the share. The script text is known HERE, before `mke2fs -d`
    # snapshots the tree, so a copy goes into the disk at a fixed path; the hooks use it when the fetch
    # cannot work. This is not a bypass of the share - the share is still the primary channel for every
    # guest that can fetch - it is the floor under a guest that genuinely cannot.
    local = tree / "opt/easyvm-bootstrap.sh"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(script)
    local.chmod(0o755)

    arm(tree, url=url, family=family,
        fetch=("fetch" if family == "rc" else "fetch"), fallback_login=fallback_login,
        fetcher=fetcher)

    # = THE SEEDER IS A FILE IN A SHARED VOLUME, NOT AN API CALL =========================
    #
    # The daemon's share is `$HOME/shared` and it is READ-ONLY over HTTP (`handleShare` accepts GET
    # and HEAD and refuses anything else with 405). The client's `put_share` POSTs, which the daemon
    # this repository runs does not accept - MEASURED: `'AsyncEasyVM' object has no attribute
    # 'put_share'` because the installed client and the running daemon are different versions.
    #
    # THE VOLUME IS SHARED, so the file is written where the daemon will serve it from: the workflow
    # starts the daemon with `HOME=/work`, which makes its share `/work/shared` - the same directory
    # this process sees as `<work>/shared`. A plain `open()` and no protocol at all.
    shared = work / "shared"
    shared.mkdir(parents=True, exist_ok=True)
    (shared / "easyvm-bootstrap.sh").write_text(script)
    (shared / "easyvm-bootstrap.sh").chmod(0o755)
    for name, body in (extra_share or {}).items():
        (shared / name).write_bytes(body)
    log_step("publish easyvm-bootstrap.sh", url)

    log_step("boot the guest", "configure it from inside")
    async with budget(boot_budget, "the guest boots") as step:
        await vm.launch(disk=disk, args=args, overlay=False, timeout_sec=boot_budget)
        step.note("qemu answered")

    async with budget(seed_budget, "the guest configures itself") as step:
        fail_seen = None
        while True:
            try:
                text = console.read_text(errors="replace")
            except FileNotFoundError:
                text = ""
            if DONE in text:
                log_step("the bootstrap finished")
                break
            if SKIPPED in text:
                # THE CIRCUIT BREAKER FIRED: no script on the share, so the guest did nothing and
                # said so. See the `SKIPPED` note at the top of this module.
                if allow_skip:
                    log_step("the bootstrap was SKIPPED (no script on the share) - nothing to do")
                    break
                raise SystemExit(
                    "the guest reported %s: there was no easyvm-bootstrap.sh on the share, but this "
                    "run wrote one, so the share is not being served. The disk was NOT configured."
                    % SKIPPED)
            if FAIL in text:
                fail_seen = text[-8000:]
                break
            # STRIP THE OSC/CSI ESCAPES systemd and getty draw. MEASURED: without this the tail was
            # `b359c59e7fcaaebd;type=service\P+q6E616D65` - a machine ID and a shell-integration
            # marker - for every poll, which says nothing about whether the seeder ran.
            import re as _re
            clean = _re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", text)
            clean = _re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", clean)
            tail = clean[-400:].replace("\n", " | ") if clean else "(no console yet)"
            step.note("waiting for %s; tail: %s" % (DONE, tail))
            await step.sleep(3.0)
        text = console.read_text(errors="replace")
        if fail_seen is not None:
            raise SystemExit("the seeder FAILED inside the guest:\n%s" % fail_seen)

    # POWER OFF, so the disk is quiescent before it is published. A guest that is merely killed can
    # leave a dirty filesystem; these images are booted read-write.
    # THE GUEST MAY HAVE SHUT ITSELF DOWN ALREADY (the seeder ends with `systemctl poweroff`), so this
    # is a FALLBACK rather than the mechanism: ACPI to a machine that is already going down is harmless,
    # and `stop()` below releases qemu either way.
    log_step("power off the guest")
    # ACPI POWER, NOT THE AGENT: `qemu-guest-agent` is one of the things the seeder may have just
    # installed, and a shutdown that depends on it would fail on a guest whose seeder chose not to.
    try:
        await vm.acpi("power")
        # give the guest time to flush and power down before the daemon is asked to stop qemu
        await asyncio.sleep(5)
    except Exception:  # noqa: BLE001 - `stop()` below is the fallback
        pass
    try:
        await vm.stop()
    except Exception:  # noqa: BLE001
        pass
    return text


# --------------------------------------------------------------------------------------------- BSD

def bsd_bootstrap_script(*, hostname: str) -> str:
    """The `easyvm-bootstrap.sh` a BSD guest runs as root on its first boot.

    IT DOES THE THINGS ONLY THE REAL OS CAN. `guestcfg` writes every FILE a BSD guest needs (passwd
    text, rc.conf, ttys, fstab, resolv.conf) but it deliberately skips the three that need BSD binaries,
    which cannot run on the Linux build host:

        pwd_mkdb -p /etc/master.passwd   builds /etc/pwd.db + /etc/spwd.db, which libc reads. Without
                                         it `getpwnam` falls back to the text file but PAM and `su`
                                         do not, so a login can fail on a user that "exists".
        ssh-keygen -A                    the host keys sshd refuses to start without.
        (service enable + dhcp)          rc.conf already names them; `service` here proves they start.

    None of it needs the network for packages - a BSD from release sets already has everything - so
    this script is short, and unlike the Linux one it does not touch a package manager at all.
    """
    return """#!/bin/sh
# easyvm-bootstrap.sh (BSD) - written by seedboot.py, run INSIDE the guest as root on its first boot.
set -x
# 1. THE PASSWORD DATABASES. libc/PAM read pwd.db/spwd.db, not master.passwd; only BSD can build them.
if command -v pwd_mkdb >/dev/null 2>&1; then
    pwd_mkdb -p /etc/master.passwd 2>&1 || pwd_mkdb /etc/master.passwd 2>&1 || true
fi
# 2. THE HOST KEYS sshd needs. `-A` makes every missing key type.
if command -v ssh-keygen >/dev/null 2>&1; then
    ssh-keygen -A 2>&1 || true
fi
# 3. START SSHD (rc.conf says it is enabled; this proves the keys are enough to start it now).
service sshd onestart 2>&1 || /etc/rc.d/sshd onestart 2>&1 || true
# 4. GROW THE FILESYSTEM TO FILL THE 128 GiB DISK. The published image is a SMALL FFS (makefs writes
#    its zeros in full, so a 128 GiB makefs would fill the runner's disk) padded to 128 GiB with a
#    SPARSE tail. growfs/resize_ffs is the OS's own tool for exactly this: it extends the FFS to the
#    end of the device. MEASURED: without this the guest has an 8 GiB filesystem on a 128 GiB disk.
#    FreeBSD: growfs /dev/vtbd0 or /dev/ufs/...; NetBSD: resize_ffs -y /dev/rld0a.
sync
for dev in /dev/vtbd0 /dev/ld0a; do
    [ -c "$dev" ] || [ -b "$dev" ] || continue
    if command -v growfs >/dev/null 2>&1; then growfs -y "$dev" 2>&1 || growfs "$dev" 2>&1 || true; fi
done
for rdev in /dev/rld0a /dev/rvtbd0; do
    [ -c "$rdev" ] || continue
    if command -v resize_ffs >/dev/null 2>&1; then resize_ffs -y "$rdev" 2>&1 || true; fi
done
# FLUSH, THEN THE MARKER. The disk is read on another machine after this.
# = FLUSH HARDER WHEN A PACKAGE WAS JUST INSTALLED ======================================
# MEASURED on freebsd after adding qemu-guest-agent: `pkg install` writes ~1.5 GiB (python312 + glib),
# and a single `sync` before the ACPI power-off left the UFS DIRTY - the NEXT boot said
# `Mounting root filesystem rw failed, startup aborted` / `fsck: Operation not permitted`, so the
# published disk could not be booted again. THREE syncs give the bufdaemon time to drain the large
# write, and an explicit `shutdown -p now` (below) unmounts cleanly instead of relying on ACPI alone.
sync; sync; sync
sleep 2
echo EASYVM-BOOTSTRAP-DONE > /dev/console
# POWER OFF so the daemon sees qemu exit and the FFS is clean. A BSD has no systemctl.
# `shutdown -p now` UNMOUNTS the filesystems; a bare `poweroff`/ACPI does not, and that was the dirty
# disk above. The seedboot ACPI below is only the fallback if this does not return.
(sleep 1; sync; shutdown -p now) >/dev/null 2>&1 || halt -p >/dev/null 2>&1 || poweroff >/dev/null 2>&1 || true
"""


def sparse_ufs_disk(image, *, final_gib: int = 128) -> None:
    """Turn a small `makefs` FFS image into a SPARSE `final_gib` GiB disk.

    `makefs` writes every zero of its `-s` size to the file in full: MEASURED, `-s 8g` occupies 8.1 GiB
    of real disk, `-s 32g` occupies 33 GiB. On a CI runner (~14 GiB free) a 128 GiB makefs cannot even
    finish. So the image is made SMALL (the caller picks the size - enough for the base sets and the
    bootstrap's writes), and this function makes it the published 128 GiB disk WITHOUT writing 128 GiB:

        fallocate --dig-holes   turns makefs's written zeros back into holes (only real data stays)
        truncate -s 128G        pads the file to the full disk size - the tail is a hole, costs nothing

    THE GUEST THEN RUNS `growfs` (in `bsd_bootstrap_script`) to extend the FFS over the sparse tail, so
    the running system has a full 128 GiB filesystem while the published image holds only its data.
    """
    import pathlib as _p
    import subprocess as _sp
    image = _p.Path(image)
    # DIG THE HOLES makefs wrote. A runner without `fallocate` (older coreutils) just skips it - the
    # truncate below still produces a correct (if larger on the wire) image.
    dig = _sp.run(["fallocate", "--dig-holes", str(image)], capture_output=True, text=True)
    if dig.returncode != 0:
        print("seedboot: fallocate --dig-holes not available (%s); the image is not hole-digged"
              % (dig.stderr or "").strip(), flush=True)
    # PAD TO THE FULL DISK SIZE. `truncate` only sets the length; the added bytes are a hole.
    _sp.run(["truncate", "-s", "%dg" % final_gib, str(image)], check=True)


# 8 GiB, NOT 2. THE 2 GiB FIGURE WAS A GUESS, NOT A PLATFORM LIMIT: ghcr stores multi-GB layers fine
# and the runner has 16 GiB RAM, so a heavy desktop (plasma, deepin) that legitimately compresses to
# 3.7-4.2 GiB can be published. The cache cleanup keeps most images far below this; the cap now only
# stops a 40 GiB mistake, not a real desktop.
MAX_PUBLISHED_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB


def assert_published_size(packed) -> None:
    """Fail the build if the compressed disk is over the publish cap (8 GiB).

    A 128 GiB sparse disk whose DATA is small compresses far below this; over it means the image is
    carrying real bulk that should not be published (an unfreed package cache, an unparsed build
    artefact). The check stops a build that silently grew, with the number, rather than publishing a
    40 GiB disk nobody meant to make.
    """
    import pathlib as _p
    packed = _p.Path(packed)
    size = packed.stat().st_size
    if size > MAX_PUBLISHED_BYTES:
        raise SystemExit(
            "%s is %.0f MiB, over the %.0f GiB publish limit. A 128 GiB sparse disk should compress "
            "far below this; this image is carrying real bulk that must be removed before it is "
            "published." % (packed.name, size / 1048576, MAX_PUBLISHED_BYTES / 1073741824))
    print("seedboot: %s is %.0f MiB (under the %.0f GiB limit)"
          % (packed.name, size / 1048576, MAX_PUBLISHED_BYTES / 1073741824), flush=True)


async def run_marker(vm, work, *, disk: str, args: list[str], marker: str,
                     timeout: int = 45 * 60, boot_budget: int = BOOT_BUDGET) -> str:
    """Boot an EXISTING disk and wait for `marker` on its console - no arming, no share.

    This is for a disk that configures ITSELF on boot from a unit already inside it (the arch desktop,
    which is built on top of the arch-minimal base disk and carries its own `easyvm-desktop.service`).
    Unlike `run`, there is no script to place in the share, no rc.local to write, no tree to snapshot -
    the image is already complete and is only being driven once so its own one-shot can install the
    desktop packages. Prints DONE-style markers itself; the caller only waits for `marker`.
    """
    import asyncio as _a
    import pathlib as _p
    import re as _re
    from easyvm.progress import step as _log

    work = _p.Path(work)
    console = work / "console.log"
    try:
        console.unlink()
    except FileNotFoundError:
        pass

    _log("boot the guest", "waiting for %s" % marker)
    async with budget(boot_budget, "the guest boots") as step:
        await vm.launch(disk=disk, args=args, overlay=False, timeout_sec=boot_budget)
        step.note("qemu answered")

    try:
        async with budget(timeout, "the guest finishes its own bootstrap") as step:
            while True:
                try:
                    text = console.read_text(errors="replace")
                except FileNotFoundError:
                    text = ""
                if marker in text:
                    _log("the guest finished", marker)
                    break
                if FAIL in text:
                    raise SystemExit("the guest FAILED inside:\n%s" % text[-8000:])
                clean = _re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", text)
                clean = _re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", clean)
                tail = clean[-400:].replace("\n", " | ") if clean else "(no console yet)"
                step.note("waiting for %s; tail: %s" % (marker, tail))
                await step.sleep(3.0)
    except BaseException:
        # ON ANY EXIT THAT DID NOT SEE THE MARKER, PRINT THE WHOLE CONSOLE so the failure is diagnosable
        # from the job log alone (the daemon's console.log is on the runner and gone when it ends).
        try:
            full = console.read_text(errors="replace")
        except FileNotFoundError:
            full = ""
        print("=== the guest console (no %s) ===\n%s\n=== end console ===" % (marker, full[-12000:]),
              flush=True)
        raise

    try:
        await vm.acpi("power")
        await _a.sleep(5)
    except Exception:  # noqa: BLE001
        pass
    try:
        await vm.stop()
    except Exception:  # noqa: BLE001
        pass
    return console.read_text(errors="replace")
