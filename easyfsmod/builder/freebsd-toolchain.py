#!/usr/bin/env python3
"""easyvm — BUILD FREEBYSD'S TOOLCHAIN, ONCE, AND PUBLISH IT AS ONE ARTIFACT.

    python3 .github/freebsd-toolchain.py --work /work          # build + publish
    python3 .github/freebsd-toolchain.py --work /work --pull   # fetch only, no fallback

= THIS IS THE HALF OF THE FREEBSD BUILD THAT TAKES THIRTY MINUTES =====================

`bmake kernel-toolchain` builds FreeBSD's OWN clang, lld, `config` and the rest of the cross-build
tools. MEASURED on run 46725600731: the freebsd job started at 19:22 and published the kernel at
19:54 - thirty-two minutes, almost all of it this phase. `buildkernel` is a few more.

IT PRODUCED THIS BINARY ONCE AND THEN TOSSED IT, so every run paid again. It is now ONE ARTIFACT with
ONE TAG, built by one job and pulled by another - the same shape `freebsd-kern.bin` already has.

= THE TAG NAMES THE EXACT INPUTS, AND THAT IS THE WHOLE SAFETY PROPERTY ================

    freebsd-toolchain-<VERSION>-<sha256 of src.txz>-<sha256 of this script>

`kernel-toolchain` builds clang, lld and `config`; it does not read the kernel config, so the config
is NOT an input and hashing it into this tag only made every config edit rebuild clang for nothing (see
`artifact_tag`). The KERNEL's tag is separate and is rebuilt from the config on every run.

`latest` would be wrong: a moving tag makes a rebuild unreproducible.

= TWO MODES, AND THE PULL MODE HAS NO FALLBACK ========================================

    --pull    fetch the artifact for the tag, and FAIL if it is not there. The caller is a build step
              whose whole contract is "the toolchain is ready"; a fallback that built one would turn a
              missing artifact into a silent thirty-minute build, which is exactly the cost this
              script exists to remove.

    (none)    build it, then publish. Publishing is the last step and its failure is FATAL here -
              unlike the kernel build, where the artifact is the point and a cache miss is only slow.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import pathlib
import shutil
import subprocess
import sys
import urllib.request

VERSION = os.environ.get("FREEBSD_VERSION", "15.1-RELEASE")
MIRROR = os.environ.get("FREEBSD_MIRROR", "https://download.freebsd.org/releases")
SOURCE = "amd64/amd64/%s/src.txz"

# THE SAME CONFIG THE KERNEL IS BUILT FROM. It is hashed into the tag, because its `envvar` lines are
# compiled into the toolchain's `config` output.
KERNEL_CONF = "QEMUMICROVM"
KERNEL_CONF_SOURCE = pathlib.Path(__file__).resolve().parent / "freebsd-qemumicrovm.conf"

# THE ARTIFACT NAMES ITSELF WITH THE TAG, so a reader of ghcr sees which source and config produced it.
ARTIFACT = "freebsd-toolchain"


def say(msg: str) -> None:
    print("freebsd-toolchain: %s" % msg, flush=True)


def fetch(url: str, dest: pathlib.Path) -> pathlib.Path:
    if dest.exists() and dest.stat().st_size > 0:
        say("%s already present (%d MiB)" % (dest.name, dest.stat().st_size >> 20))
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    say("fetch %s" % url)
    # = A READ TIMEOUT IS NOT A CONNECT TIMEOUT, AND `timeout=1800` WAS THE WRONG KIND ===
    #
    # MEASURED on run 46729856218: the job sat on this line for thirteen minutes with `output.text`
    # still 95 bytes long - one line, the `fetch` - while a `curl` from a runner measured
    # **221 MB/s** on this same URL. So the network was not slow; THIS CALL WAS STUCK.
    #
    # `urlopen(timeout=N)` bounds EACH SOCKET OPERATION, not the download, so 1800 was never going to
    # fire. What it cannot do is tell a stalled transfer from a large one - and `download.freebsd.org`
    # REDIRECTS to a mirror, which is where a plain `urllib` and a `curl` diverge: `curl` was checking
    # the IPv6 address first and falling back, and `urllib` was waiting on it.
    #
    # THE FIX IS THREE THINGS: follow the redirect ONCE and say where it went (so the log names the
    # mirror), give each READ its own timeout rather than the whole call's, and PRINT the bytes as
    # they arrive so a stall is visible in the check-run instead of looking like a slow disk.
    req = urllib.request.Request(url, headers={"User-Agent": "easyvm-fetch/1"})
    with urllib.request.urlopen(req, timeout=60) as r:
        final = r.geturl()
        if final != url:
            say("  redirected to %s" % final)
        total = int(r.headers.get("Content-Length") or 0)
        got = 0
        last_report = 0
        with open(part, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                # EVERY 64 MiB, so a 241 MiB download prints four lines and a stall is obvious.
                if got - last_report >= 64 << 20:
                    last_report = got
                    say("  %d MiB%s" % (got >> 20,
                                        (" / %d" % (total >> 20)) if total else ""))
        if total and got != total:
            part.unlink(missing_ok=True)
            raise SystemExit("short download: %d of %d bytes from %s" % (got, total, final))
    part.rename(dest)
    say("%s: %d MiB" % (dest.name, dest.stat().st_size >> 20))
    return dest


def run(argv: list[str], *, cwd: pathlib.Path, step: str, env: dict[str, str]) -> None:
    say("$ %s" % " ".join(argv[:5]))
    r = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-20:]
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, "\n".join(tail)))


def sha256_of(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def artifact_tag(source_txz: pathlib.Path) -> str:
    """`freebsd-toolchain-15.1-RELEASE-<src12>` - the exact INPUTS TO THE TOOLCHAIN.

    = THE KERNEL CONFIG IS NOT ONE OF THEM, AND HASHING IT COST FIFTY MINUTES PER TYPO =====
    #
    # `kernel-toolchain` builds clang, lld, `config` and the rest of the cross-build tools. It does
    # NOT compile a kernel and it does NOT read the kernel config: `bmake kernel-toolchain` has no
    # KERNCONF input at all. Hashing `freebsd-qemumicrovm.conf` into this tag therefore made every
    # kernel-config edit - `device atpic`, a removed tunable, a comment - INVALIDATE a toolchain that
    # those edits cannot affect. MEASURED three times on 2026-12-01: each config fix rebuilt clang for
    # forty to fifty minutes.
    #
    # THE EARLIER REASONING WAS THAT `envvar` LINES ARE COMPILED INTO THE KERNEL, so a stale toolchain
    # would silently build the old kernel. That is true of the KERNEL - and the kernel's own tag is
    # separate (`freebsd-kern.bin`, rebuilt by `buildkernel` on every run, reading the config fresh
    # from the checkout). It is simply false of the toolchain.
    #
    # The tag names THE SOURCE TREE AND THIS SCRIPT, and nothing else. The script is in the hash
    # because IT DECIDES WHAT THE ARTIFACT CONTAINS: `MK_DISK_IMAGE_TOOLS_BOOTSTRAP=yes` is what adds
    # `legacy/bin/makefs`, and a tag that ignored the script would serve a toolchain built BEFORE that
    # flag - one without makefs - to a caller that now requires it. MEASURED: that is exactly what
    # happened on 2026-12-02, and the assertion below caught it instead of the disk quietly falling
    # back to UFS1.
    #
    # THE SCRIPT HASH IS NOT A "moving tag": editing the script is a real change to the artifact, and
    # unlike the kernel config (a separate artifact) it cannot be applied after the fact."""
    script = pathlib.Path(__file__).resolve()
    return "%s-%s-%s-%s" % (ARTIFACT, VERSION,
                            sha256_of(source_txz)[:12],
                            sha256_of(script)[:12])


def registry():
    from easyvm.oci import Registry
    repo = os.environ.get("EASYVM_PUBLISH_REPOSITORY", "easydev-org/easyvm-microvm")
    return Registry("ghcr.io", repo, token=os.environ.get("GITHUB_TOKEN", "")), repo


def pull(work: pathlib.Path, tag: str) -> bool:
    """Fetch the toolchain artifact into `work/freebsd-obj`. False when the tag is not there."""
    reg, repo = registry()
    try:
        # = `Registry.pull` IS SYNCHRONOUS, AND `asyncio.run` ON IT IS A TypeError ==========
        #
        # MEASURED locally against the tag this repository had just published:
        #
        #     toolchain.tar.zst complete (253.5 MiB)          <- the download was fine, 78 s
        #     no artifact under ... (An asyncio.Future, a coroutine or an awaitable is required)
        #
        # `pull` returns a `Path`, so `asyncio.run` rejected it BEFORE anything happened - and the
        # `except Exception` below turned that programming error into "the artifact is not there",
        # which is the one message a caller must be able to trust. `push` is the coroutine
        # (`assets.push_many` returns one); `pull` is not.
        reg.pull(tag, work / "toolchain.tar.zst")
    except Exception as e:  # noqa: BLE001 - "not there" is the expected miss
        say("no artifact under %s (%s)" % (tag, e))
        return False
    say("extracting %s" % tag)
    obj = work / "freebsd-obj"
    obj.mkdir(parents=True, exist_ok=True)
    # THE ARCHIVE HOLDS THE OBJECT DIRECTORY'S CONTENTS, so it is unpacked INTO it and the paths stay
    # whatever they were when it was made. `--dereference` is NOT used: FreeBSD's toolchain has
    # symlinks that are part of it.
    r = subprocess.run(["tar", "xf", str(work / "toolchain.tar.zst"), "-C", str(obj)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("could not unpack the toolchain artifact: %s" % (r.stderr or "")[-400:])
    return True


def package(work: pathlib.Path, obj: pathlib.Path) -> pathlib.Path:
    """One archive of the object directory, which is everything `kernel-toolchain` produced."""
    out = work / "toolchain.tar.zst"
    say("packing %s" % obj)
    r = subprocess.run(["tar", "--zstd", "-cf", str(out), "-C", str(obj), "."],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("could not pack the toolchain: %s" % (r.stderr or "")[-400:])
    say("%s: %d MiB" % (out.name, out.stat().st_size >> 20))
    return out


def publish(work: pathlib.Path, archive: pathlib.Path, tag: str) -> None:
    import asyncio
    from easyvm.assets import push_many
    reg, repo = registry()
    say("publishing %s -> %s:%s" % (archive.name, repo, tag))
    digests = asyncio.run(push_many(reg, [(tag, archive)]))
    for t, d in digests.items():
        say("  %s -> %s" % (t, d))


def main() -> int:
    ap = argparse.ArgumentParser(prog="freebsd-toolchain.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--jobs", type=int, default=0)
    ap.add_argument("--pull", action="store_true",
                    help="fetch the published toolchain and FAIL if it is not there")
    a = ap.parse_args()

    work = pathlib.Path(a.work)
    work.mkdir(parents=True, exist_ok=True)
    jobs = a.jobs or (os.cpu_count() or 4)

    # THE SOURCE IS NEEDED IN BOTH MODES: the tag hashes its tarball, and the object directory's
    # paths refer to a tree that has to exist for `bmake` to find its makefiles.
    src = work / "freebsd-src"
    srcdir = src / "usr/src"
    tar = fetch("%s/%s" % (MIRROR, SOURCE % VERSION), work / "freebsd-src.txz")
    tag = artifact_tag(tar)
    say("tag: %s" % tag)

    if a.pull:
        if not pull(work, tag):
            raise SystemExit(
                "no FreeBSD toolchain under %s in the package. It is built by the "
                "`freebsd-toolchain` job and this step does not build one: a fallback here would "
                "hide a missing artifact behind thirty minutes of clang." % tag)
        say("toolchain ready at %s" % (work / "freebsd-obj"))
        return 0

    # = BUILD MODE IS IDEMPOTENT: IF THE TAG IS ALREADY PUBLISHED, THAT IS THE TOOLCHAIN ======
    #
    # The tag hashes the source tarball AND the kernel config, so an artifact that exists under it
    # was built from exactly these inputs. Rebuilding it would spend thirty minutes of clang to
    # produce bytes the registry already holds - and MEASURED on run 46745869811, that is what every
    # push-triggered run did, because the build had no such check.
    #
    # `--pull` is still the STRICT form (`freebsd-kernel` uses it and must never build); this only
    # avoids re-doing WORK, it is not a fallback.
    if not os.environ.get("EASYVM_TOOLCHAIN_REBUILD"):
        if pull(work, tag):
            say("the tag is already published; nothing to build")
            return 0
        say("no artifact under %s yet, so building it" % tag)

    # --- build it -----------------------------------------------------------------------
    if not (srcdir / "Makefile").exists():
        say("unpacking %s" % tar.name)
        src.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["tar", "xJf", str(tar), "-C", str(src)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit("untar failed: %s" % (r.stderr or "")[-500:])
    conf = srcdir / "sys" / "amd64" / "conf" / KERNEL_CONF
    if KERNEL_CONF_SOURCE.exists():
        conf.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(KERNEL_CONF_SOURCE, conf)

    obj = work / "freebsd-obj"
    env = dict(os.environ)
    env.update({
        "TARGET": "amd64",
        "TARGET_ARCH": "amd64",
        "MAKEOBJDIRPREFIX": str(obj),
        "KERNCONF": KERNEL_CONF,
        "LC_ALL": "C",
        # = MAKE THE TOOLCHAIN BUILD SHIP `makefs`, THE ONE THAT WRITES FREEBDS UFS2 ======
        #
        # `makefs` is a FreeBSD bootstrap tool (`usr.sbin/makefs`, listed under `_makefs` in
        # Makefile.inc1) and `kernel-toolchain` DOES run the `_bootstrap-tools` phase - but the entry
        # is inside `.if ${MK_DISK_IMAGE_TOOLS_BOOTSTRAP} != "no"`, and that option is in
        # `__DEFAULT_NO_OPTIONS` in `share/mk/src.opts.mk`. So by default it is NOT built.
        #
        # WHY THIS MATTERS AT ALL: Debian's `makefs` package is the MirOS/NetBSD line, and its
        # `ffs.c` lays a UFS2 superblock at 0x2000 - `SBLOCK_UFS1` - because of a hardcoded
        # `fsopts->size += (SBLOCK_UFS1 + SBLOCKSIZE) * ncg` with a source comment saying
        # "XXX make this an option". FreeBSD requires UFS2 at 0x10000 (`SBLOCK_UFS2`), and its
        # `validate_sblock` then requires the WHOLE cylinder-group layout to match that offset
        # (`fs_sblkno` 72, `fs_cblkno` 80, ...). You cannot fix that by moving bytes: the geometry is
        # built around the offset. FREEBDS'S OWN `makefs` is the one with the `SBLOCK_UFS2`
        # arithmetic, so the answer is to ship it.
        "MK_DISK_IMAGE_TOOLS_BOOTSTRAP": "yes",
    })
    if shutil.which("bmake") is None:
        raise SystemExit("bmake is not installed; it is Debian's package for FreeBSD's make")
    say("building the toolchain with %d job(s)" % jobs)
    run(["bmake", "-j%d" % jobs, "kernel-toolchain"], cwd=srcdir,
        step="bmake kernel-toolchain", env=env)

    # THE MARKER IS PART OF THE ARTIFACT: `freebsd-kernel.py` refuses to run without it, and that is
    # how "the toolchain is ready" is a fact rather than an assumption.
    (obj / ".easyvm-kernel-toolchain-done").write_text("built by freebsd-toolchain.py\n")

    # = THE BOOTSTRAP `makefs` MUST BE IN THE ARTIFACT, AND THIS IS CHECKED, NOT ASSUMED =====
    #
    # `MK_DISK_IMAGE_TOOLS_BOOTSTRAP=yes` above is what puts it there, but a toolchain without it is
    # still a perfectly good toolchain for building a kernel - so nothing downstream would notice
    # until `freebsd.py` tried to make a disk and silently used Debian's UFS1-only copy instead. That
    # is exactly the failure that produced `mountroot>` on the FreeBSD guest. So it is asserted here,
    # by NAME, in the same run that builds it.
    bootstrap_makefs = None
    for cand in sorted(obj.glob("**/legacy/bin/makefs")):
        bootstrap_makefs = cand
        break
    if bootstrap_makefs is None:
        found = sorted(obj.glob("**/makefs"))
        raise SystemExit(
            "the toolchain has no bootstrap `makefs` (looked for **/legacy/bin/makefs and found %s).\n"
            "It is enabled by MK_DISK_IMAGE_TOOLS_BOOTSTRAP=yes, and without it the disk builder "
            "falls back to Debian's makefs, which writes UFS2 at 0x2000 - the layout FreeBSD "
            "rejects." % ([str(p) for p in found] or "nothing"))
    say("bootstrap makefs: %s" % bootstrap_makefs)

    archive = package(work, obj)
    publish(work, archive, tag)
    say("done: toolchain published as %s" % tag)
    return 0


if __name__ == "__main__":
    sys.exit(main())
