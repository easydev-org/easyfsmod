"""easyfsmod.agent — drive easyvm-agent v2 over its REVERSE channel (protobuf), from the host.

= WHAT CHANGED, AND WHY ================================================================

easyvm-agent v0.0.8+ removed the HTTP listening mode; there is now ONE transport: the agent DIALS OUT
(`-connect host:port`) and speaks protocol v2 (length-prefixed protobuf Frames) over that connection.
easyfsmod has no daemon, so it runs the accepting side itself: `ReverseAgentServer` binds a host-local
port, the guest agent dials `10.0.2.2:<port>` (qemu user-net maps 10.0.2.2 to the host loopback), and
`Agent` then issues request/reply frames over that one socket.

= THE CHANNEL UNDER qemu USER-NET =====================================================

QEMU's slirp gives the guest 10.0.2.15 and maps 10.0.2.2 to the HOST's loopback at the SAME port
(this is how the OpenBSD builder's `ftp http://10.0.2.2:80/...` always worked). So a host listener on
127.0.0.1:47590 is reached by a guest that dials 10.0.2.2:47590 — no `hostfwd`, no tap, no root.

The port is therefore FIXED (the guest unit bakes `-connect 10.0.2.2:47590`), which means one appliance
per host at a time. easyfsmod's Editor is a context manager used one at a time; if the port is taken a
clear error names it. Override with EASYFSMOD_AGENT_PORT (and it must match the image's baked unit).

= WHY NO HTTP ANY MORE ================================================================

v2's `bytes data` carries a file chunk as RAW bytes (the old HTTP agent sent whole files over HTTP,
which was fine, but the binary no longer serves HTTP). This module speaks the same messages the Go
daemon client (`easyvm/internal/daemon/agentproto.go`) does: info, exec+job, file_get, file_put,
file_list, shutdown.
"""
from __future__ import annotations

import socket
import threading

from . import proto2


class AgentError(RuntimeError):
    """The agent refused a request or could not be reached."""


class HttpAgent:
    """LEGACY HTTP client — kept ONLY for the macOS Recovery appliance.

    macOS's darwin agent (easyvm-macos `macos-asset-easyvm-agent`, pinned to easyvm-agent v0.1.0)
    still ships the HTTP listening mode and is reached through qemu `hostfwd`; the Linux/BSD appliances
    moved to the v2 reverse channel below. macOS is a separate, paused path — do not extend this.
    """

    def __init__(self, host: str, port: int, token: str = "", timeout: float = 3600):
        self.base = "http://%s:%d" % (host, port)
        self.token = token
        self.timeout = timeout

    def _req(self, method: str, path: str, data: bytes | None = None,
             timeout: float | None = None) -> tuple[int, bytes]:
        import json as _json  # noqa: F401
        import urllib.error
        import urllib.request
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

    def healthz(self) -> bool:
        try:
            st, _ = self._req("GET", "/healthz", timeout=5)
            return st == 200
        except AgentError:
            return False

    def exec(self, line: str, *, timeout: int = 3600) -> tuple[int, str]:
        import json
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

    def ls(self, path: str) -> list[str]:
        import json
        import urllib.parse
        st, raw = self._req("GET", "/files?path=" + urllib.parse.quote(path))
        if st != 200:
            raise AgentError("ls %s: HTTP %d" % (path, st))
        doc = json.loads(raw)
        return [e["name"] for e in doc.get("entries", [])]

    def read(self, path: str) -> bytes:
        import urllib.parse
        st, raw = self._req("GET", "/file?path=" + urllib.parse.quote(path))
        if st != 200:
            raise AgentError("read %s: HTTP %d" % (path, st))
        return raw

    def write(self, path: str, data: bytes) -> None:
        import urllib.parse
        st, raw = self._req("PUT", "/file?path=" + urllib.parse.quote(path), data)
        if st != 200:
            raise AgentError("write %s: HTTP %d %s" % (path, st, raw.decode(errors="replace")[:300]))

    def remove(self, path: str) -> None:
        import urllib.parse
        st, _ = self._req("DELETE", "/file?path=" + urllib.parse.quote(path))
        if st not in (200, 404):
            raise AgentError("remove %s: HTTP %d" % (path, st))

    def shutdown(self) -> None:
        try:
            self._req("POST", "/shutdown", b"{}", timeout=10)
        except AgentError:
            pass


class Agent:
    """Protocol-v2 client over ONE established (reverse) connection."""

    def __init__(self, conn: socket.socket, token: str = "", timeout: float = 3600):
        self.conn = conn
        self.token = token
        self.timeout = timeout
        self._id = 0
        self._mu = threading.Lock()
        self._rf = conn.makefile("rb")

    def _roundtrip(self, op_field: int, body: bytes, timeout: float) -> dict[int, bytes]:
        with self._mu:
            self._id += 1
            rid = self._id
            try:
                self.conn.settimeout(timeout)
                self.conn.sendall(proto2._request(rid, self.token, op_field, body))
                while True:
                    frame, _ = proto2.read_varint_stream(self._rf)
                    if proto2.frame_id(frame) != rid:
                        continue  # a stray frame for another in-flight id
                    ok, code, msg, bodies = proto2.parse_reply_body(frame)
                    if not ok:
                        raise AgentError("the guest agent refused: %s: %s" % (code, msg))
                    return bodies
            except (OSError, EOFError) as e:
                raise AgentError("agent connection: %s" % e) from e

    # ------------------------------------------------------------------ liveness

    def healthz(self) -> bool:
        try:
            self._roundtrip(proto2.REQ_PING, b"", 5)
            return True
        except AgentError:
            return False

    def info(self) -> dict:
        b = self._roundtrip(proto2.REQ_INFO, proto2.req_info(), 15)
        body = b.get(proto2.REP_INFO)
        if body is None:
            raise AgentError("info: no info body")
        return proto2.dec_info(body)

    # ------------------------------------------------------------------ exec

    def exec(self, line: str, *, timeout: int = 3600) -> tuple[int, str]:
        """Run a shell line in the guest (root). Returns (exit_code, combined output)."""
        b = self._roundtrip(proto2.REQ_EXEC, proto2.req_exec_shell(line, int(timeout)),
                            timeout + 30)
        body = b.get(proto2.REP_EXEC)
        if body is None:
            raise AgentError("exec: no exec body")
        pid = proto2.dec_exec(body)
        if not pid:
            raise AgentError("exec: no pid")
        jb = self._roundtrip(proto2.REQ_JOB, proto2.req_job(pid, wait=True), timeout + 30)
        jbody = jb.get(proto2.REP_JOB)
        if jbody is None:
            raise AgentError("exec: no job body")
        j = proto2.dec_job(jbody)
        out = (j["stdout"] or b"").decode("utf-8", "replace") + (j["stderr"] or b"").decode("utf-8", "replace")
        if j["state"] != "exited":
            raise AgentError("exec: job state %r after wait" % j["state"])
        return int(j["code"]), out

    def must(self, line: str, *, timeout: int = 3600) -> str:
        code, out = self.exec(line, timeout=timeout)
        if code != 0:
            raise AgentError("command failed (%d): %s\n%s" % (code, line, out[-4000:]))
        return out

    # ------------------------------------------------------------------ files

    def ls(self, path: str) -> list[str]:
        b = self._roundtrip(proto2.REQ_FILE_LIST, proto2.req_file_list(path), self.timeout)
        body = b.get(proto2.REP_FILE_LIST)
        if body is None:
            raise AgentError("ls %s: no file_list body" % path)
        return [e["name"] for e in proto2.dec_file_list(body)]

    def read(self, path: str) -> bytes:
        b = self._roundtrip(proto2.REQ_FILE_GET, proto2.req_file_get(path), self.timeout)
        body = b.get(proto2.REP_FILE_GET)
        if body is None:
            raise AgentError("read %s: no file_get body" % path)
        data, _eof = proto2.dec_file_get(body)
        return data

    def write(self, path: str, data: bytes) -> None:
        b = self._roundtrip(proto2.REQ_FILE_PUT, proto2.req_file_put(path, data), self.timeout)
        if proto2.REP_FILE_PUT not in b:
            raise AgentError("write %s: no file_put body" % path)

    def remove(self, path: str) -> None:
        # no dedicated remove op; rm through exec. (file ops are get/put/list/stat/open.)
        code, out = self.exec("rm -f %s" % _shq(path))
        if code != 0:
            raise AgentError("remove %s: %s" % (path, out[-300:]))

    # ------------------------------------------------------------------ power

    def shutdown(self) -> None:
        try:
            self._roundtrip(proto2.REQ_SHUTDOWN, proto2.req_shutdown(0), 10)
        except AgentError:
            pass


def _shq(s: str) -> str:
    import shlex
    return shlex.quote(s)


class ReverseAgentServer:
    """The HOST side of the reverse channel: bind 127.0.0.1:<port>, accept the guest agent's dial-out.

    The guest dials 10.0.2.2:<port>, which qemu user-net maps to this loopback listener. One accepted
    connection is the whole channel (the agent reconnects with backoff if it drops; we keep the newest).
    """

    def __init__(self, port: int, token: str = ""):
        self.port = port
        self.token = token
        self._sock: socket.socket | None = None
        self.conn: socket.socket | None = None
        self._agent: Agent | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> "ReverseAgentServer":
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", self.port))
        except OSError as e:
            raise SystemExit(
                "easyfsmod: cannot bind 127.0.0.1:%d for the agent reverse channel: %s. "
                "Another appliance is already using this port; the port is fixed because the guest "
                "unit bakes `-connect 10.0.2.2:%d`. Stop the other run, or set EASYFSMOD_AGENT_PORT "
                "(and rebuild the image with the same port)." % (self.port, e, self.port))
        s.listen(4)
        s.settimeout(1.0)
        self._sock = s
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        return self

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.conn = conn
            # ONE Agent (one buffered reader) per connection. Creating a fresh Agent per call makes a
            # second makefile("rb") that does not see bytes the first one already buffered -> frame
            # desync (protobuf "wire type" errors). Reuse this single agent for healthz AND exec.
            self._agent = Agent(conn, self.token)

    def healthz(self) -> bool:
        if self.conn is None or self._agent is None:
            return False
        try:
            return self._agent.healthz()
        except Exception:  # noqa: BLE001
            return False

    def agent(self) -> Agent:
        if self._agent is None:
            raise AgentError("the guest agent has not connected to 127.0.0.1:%d yet" % self.port)
        return self._agent

    def close(self) -> None:
        self._stop.set()
        try:
            if self.conn is not None:
                self.conn.close()
        except OSError:
            pass
        try:
            if self._sock is not None:
                self._sock.close()
        except OSError:
            pass
