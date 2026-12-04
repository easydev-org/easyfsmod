"""easyfsmod.proto2 — the easyvm-agent protocol v2 wire, hand-rolled (protobuf + varint framing).

= WHY HAND-ROLLED, AND NOT THE `protobuf` PACKAGE =====================================

easyfsmod is a dependency-free library (see pyproject: no runtime deps). The agent protocol v2 is a
SMALL, FIXED set of messages (agent.proto), and protobuf's wire format is a few primitives:

    tag   = (field_number << 3) | wire_type
    varint  wire 0    int/uint/bool/enum
    64-bit  wire 1    fixed64/double
    len     wire 2    string/bytes/embedded-message/packed
    32-bit  wire 5    fixed32/float

So a ~200-line encoder/decoder speaks it exactly, with no codegen and no package. The messages we need
are the ones easyfsmod uses: info, exec (+job wait), file_get, file_put, file_list, shutdown. Anything
else in agent.proto is left to the (Go) daemon client; a new op here is one function.

= THE FRAME ===========================================================================

    varint(len)  then  len bytes of a serialized Frame message

A Frame is a oneof { req=2, reply=3, chunk=4 } plus id=1. A request and its reply share the Frame.id;
the guest answers concurrently, so this client matches replies by id and skips strays.
"""
from __future__ import annotations

import struct


# ---- protobuf primitives -------------------------------------------------------------

def _varint(n: int) -> bytes:
    if n < 0:
        n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _read_varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = 0
    val = 0
    while True:
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, i
        shift += 7


def _tag(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def _field_varint(field: int, n: int) -> bytes:
    return _tag(field, 0) + _varint(n)


def _field_bytes(field: int, data: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(data)) + data


def _field_str(field: int, s: str) -> bytes:
    return _field_bytes(field, s.encode())


# ---- decoding ------------------------------------------------------------------------

def _parse(buf: bytes) -> dict[int, list]:
    """Return {field: [values...]}. varint -> int, len -> bytes (sub-message stays bytes)."""
    out: dict[int, list] = {}
    i = 0
    n = len(buf)
    while i < n:
        key, i = _read_varint(buf, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            val, i = _read_varint(buf, i)
        elif wire == 2:
            ln, i = _read_varint(buf, i)
            val = buf[i:i + ln]
            i += ln
        elif wire == 1:
            val = buf[i:i + 8]
            i += 8
        elif wire == 5:
            val = buf[i:i + 4]
            i += 4
        else:
            raise ValueError("unsupported protobuf wire type %d" % wire)
        out.setdefault(field, []).append(val)
    return out


def _first(d: dict[int, list], field: int, default=None):
    v = d.get(field)
    return v[0] if v else default


# ---- Frame ---------------------------------------------------------------------------

# Frame.msg oneof field numbers (from agent.proto)
FRAME_REQ = 2
FRAME_REPLY = 3
FRAME_CHUNK = 4

# Request.op oneof field numbers
REQ_PING = 10
REQ_INFO = 11
REQ_EXEC = 12
REQ_JOB = 14
REQ_FILE_GET = 16
REQ_FILE_PUT = 17
REQ_FILE_LIST = 19
REQ_SHUTDOWN = 24

# Reply.body oneof field numbers
REP_PING = 10
REP_INFO = 11
REP_EXEC = 12
REP_JOB = 14
REP_FILE_GET = 15
REP_FILE_PUT = 16
REP_FILE_LIST = 18
REP_SHUTDOWN = 21


def _frame(frame_id: int, body_field: int, body: bytes) -> bytes:
    msg = _field_varint(1, frame_id) + _field_bytes(body_field, body)
    return _varint(len(msg)) + msg


def _request(frame_id: int, auth: str, op_field: int, op_body: bytes) -> bytes:
    req = b""
    if auth:
        req += _field_str(1, auth)
    req += _field_bytes(op_field, op_body)
    return _frame(frame_id, FRAME_REQ, req)


# ---- request bodies ------------------------------------------------------------------

def req_info() -> bytes:
    return b""


def req_exec_shell(shell: str, timeout_sec: int = 0) -> bytes:
    b = _field_str(1, shell)
    if timeout_sec:
        b += _field_varint(5, timeout_sec)
    return b


def req_job(pid: int, wait: bool = True) -> bytes:
    b = _field_varint(1, pid)
    if wait:
        b += _field_varint(2, 1)
    return b


def req_file_get(path: str) -> bytes:
    return _field_str(1, path)


def req_file_put(path: str, data: bytes, mode: int = 0o644) -> bytes:
    return _field_str(1, path) + _field_bytes(2, data) + _field_varint(3, mode)


def req_file_list(path: str) -> bytes:
    return _field_str(1, path)


def req_shutdown(mode: int = 0) -> bytes:
    return _field_varint(1, mode)


# ---- reply parsing -------------------------------------------------------------------

def parse_reply_body(frame: bytes) -> tuple[bool, str, str, dict[int, bytes]]:
    """Split a received Frame into (ok, err_code, err_msg, {body_field: body_bytes}).

    `frame` is a decoded Frame message (not the length prefix). Returns ok=False with the error code
    when the guest refused; otherwise ok=True and the oneof body under its field number.
    """
    f = _parse(frame)
    reply = _first(f, FRAME_REPLY)
    if reply is None:
        raise ValueError("frame is not a Reply (field %r)" % (list(f),))
    r = _parse(reply)
    ok = bool(_first(r, 1, 0))
    code = msg = ""
    if not ok:
        err = _first(r, 2)
        if err:
            e = _parse(err)
            code = (_first(e, 1, b"") or b"").decode("utf-8", "replace")
            msg = (_first(e, 2, b"") or b"").decode("utf-8", "replace")
        return False, code, msg, {}
    bodies = {fn: _first(r, fn) for fn in r if fn not in (1,)}
    return True, "", "", bodies


# ---- body decoders (only the reply types easyfsmod reads) ----------------------------

def dec_info(body: bytes) -> dict:
    d = _parse(body)
    return {
        "version": (_first(d, 1, b"") or b"").decode(),
        "protocol": _first(d, 2, 0),
        "os": (_first(d, 3, b"") or b"").decode(),
        "arch": (_first(d, 4, b"") or b"").decode(),
        "privileged": bool(_first(d, 5, 0)),
        "ops": [(x.decode() if isinstance(x, bytes) else x) for x in d.get(6, [])],
    }


def dec_exec(body: bytes) -> int:
    return _first(_parse(body), 1, 0)


def dec_job(body: bytes) -> dict:
    d = _parse(body)
    return {
        "state": (_first(d, 1, b"") or b"").decode(),
        "code": _first(d, 2, 0),
        "stdout": _first(d, 3, b"") or b"",
        "stderr": _first(d, 4, b"") or b"",
    }


def dec_file_get(body: bytes) -> tuple[bytes, bool]:
    d = _parse(body)
    return _first(d, 1, b"") or b"", bool(_first(d, 2, 0))


def dec_file_list(body: bytes) -> list[dict]:
    d = _parse(body)
    out = []
    for entry in d.get(1, []):
        e = _parse(entry)
        out.append({
            "name": (_first(e, 1, b"") or b"").decode("utf-8", "replace"),
            "size": _first(e, 2, 0),
            "mode": _first(e, 3, 0),
            "is_dir": bool(_first(e, 4, 0)),
            "symlink": bool(_first(e, 5, 0)),
        })
    return out


def dec_file_put(body: bytes) -> int:
    return _first(_parse(body), 1, 0)


def read_varint_stream(sock_file) -> tuple[bytes, int]:
    """Read one framed message from a socket file object: return (frame_bytes, length)."""
    n = 0
    shift = 0
    while True:
        b = sock_file.read(1)
        if not b:
            raise EOFError("connection closed reading frame length")
        v = b[0]
        n |= (v & 0x7F) << shift
        if not (v & 0x80):
            break
        shift += 7
    if n == 0 or n > (16 << 20):
        raise ValueError("bad frame length %d" % n)
    body = sock_file.read(n)
    if len(body) != n:
        raise EOFError("short frame: got %d of %d" % (len(body), n))
    return body, n


def frame_id(frame: bytes) -> int:
    return _first(_parse(frame), 1, 0)
