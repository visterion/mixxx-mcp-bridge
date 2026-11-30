"""protocol.py - wire formats shared by the controller script, bridge and MCP server.

1. SysEx state messages (Mixxx controller script -> bridge)
---------------------------------------------------------
Frame:   F0 7D <payload> F7

  * 0x7D is the MIDI "non-commercial / educational use" manufacturer ID,
    so the frames can never be mistaken for a real vendor's SysEx.
  * <payload> is printable ASCII (0x20..0x7E), 1..MAX_PAYLOAD bytes. Frames
    that are longer, contain other bytes, or use another manufacturer ID are
    dropped whole. (Mixxx 2.5.6 delivered 4000-byte payloads intact in the
    experiments; 1024 is a conservative cap, the JS must split batches.)
  * The payload is one or more records separated by ';'. A malformed record
    is skipped; the other records of the frame still apply.

Records:

  S|<group>|<key>|<value>   state update. <group> is "[...]" (spaces, nested
                            brackets allowed), <key> is [A-Za-z0-9_]+,
                            <value> is a JS number as String(v) prints it.
                            Non-finite values (NaN, Infinity) are dropped.
  H|<controller>|<version>  hello, sent by init(): the controller is up. The
                            bridge clears its cache (new Mixxx session); the
                            JS then sends its full snapshot as S records.
  B                         bye, sent by shutdown(): controller gone.
  K|<seq>                   keepalive (heartbeat), sent every HEARTBEAT_INTERVAL
                            seconds; <seq> counts up from 1. The bridge treats
                            the controller as disconnected when nothing at all
                            (heartbeat, state, hello) arrived for
                            HEARTBEAT_TIMEOUT seconds, e.g. Mixxx froze, was
                            killed without shutdown(), or the controller was
                            disabled.

Example: F0 7D "S|[Channel1]|bpm|92.66666666666667" F7

Commands never use SysEx: Python -> Mixxx is CC only (src/controls.py).

2. Bridge socket protocol (MCP server -> bridge)
------------------------------------------------
Unix stream socket (default $XDG_RUNTIME_DIR/mixxx-mcp-bridge.sock, else
/run/user/<uid>/mixxx-mcp-bridge.sock; mode 0600; override with
$MIXXX_MCP_BRIDGE_SOCKET). JSON lines: one request object per
line, one response object per line, any number per connection.

Requests:
  {"op": "ping"}
  {"op": "get_state", "groups": ["[Channel1]", ...] | null}
  {"op": "send_cc", "messages": [[status, cc, value], ...]}   status 0xB0..0xBF
  {"op": "wait_for", "group": g, "key": k, "equals": v | null,
   "tolerance": 0.0, "after": <unix ts> | null, "timeout": 2.0}

Responses: {"ok": true, ...} or {"ok": false, "error": "...", "code": "..."}.
Every response carries "connected" (bool), "last_rx" (unix ts or null) and
"disconnect_reason" (why the controller counts as not connected, or null).
  ping      -> + "bridge", "protocol", "port", "pid", "hello",
              "heartbeat" ({"seq", "ts"} of the last K record, or null)
  get_state -> + "state": {group: {key: {"value": v, "ts": t}}}
  send_cc   -> + "sent": n; refused with code "not_connected" until the first
              hello since bridge start arrived (feedback alone is not enough:
              a Mixxx that started before the bridge never receives commands),
              after a bye, and while no feedback arrived for HEARTBEAT_TIMEOUT
              seconds
  wait_for  -> + "matched": bool, "value": v | null, "ts": t | null
"""

from __future__ import annotations

import json
import math
import os
import re
from typing import NamedTuple, Sequence, Union

# ── SysEx ────────────────────────────────────────────────────────────────────

SYSEX_START = 0xF0
SYSEX_END = 0xF7
MANUFACTURER_ID = 0x7D
MAX_PAYLOAD = 1024
PROTOCOL_VERSION = 1
HEARTBEAT_INTERVAL = 2.0   # seconds between K records from the controller script
HEARTBEAT_TIMEOUT = 6.0    # no feedback for longer than this -> controller disconnected
CONTROLLER_NAME = "mixxx-mcp"
RECORD_SEP = ";"
FIELD_SEP = "|"

_GROUP_RE = re.compile(r"^\[[A-Za-z0-9_ \[\]]+\]$")  # space: "[Mixer Profile]"
_KEY_RE = re.compile(r"^[A-Za-z0-9_]+$")
_NUMBER_RE = re.compile(r"^-?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")


class StateUpdate(NamedTuple):
    group: str
    key: str
    value: float


class Hello(NamedTuple):
    controller: str
    version: int


class Bye(NamedTuple):
    pass


class Heartbeat(NamedTuple):
    seq: int


Record = Union[StateUpdate, Hello, Bye, Heartbeat]


def format_state(group: str, key: str, value: float) -> str:
    return FIELD_SEP.join(("S", group, key, repr(float(value))))


def format_hello(controller: str = CONTROLLER_NAME, version: int = PROTOCOL_VERSION) -> str:
    return FIELD_SEP.join(("H", controller, str(version)))


def format_bye() -> str:
    return "B"


def format_heartbeat(seq: int) -> str:
    return FIELD_SEP.join(("K", str(int(seq))))


def join_records(records: Sequence[str]) -> str:
    return RECORD_SEP.join(records)


def encode_sysex(payload: str) -> list[int]:
    """Frame a payload as F0 7D <ascii> F7. Raises ValueError if invalid."""
    if not payload:
        raise ValueError("empty SysEx payload")
    if len(payload) > MAX_PAYLOAD:
        raise ValueError(f"SysEx payload too long: {len(payload)} > {MAX_PAYLOAD}")
    data = []
    for ch in payload:
        b = ord(ch)
        if not 0x20 <= b <= 0x7E:
            raise ValueError(f"SysEx payload must be printable ASCII, got {ch!r}")
        data.append(b)
    return [SYSEX_START, MANUFACTURER_ID, *data, SYSEX_END]


def _parse_record(text: str):
    fields = text.split(FIELD_SEP)
    kind = fields[0]
    if kind == "S" and len(fields) == 4:
        _, group, key, raw = fields
        if not _GROUP_RE.match(group) or not _KEY_RE.match(key) or not _NUMBER_RE.match(raw):
            return None
        value = float(raw)
        if not math.isfinite(value):
            return None
        return StateUpdate(group, key, value)
    if kind == "H" and len(fields) == 3:
        if not fields[2].isdigit():
            return None
        return Hello(fields[1], int(fields[2]))
    if kind == "B" and len(fields) == 1:
        return Bye()
    if kind == "K" and len(fields) == 2:
        if not fields[1].isdigit():
            return None
        return Heartbeat(int(fields[1]))
    return None


def decode_sysex(data: Sequence[int]) -> list[Record]:
    """Decode one SysEx frame. Malformed frames give []; bad records are skipped."""
    msg = list(data)
    if len(msg) < 4 or msg[0] != SYSEX_START or msg[-1] != SYSEX_END or msg[1] != MANUFACTURER_ID:
        return []
    body = msg[2:-1]
    if len(body) > MAX_PAYLOAD or any(not 0x20 <= b <= 0x7E for b in body):
        return []
    records = []
    for text in bytes(body).decode("ascii").split(RECORD_SEP):
        if text:
            rec = _parse_record(text)
            if rec is not None:
                records.append(rec)
    return records


# ── Socket protocol ──────────────────────────────────────────────────────────

SOCKET_ENV = "MIXXX_MCP_BRIDGE_SOCKET"
SOCKET_NAME = "mixxx-mcp-bridge.sock"
MAX_LINE = 65536
MAX_MESSAGES = 512
DEFAULT_WAIT_TIMEOUT = 2.0
MAX_WAIT_TIMEOUT = 60.0

OPS = ("ping", "get_state", "send_cc", "wait_for")

CODE_NOT_CONNECTED = "not_connected"
CODE_BAD_REQUEST = "bad_request"
CODE_INTERNAL = "internal"

NOT_CONNECTED_MSG = "Mixxx controller not connected (no feedback received yet)"


NO_HELLO_MSG = ("Mixxx controller not connected (feedback without hello since bridge start: "
                "restart Mixxx after the bridge; commands would not reach it)")
BYE_MSG = ("Mixxx controller not connected (the controller script said bye: Mixxx closed "
           "or the controller was disabled)")


def stale_msg(age: float) -> str:
    return (f"Mixxx controller not connected (no feedback for {age:.1f} s; heartbeat timeout "
            f"{HEARTBEAT_TIMEOUT:g} s: Mixxx stopped, froze, or the controller was disabled)")


class ProtocolError(ValueError):
    pass


def default_socket_path() -> str:
    """$MIXXX_MCP_BRIDGE_SOCKET, else $XDG_RUNTIME_DIR/mixxx-mcp-bridge.sock, else
    /run/user/<uid>/mixxx-mcp-bridge.sock."""
    env = os.environ.get(SOCKET_ENV)
    if env:
        return env
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return os.path.join(runtime_dir, SOCKET_NAME)
    return f"/run/user/{os.getuid()}/{SOCKET_NAME}"


def dumps_line(obj: dict) -> bytes:
    return (json.dumps(obj, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def loads_line(line: bytes, limit: int = MAX_LINE) -> dict:
    """Parse one JSON line. Requests are capped at MAX_LINE; callers may allow more."""
    if len(line) > limit:
        raise ProtocolError(f"line too long ({len(line)} > {limit} bytes)")
    try:
        obj = json.loads(line.decode("utf-8"))
    except RecursionError:
        raise ProtocolError("invalid JSON line: nested too deeply") from None
    except ValueError as e:  # includes UnicodeDecodeError and JSONDecodeError
        raise ProtocolError(f"invalid JSON line: {e}") from None
    if not isinstance(obj, dict):
        raise ProtocolError("a line must hold one JSON object")
    return obj


def _int7(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 127


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def validate_request(req: dict) -> dict:
    """Check a request and return a normalised copy. Raises ProtocolError."""
    op = req.get("op")
    if op not in OPS:
        raise ProtocolError(f"unknown op {op!r}; expected one of {', '.join(OPS)}")
    if op == "ping":
        return {"op": op}
    if op == "get_state":
        groups = req.get("groups")
        if groups is not None and (not isinstance(groups, list) or not all(isinstance(g, str) for g in groups)):
            raise ProtocolError("groups must be a list of strings or null")
        return {"op": op, "groups": groups}
    if op == "send_cc":
        msgs = req.get("messages")
        if not isinstance(msgs, list) or not 1 <= len(msgs) <= MAX_MESSAGES:
            raise ProtocolError(f"messages must be a list of 1..{MAX_MESSAGES} [status, cc, value] triples")
        out = []
        for m in msgs:
            if (not isinstance(m, (list, tuple)) or len(m) != 3
                    or not isinstance(m[0], int) or isinstance(m[0], bool) or not 0xB0 <= m[0] <= 0xBF
                    or not _int7(m[1]) or not _int7(m[2])):
                raise ProtocolError(f"bad CC message {m!r}: need [0xB0..0xBF, 0..127, 0..127]")
            out.append((m[0], m[1], m[2]))
        return {"op": op, "messages": out}
    # wait_for
    group, key = req.get("group"), req.get("key")
    if not isinstance(group, str) or not isinstance(key, str):
        raise ProtocolError("wait_for needs group and key strings")
    equals = req.get("equals")
    tolerance = req.get("tolerance", 0.0)
    after = req.get("after")
    timeout = req.get("timeout", DEFAULT_WAIT_TIMEOUT)
    if equals is not None and not _number(equals):
        raise ProtocolError("equals must be a number or null")
    if not _number(tolerance) or tolerance < 0:
        raise ProtocolError("tolerance must be a number >= 0")
    if after is not None and not _number(after):
        raise ProtocolError("after must be a unix timestamp or null")
    if not _number(timeout) or not 0 <= timeout <= MAX_WAIT_TIMEOUT:
        raise ProtocolError(f"timeout must be 0..{MAX_WAIT_TIMEOUT} seconds")
    return {"op": op, "group": group, "key": key, "equals": equals,
            "tolerance": float(tolerance), "after": after, "timeout": float(timeout)}
