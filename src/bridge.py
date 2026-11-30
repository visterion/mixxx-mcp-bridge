"""bridge.py - long-lived MIDI bridge between Mixxx and the MCP server.

Mixxx 2.5.6 opens MIDI controllers only at start-up (no hot-plug), while MCP
stdio servers come and go with every Claude session. So this process owns
the two virtual ALSA ports for the lifetime of the desktop session:

  OUT "mixxx-mcp"  -> Mixxx controller input  (commands as CC, src/controls.py)
  IN  "mixxx-mcp"  <- Mixxx controller output (state as SysEx, src/protocol.py)

Mixxx pairs an input and an output with the same port name into one
controller (documentation/arc42/08-concepts.md). The bridge keeps the decoded state in
a cache and serves it, plus a CC send operation, on a Unix socket
(JSON lines, see src/protocol.py). Start order: bridge -> Mixxx -> Claude.

Only one bridge may run: a second instance exits with code 3 when the lock
is held, the socket answers, or an ALSA port with the same name exists (two
port pairs would give Mixxx two controllers).

Run: python -m src.bridge [--socket PATH] [--port-name NAME] [--log-level LEVEL]
Logs go to stdout (the journal under systemd).
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import logging
import os
import re
import signal
import socket
import socketserver
import sys
import threading
import time
from typing import Callable, Optional, Protocol

from . import protocol
from .protocol import Bye, Hello, ProtocolError
from .state import StateCache

log = logging.getLogger("mixxx-mcp.bridge")

DEFAULT_PORT_NAME = "mixxx-mcp"
EXIT_ALREADY_RUNNING = 3
IDLE_TIMEOUT = 30.0  # seconds a client connection may stay silent
ALSA_CLIENTS = "/proc/asound/seq/clients"

MessageCallback = Callable[[list], None]


class BridgeAlreadyRunning(RuntimeError):
    pass


class PortInUse(BridgeAlreadyRunning):
    pass


# ── MIDI backends ────────────────────────────────────────────────────────────

class MidiBackend(Protocol):
    def open(self, port_name: str, on_message: MessageCallback) -> None: ...
    def send(self, message: list) -> None: ...
    def close(self) -> None: ...


_ALSA_PORT_RE = re.compile(r'^\s*Port\s+\d+\s*:\s*"(.*)"')


def parse_alsa_port_names(text: str) -> set[str]:
    """Port names from /proc/asound/seq/clients (PortMidi pairs by these)."""
    names = set()
    for line in text.splitlines():
        m = _ALSA_PORT_RE.match(line)
        if m:
            names.add(m.group(1))
    return names


def existing_alsa_port_names(path: str = ALSA_CLIENTS) -> Optional[set[str]]:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return parse_alsa_port_names(f.read())
    except OSError:
        return None


class RtMidiBackend:
    """Two python-rtmidi virtual ports on the ALSA sequencer."""

    def __init__(self) -> None:
        self._out = None
        self._in = None

    def open(self, port_name: str, on_message: MessageCallback) -> None:
        import rtmidi  # deferred: unit tests use a fake backend without ALSA

        names = existing_alsa_port_names()
        if names is None:
            log.warning("cannot read %s; skipping duplicate-port check", ALSA_CLIENTS)
        elif port_name in names:
            raise PortInUse(
                f"an ALSA MIDI port named {port_name!r} already exists (another bridge or an "
                f"old mixxx-mcp server?); refusing to create a second pair"
            )
        out = rtmidi.MidiOut()
        out.open_virtual_port(port_name)
        inp = rtmidi.MidiIn()
        inp.ignore_types(sysex=False, timing=True, active_sense=True)
        inp.set_callback(lambda event, _data=None: on_message(list(event[0])))
        inp.open_virtual_port(port_name)
        self._out, self._in = out, inp

    def send(self, message: list) -> None:
        self._out.send_message(message)

    def close(self) -> None:
        for port in (self._in, self._out):
            if port is not None:
                try:
                    port.close_port()
                    port.delete()  # destroys the ALSA client, so the port name is free again
                except Exception:  # noqa: BLE001 - best effort on shutdown
                    pass
        self._in = self._out = None


# ── Bridge ───────────────────────────────────────────────────────────────────

class _Handler(socketserver.StreamRequestHandler):
    def setup(self) -> None:
        # Idle connections are closed after bridge.idle_timeout seconds without a request.
        self.timeout = self.server.bridge.idle_timeout  # type: ignore[attr-defined]
        super().setup()

    def handle(self) -> None:
        bridge: Bridge = self.server.bridge  # type: ignore[attr-defined]
        while True:
            try:
                line = self.rfile.readline(protocol.MAX_LINE + 1)
            except OSError:
                return
            if not line:
                return
            if len(line) > protocol.MAX_LINE:
                self._reply({"ok": False, "error": "line too long", "code": protocol.CODE_BAD_REQUEST})
                return
            try:
                req = protocol.loads_line(line)
            except ProtocolError as e:
                self._reply(bridge._error(str(e), protocol.CODE_BAD_REQUEST))
                continue
            self._reply(bridge.handle(req))

    def _reply(self, obj: dict) -> None:
        try:
            self.wfile.write(protocol.dumps_line(obj))
            self.wfile.flush()
        except OSError:
            pass


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False


class Bridge:
    def __init__(self, socket_path: str, backend: MidiBackend, port_name: str = DEFAULT_PORT_NAME,
                 clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self.socket_path = socket_path
        self.port_name = port_name
        self.backend = backend
        self.cache = StateCache(clock, monotonic=monotonic)
        self._clock = clock
        self._lock_fd: Optional[int] = None
        self._server: Optional[_Server] = None
        self._thread: Optional[threading.Thread] = None
        self._midi_open = False
        self._send_lock = threading.Lock()
        self.idle_timeout = IDLE_TIMEOUT

    # ── lifecycle ────────────────────────────────────────────────────────
    def start(self) -> None:
        """Acquire the single-instance lock, open MIDI, bind the socket, serve."""
        self._acquire_lock()
        try:
            self._refuse_live_socket()
            self.backend.open(self.port_name, self._on_midi)
            self._midi_open = True
            self._bind()
        except BaseException:
            self.stop()
            raise
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.1},
                                        name="bridge-socket", daemon=True)
        self._thread.start()
        log.info("bridge ready: MIDI ports %r (in+out), socket %s", self.port_name, self.socket_path)

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
            try:
                os.unlink(self.socket_path)
            except FileNotFoundError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        if self._midi_open:
            self.backend.close()
            self._midi_open = False
        if self._lock_fd is not None:
            os.close(self._lock_fd)  # releases the flock
            self._lock_fd = None

    def _acquire_lock(self) -> None:
        parent = os.path.dirname(self.socket_path) or "."
        os.makedirs(parent, mode=0o700, exist_ok=True)
        fd = os.open(self.socket_path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(fd)
            if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                raise BridgeAlreadyRunning(f"another bridge holds {self.socket_path}.lock") from None
            raise
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._lock_fd = fd

    def _refuse_live_socket(self) -> None:
        if not os.path.exists(self.socket_path):
            return
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(1.0)
        try:
            probe.connect(self.socket_path)
        except OSError:
            log.info("removing stale socket %s", self.socket_path)
            os.unlink(self.socket_path)
            return
        finally:
            probe.close()
        raise BridgeAlreadyRunning(f"a live bridge already answers on {self.socket_path}")

    def _bind(self) -> None:
        old = os.umask(0o177)
        try:
            server = _Server(self.socket_path, _Handler, bind_and_activate=True)
        finally:
            os.umask(old)
        os.chmod(self.socket_path, 0o600)
        server.bridge = self  # type: ignore[attr-defined]
        self._server = server

    # ── MIDI in ──────────────────────────────────────────────────────────
    def _on_midi(self, message: list) -> None:
        if not message:
            return
        if message[0] != protocol.SYSEX_START:
            log.debug("ignoring non-SysEx message %s", [hex(b) for b in message[:3]])
            return
        records = protocol.decode_sysex(message)
        if not records:
            log.debug("ignoring malformed SysEx (%d bytes)", len(message))
            return
        for rec in records:
            if isinstance(rec, Hello):
                log.info("controller hello: %s protocol %d (state cache reset)", rec.controller, rec.version)
                if rec.version != protocol.PROTOCOL_VERSION:
                    log.warning("controller protocol %d != bridge protocol %d", rec.version, protocol.PROTOCOL_VERSION)
            elif isinstance(rec, Bye):
                log.info("controller bye: Mixxx closed the controller")
        before = self.cache.disconnect_reason()
        n = self.cache.apply(records)
        if n:
            log.debug("state: %d update(s)", n)
        after = self.cache.disconnect_reason()
        if after != before:  # log connection changes once, not every heartbeat
            if after is None:
                log.info("controller connected")
            elif after == protocol.NO_HELLO_MSG:
                log.warning("%s", after)

    # ── requests ─────────────────────────────────────────────────────────
    def _base(self) -> dict:
        reason = self.cache.disconnect_reason()
        return {"connected": reason is None, "last_rx": self.cache.last_rx, "disconnect_reason": reason}

    def _error(self, message: str, code: str) -> dict:
        return {"ok": False, "error": message, "code": code, **self._base()}

    def handle(self, raw: dict) -> dict:
        try:
            req = protocol.validate_request(raw)
        except ProtocolError as e:
            return self._error(str(e), protocol.CODE_BAD_REQUEST)
        op = req["op"]
        try:
            if op == "ping":
                return {"ok": True, "bridge": "mixxx-mcp-bridge", "protocol": protocol.PROTOCOL_VERSION,
                        "port": self.port_name, "pid": os.getpid(), "hello": self.cache.hello,
                        "heartbeat": self.cache.heartbeat, **self._base()}
            if op == "get_state":
                return {"ok": True, "state": self.cache.snapshot(req["groups"]), **self._base()}
            if op == "send_cc":
                reason = self.cache.disconnect_reason()
                if reason is not None:
                    return self._error(reason, protocol.CODE_NOT_CONNECTED)
                with self._send_lock:  # keep MSB/LSB pairs of one request together
                    for m in req["messages"]:
                        self.backend.send(list(m))
                log.debug("sent %d CC message(s)", len(req["messages"]))
                return {"ok": True, "sent": len(req["messages"]), **self._base()}
            # wait_for
            matched, value, ts = self.cache.wait_for(req["group"], req["key"], req["equals"],
                                                     req["tolerance"], req["after"], req["timeout"])
            return {"ok": True, "matched": matched, "value": value, "ts": ts, **self._base()}
        except Exception as e:  # noqa: BLE001 - never let one request kill the bridge
            log.exception("request %s failed", op)
            return self._error(f"{type(e).__name__}: {e}", protocol.CODE_INTERNAL)


# ── entry point ──────────────────────────────────────────────────────────────

def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="mixxx-mcp MIDI bridge (owns the virtual mixxx-mcp ports)")
    parser.add_argument("--socket", default=protocol.default_socket_path(), help="Unix socket path")
    parser.add_argument("--port-name", default=DEFAULT_PORT_NAME, help="virtual MIDI port name (both directions)")
    parser.add_argument("--log-level", default="INFO", help="DEBUG, INFO, WARNING")
    args = parser.parse_args(argv)

    logging.basicConfig(stream=sys.stdout, level=args.log_level.upper(),
                        format="%(levelname)s %(name)s: %(message)s")
    bridge = Bridge(args.socket, RtMidiBackend(), args.port_name)
    try:
        bridge.start()
    except BridgeAlreadyRunning as e:
        log.error("refusing to start: %s", e)
        return EXIT_ALREADY_RUNNING

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        while not stop.wait(3600):
            pass
    finally:
        log.info("shutting down")
        bridge.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
