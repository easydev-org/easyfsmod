#!/usr/bin/env python3
"""busybox — get the static busybox an initramfs needs, from this package first and the vendor last.

= WHY A STATIC BUSYBOX AT ALL =========================================================

    An initramfs runs BEFORE the root filesystem is mounted, so it cannot borrow the guest's shell
    or libc. Its first process has to be a static binary, and `make-initramfs.py` uses busybox for
    it - `sh`, `mount`, `switch_root` and the applets a netboot needs, in one 2 MiB file.

= WHY IT IS PUBLISHED RATHER THAN DOWNLOADED ==========================================

    MEASURED on 2026-11-26: TWO separate rootfs jobs died on busybox.net in one day. The bytes never
    change, so they are pulled from this repository's own ghcr package first and from the vendor only
    when the package cannot be read.

    THE FALLBACK IS NOT REDUNDANT: a pull request from a fork cannot read a private package, and a
    registry outage is not a reason a build cannot run.

= THE SHA256 IS CHECKED EITHER WAY =====================================================

    A pull from our own package that returned the wrong bytes is exactly what a "it worked
    yesterday" build cannot detect, so the digest is verified for both paths.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import stat
import sys
import urllib.request

# THE PIN. It is the digest of the busybox 1.36.1 static binary this repository has built every
# microvm with, and it is a constant because the file is - a version that drifts silently is a guest
# whose initramfs is a different program.
BUSYBOX_SHA256 = "6e123e7f3202a8c1e9b1f94d8941580a25135382b99e8d3e34fb858bba311348"
# = THE URL NAMED A FILE THAT DOES NOT EXIST, AND THE PIN NAMED THE RIGHT ONE ==========
#
# MEASURED on run 46670251220 (arch-minimal): every fetch answered
#
#     attempt 1/3 failed (HTTP Error 404: Not Found)
#     could not fetch busybox after 3 attempts
#
# The pin, `6e123e7f...`, is the sha256 OF 1.35.0-x86_64-linux-musl - so the BYTES this repository
# has always wanted were right, and the ADDRESS was wrong in two ways at once: a version busybox.net
# does not publish (1.36.1) and an ARCHITECTURE this project cannot use (i686, on an amd64 host and an
# amd64 guest).
#
# IT WAS NEVER NOTICED BECAUSE THE PACKAGE WAS TRIED FIRST. `from_package` reads this repository's own
# ghcr tag `busybox-static`; when that tag existed, the vendor URL was never exercised. It does not
# exist in `easydev-org/easyvm-microvm`, so every build in this repository falls through to the vendor
# - and found the 404.
#
# VERIFIED before this line was changed: the URL below downloads 1,131,168 bytes, `file` says
# "ELF 64-bit LSB executable, x86-64, statically linked", and its sha256 is the pin above.
BUSYBOX_URL = "https://busybox.net/downloads/binaries/1.35.0-x86_64-linux-musl/busybox"
TAG = "busybox-static"


def _sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def from_package(dest: pathlib.Path, repository: str, token: str) -> bool:
    """Try this repository's own package. A refusal is `False`, not an error."""
    if not token:
        # AN ANONYMOUS PULL IS LEGAL FOR A PUBLIC PACKAGE and is what a fork gets; a private one
        # answers 401, which is a "no" rather than a failure.
        pass
    try:
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
        from easyvm.oci import Registry
        reg = Registry("ghcr.io", repository, token=token)
        reg.pull(TAG, dest)
        return True
    except Exception as e:
        print("  (no %s in %s: %s)" % (TAG, repository, e))
        return False


def from_vendor(dest: pathlib.Path, attempts: int = 3) -> None:
    part = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(1, attempts + 1):
        try:
            print("  fetch %s" % BUSYBOX_URL)
            with urllib.request.urlopen(BUSYBOX_URL, timeout=120) as r, open(part, "wb") as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
            part.replace(dest)
            return
        except Exception as e:
            part.unlink(missing_ok=True)
            if attempt == attempts:
                raise SystemExit("could not fetch busybox after %d attempts: %s"
                                 % (attempts, e))
            print("  attempt %d/%d failed (%s)" % (attempt, attempts, e))


def get(dest: pathlib.Path, *, repository: str = "", token: str = "",
        expected_sha256: str | None = None) -> pathlib.Path:
    """Put a static busybox at `dest`, verified, from the package first and the vendor last."""
    dest = pathlib.Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        print("  %s already present" % dest.name)
    elif not (repository and from_package(dest, repository, token)):
        from_vendor(dest)

    want = expected_sha256 or BUSYBOX_SHA256
    got = _sha256(dest)
    if got != want:
        # DELETED, so a build cannot use bytes that failed their digest and an "already present"
        # check on the next run cannot trust them.
        dest.unlink(missing_ok=True)
        raise SystemExit("%s: sha256 is %s, the pin is %s" % (dest.name, got, want))
    dest.chmod(dest.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print("  %s: %d MiB, sha256 matches" % (dest.name, dest.stat().st_size >> 20))
    return dest


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: busybox.py <destination>", file=sys.stderr)
        sys.exit(2)
    repo = os.environ.get("EASYVM_PACKAGE", "easydev-org/easyvm-microvm")
    get(pathlib.Path(sys.argv[1]), repository=repo,
        token=os.environ.get("GITHUB_TOKEN", ""),
        expected_sha256=os.environ.get("BUSYBOX_SHA256") or None)