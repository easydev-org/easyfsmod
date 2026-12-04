"""easyfsmod.slim — strip an appliance root tree down to what FILE-SYSTEM WORK needs.

= WHY ==================================================================================

An appliance exists to do one thing: run `easyvm-agent` and edit a target disk's filesystem with its
own native tools (mkfs/mount/umount/fsck, zpool/zfs, disklabel/newfs, diskutil). It is NOT a desktop
and NOT a general-purpose OS. The stock LXC/BSD/sets trees carry a full userland — localisation,
documentation, editors, udev, apt caches, headers, tests, games, debug symbols — which is most of the
image's bytes and none of what a file operation touches.

So after unpacking the tree and before makefs/mke2fs, delete the categories that no mount/mkfs/file
operation can reach. This is a curated allowlist of REMOVALS (we never try to guess what to keep: we
remove only paths whose absence provably cannot affect fs work, and the e2e jobs are the proof).

= WHAT IS KEPT ==========================================================================

Everything under /bin /sbin /lib* /usr/bin /usr/sbin /usr/lib* (minus debug), /etc, plus the parts of
/usr/lib that a dynamic binary needs. `mount`, `mkfs.*`, `newfs`, `zpool`, `zfs`, `fsck_*`, `tar`,
`cp`, `sh`, the C library and its loaders, and `easyvm-agent` all live there.

= WHAT IS REMOVED ======================================================================

    locale / i18n / man / doc / info / examples / tests / games / headers / debug symbols /
    editor runtime (vim, vim-common) / apt lists+cache / udev / mime / terminfo|terminfo-db extras

Each removal is one entry so a future reader sees exactly what was cut and can restore one line.
"""
from __future__ import annotations

import pathlib
import shutil

# The removals are RELATIVE to the root tree. A path may or may not exist per OS; a missing one is not
# an error (FreeBSD and Debian do not lay out identically).
#
# GROUPED BY REASON so the intent survives the edit:
REMOVALS = [
    # --- translations and documentation: never read by mount/mkfs/file ops -------------------
    "usr/share/locale", "usr/share/i18n", "usr/share/locale-langpack",
    "usr/share/man", "usr/share/doc", "usr/share/info", "usr/share/gtk-doc",
    "usr/share/examples", "usr/share/lintian", "usr/share/common-licenses",
    "usr/share/X11", "usr/share/mime", "usr/share/bash-completion",
    "usr/share/zsh", "usr/share/fish",
    # --- editors ---------------------------------------------------------------------------
    "usr/share/vim", "usr/share/nano", "usr/share/emacs", "usr/lib/emacs",
    # --- test suites, games, headers, debug symbols ---------------------------------------
    "usr/tests", "usr/games", "usr/include", "usr/lib/debug", "usr/lib/games",
    # --- device manager: KEPT. MEASURED (run 47352800401): removing /usr/lib/udev also removes
    #     systemd-udevd, and then `/dev/ttyS0` is never created -> systemd blocks 90s on
    #     dev-ttyS0.device and serial-getty fails; the agent's world is not there. The appliance HAS
    #     to let udev populate /dev. So udev stays (it is ~23 MiB and load-bearing). ----
    # --- package-manager caches: the runtime `apt-get install` re-fetches `update` first, so the
    #     published disk carries NONE of this (dpkg's own database is kept so apt still works) --------
    "var/lib/apt/lists", "var/cache/apt", "var/cache/debconf",
    # --- misc bulk that fs work never touches ---------------------------------------------
    "usr/share/icons", "usr/share/fonts", "usr/share/sounds", "usr/share/help",
    "usr/share/gnome", "usr/share/pixmaps", "usr/share/themes",
]


def slim_tree(root: pathlib.Path, *, dry_run: bool = False) -> tuple[int, list[str]]:
    """Remove the non-essential paths from `root`. Returns (bytes_freed, removed_paths).

    A missing path is skipped silently (the layouts differ per OS). Symlinks are NOT followed: a
    symlinked directory is unlinked, never traversed — so `/lib -> usr/lib` on a merged-usr tree cannot
    turn a removal of `/lib/udev` into a removal of `usr/lib/udev` twice.
    """
    root = pathlib.Path(root)
    freed = 0
    removed: list[str] = []
    for rel in REMOVALS:
        p = root / rel
        if not p.exists() and not p.is_symlink():
            continue
        # measure WITHOUT following symlinks
        if p.is_symlink():
            size = 0
        elif p.is_dir():
            size = _du(p)
        else:
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
        if not dry_run:
            if p.is_symlink() or not p.is_dir():
                try:
                    p.unlink()
                except OSError:
                    shutil.rmtree(p, ignore_errors=True)
            else:
                shutil.rmtree(p, ignore_errors=True)
        freed += size
        removed.append(rel)
    return freed, removed


def _du(path: pathlib.Path) -> int:
    total = 0
    for dp, _dn, fns in _walk_nolink(path):
        for f in fns:
            try:
                st = (pathlib.Path(dp) / f).lstat()
                total += st.st_size
            except OSError:
                pass
    return total


def _walk_nolink(path: pathlib.Path):
    import os
    for dp, dn, fns in os.walk(path, followlinks=False):
        yield dp, dn, fns


def slim_and_report(root: pathlib.Path, label: str = "appliance") -> None:
    freed, removed = slim_tree(root, dry_run=True)
    print("%s: slimming removes %.1f MiB across %d path(s)" % (label, freed / 1048576, len(removed)),
          flush=True)
    slim_tree(root)
    print("%s: slimmed %d path(s), ~%.1f MiB freed" % (label, len(removed), freed / 1048576),
          flush=True)


# = AFTER THE TOOLS ARE INSTALLED: the package manager itself can go =====================
#
# The appliance installs xfsprogs/btrfs-progs at first use (editor._ensure_mkfs_tool). Once they are
# in, the package manager's DATABASE and CACHES are dead weight in the published/runtime disk: nothing
# reads them again, and `apt`/`apk` can always re-fetch if a future fs needs another tool. So after a
# successful install we empty them. systemd (which starts easyvm-agent) is NOT touched — that is the
# one thing the appliance keeps beyond the fs tools.
PKG_CLEAN = [
    "var/lib/apt/lists", "var/cache/apt", "var/cache/debconf",
    "var/lib/dpkg/info", "var/lib/dpkg/updates", "var/lib/dpkg/triggers",
    "var/log/apt",
]


def clean_package_db(root: pathlib.Path) -> int:
    """Remove the package-manager database/caches from `root`, leaving installed files intact."""
    root = pathlib.Path(root)
    freed = 0
    for rel in PKG_CLEAN:
        p = root / rel
        if not p.exists():
            continue
        freed += _du(p) if p.is_dir() and not p.is_symlink() else 0
        if p.is_symlink() or p.is_file():
            p.unlink(missing_ok=True)
        else:
            shutil.rmtree(p, ignore_errors=True)
    return freed
