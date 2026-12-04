"""easyfsmod — build the macOS APFS appliance (a minimal, patched macOS Recovery + OpenCore firmware).

= WHAT THIS BUILDS ====================================================================

A directory `appliance/macos/` holding the five files the runtime image (and `easyfsmod --fs apfs`) needs:

    recovery.dmg               macOS Recovery, PATCHED to run easyfsmod's bootstrap instead of its menu
    boot.img                   OpenCore (the firmware the guest boots first)
    macos.rom                  OpenCore's OVMF code
    macos.vars                 OpenCore's OVMF vars (writable copy)
    easyvm-agent-macos-amd64   the darwin agent Recovery installs and runs

This is NOT an install: the Recovery is used as the smallest macOS userland that can mount an EXISTING
APFS volume and expose file read/write. So the only change to Apple's image is the length-preserving
patch that runs our bootstrap at the moment Recovery would draw its menu — see `easyfsmod.macos`.

= WHERE THE PIECES COME FROM ==========================================================

All five are already published, one per tag, in `easydev-org/easyvm-macos` (easyvm-macos's own install
leg pulls them identically). We pull them by tag so the runtime image is built from the same bytes that
leg was measured against, and patch the Recovery locally.

The Recovery image is Apple's — it is never republished by this repo; the runtime image carries it.
"""
from __future__ import annotations

import os
import pathlib
import sys

from easyfsmod.macos import ASSETS, HTTP_PORT, patch_image

REPO = os.environ.get("EASYVM_MACOS_REPOSITORY", "easydev-org/easyvm-macos")


def say(msg: str) -> None:
    print("macos: %s" % msg, flush=True)


def pull_assets(work: pathlib.Path) -> dict[str, pathlib.Path]:
    """Pull the five files, one per tag, from easyvm-macos ghcr into `work`."""
    from easyvm.oci import Registry
    reg = Registry("ghcr.io", REPO, token=os.environ.get("GITHUB_TOKEN", ""), timeout=600.0)
    work.mkdir(parents=True, exist_ok=True)
    out: dict[str, pathlib.Path] = {}
    for name, tag in ASSETS.items():
        dest = work / name
        if dest.exists() and dest.stat().st_size > 0:
            say("%s already present (%d MiB)" % (name, dest.stat().st_size >> 20))
            out[name] = dest
            continue
        say("pull %s <- %s:%s" % (name, REPO, tag))
        got = pathlib.Path(reg.pull(tag, dest))
        # oci.pull may decompress in place or rename; make sure `dest` holds the bytes.
        if got != dest:
            got.rename(dest)
        out[name] = dest
        say("%s: %d MiB" % (name, dest.stat().st_size >> 20))
    return out


def build_appliance(work: pathlib.Path) -> pathlib.Path:
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    assets = pull_assets(work)

    # = PATCH A COPY FROM A PRISTINE ORIGINAL ==========================================
    #
    # The patch lives inside a zlib-compressed run, so a plain byte-search on the patched file will NOT
    # find the replacement text (it is compressed). And `patch_image` refuses a second time because the
    # original block is gone. So we keep the UNPATCHED download as `recovery.dmg.orig` and patch a COPY
    # every run — idempotent by construction, and a re-run re-derives the patched image from Apple's
    # bytes rather than from our own output.
    #
    # The pristine copy lives in `work/../macos-orig` so it is NOT inside the runtime image's
    # `appliance/macos/` directory (which the Dockerfile COPYs whole).
    orig_dir = work.parent / "macos-orig"
    orig_dir.mkdir(parents=True, exist_ok=True)
    orig = orig_dir / "recovery.dmg"
    rec = assets["recovery.dmg"]
    if rec != orig and not orig.exists():
        rec.rename(orig)
    assets["recovery.dmg"] = orig
    if orig.exists():
        import shutil
        shutil.copy2(orig, rec)
    share = "http://10.0.2.2:%d" % HTTP_PORT
    say("patch %s to fetch %s/" % (rec.name, share))
    patch_image(str(rec), share)
    say("patched: %d MiB" % (rec.stat().st_size >> 20))

    # runtime image wants `macos.vars` (writable) not the `.template` publish name, and does NOT need
    # the `.template` (that would carry the file twice).
    tpl = assets.get("macos.vars.template")
    vars_dst = work / "macos.vars"
    if tpl and tpl != vars_dst:
        vars_dst.write_bytes(tpl.read_bytes())
        tpl.unlink(missing_ok=True)
    say("done: %s" % ", ".join(sorted(p.name for p in work.iterdir())))
    return work


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="macos.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    a = ap.parse_args()
    build_appliance(pathlib.Path(a.work))
    return 0


if __name__ == "__main__":
    sys.exit(main())
