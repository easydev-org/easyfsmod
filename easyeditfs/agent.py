"""easyeditfs.agent — a small HTTP client for easyvm-agent running inside the appliance guest.

The appliance boots `easyvm-agent` (a static Go binary, easydev-org/easyvm-agent) which listens on a
guest port that qemu's user-mode network forwards to a host-local port. This module is the HOST end:
`GET /healthz`, `POST /exec`, `GET/PUT /file`, `GET /files`, `POST /shutdown`.

No daemon, no qga, no shared folder: one TCP forward, standard HTTP, JSON bodies. A step's output comes
back in the response, so the host script runs the target-disk work one command at a time and reads each
result before the next.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request


class AgentError(RuntimeError):
    """The agent refused a request or could not be reached."""


class Agent:
    def __init__(self, host: str, port: int, token: str = "", timeout: float = 3600):
        self.base = "http://%s:%d" % (host, port)
        self.token = token
        self.timeout = timeout

    def _req(self, method: str, path: str, data: bytes | None = None,
             timeout: float | None = None) -> tuple[int, bytes]:
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if self.token:
            req.add_header("X-Agent-Token", self.token)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except (urllib.error.URLError, OSError) as e:
            raise AgentError("agent at %s: %s" % (self.base, e)) from e

    # ------------------------------------------------------------------ liveness

    def healthz(self) -> bool:
        try:
            st, _ = self._req("GET", "/healthz", timeout=5)
            return st == 200
        except AgentError:
            return False

    # ------------------------------------------------------------------ exec

    def exec(self, line: str, *, timeout: int = 3600) -> tuple[int, str]:
        """Run a shell line in the guest (root). Returns (exit_code, combined output)."""
        body = json.dumps({"sh": line, "timeout": timeout}).encode()
        st, raw = self._req("POST", "/exec", body, timeout=timeout + 30)
        if st != 200:
            raise AgentError("exec HTTP %d: %s" % (st, raw.decode(errors="replace")[:500]))
        doc = json.loads(raw)
        out = (doc.get("stdout") or "") + (doc.get("stderr") or "")
        return int(doc.get("code", 0)), out

    def must(self, line: str, *, timeout: int = 3600) -> str:
        code, out = self.exec(line, timeout=timeout)
        if code != 0:
            raise AgentError("command failed (%d): %s\n%s" % (code, line, out[-4000:]))
        return out

    # ------------------------------------------------------------------ files

    def ls(self, path: str) -> list[str]:
        st, raw = self._req("GET", "/files?path=" + urllib.parse.quote(path))
        if st != 200:
            raise AgentError("ls %s: HTTP %d" % (path, st))
        doc = json.loads(raw)
        return [e["name"] for e in doc.get("entries", [])]

    def read(self, path: str) -> bytes:
        st, raw = self._req("GET", "/file?path=" + urllib.parse.quote(path))
        if st != 200:
            raise AgentError("read %s: HTTP %d" % (path, st))
        return raw

    def write(self, path: str, data: bytes) -> None:
        st, raw = self._req("PUT", "/file?path=" + urllib.parse.quote(path), data)
        if st != 200:
            raise AgentError("write %s: HTTP %d %s" % (path, st, raw.decode(errors="replace")[:300]))

    def remove(self, path: str) -> None:
        st, _ = self._req("DELETE", "/file?path=" + urllib.parse.quote(path))
        if st not in (200, 404):
            raise AgentError("remove %s: HTTP %d" % (path, st))

    # ------------------------------------------------------------------ power

    def shutdown(self) -> None:
        try:
            self._req("POST", "/shutdown", b"{}", timeout=10)
        except AgentError:
            pass


import urllib.parse  # noqa: E402  (used by ls/read/write above)