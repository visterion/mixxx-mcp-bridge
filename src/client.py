"""client.py - minimal JSON-lines client for the bridge socket (used by the MCP server)."""

from __future__ import annotations

import socket
from typing import Optional

from . import protocol

MAX_RESPONSE = 16 * protocol.MAX_LINE


class BridgeError(RuntimeError):
    pass


class BridgeNotRunning(BridgeError):
    def __init__(self, path: str) -> None:
        super().__init__(
            f"bridge not running (no answer on {path}); start it with "
            f"'systemctl --user start mixxx-mcp-bridge', "
            f"then (re)start Mixxx"
        )
        self.path = path


class BridgeClient:
    """One connection per request: survives bridge restarts without state.

    Every failure to talk to the bridge (not running, permission denied, connection reset,
    a garbled answer, a timeout) surfaces as a BridgeError, which the tools turn into an
    {"ok": false, "error": ...} result.
    """

    def __init__(self, path: Optional[str] = None, timeout: float = 5.0) -> None:
        self.path = path or protocol.default_socket_path()
        self.timeout = timeout

    def request(self, req: dict, timeout: Optional[float] = None) -> dict:
        timeout = self.timeout if timeout is None else timeout
        sock = None
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            try:
                sock.connect(self.path)
            except (FileNotFoundError, ConnectionRefusedError):
                raise BridgeNotRunning(self.path) from None
            sock.sendall(protocol.dumps_line(req))
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = sock.recv(65536)
                if not chunk:
                    raise BridgeError("bridge closed the connection without an answer")
                buf += chunk
                if len(buf) > MAX_RESPONSE:
                    raise BridgeError("bridge answer too long")
            return protocol.loads_line(buf, limit=MAX_RESPONSE)
        except BridgeError:
            raise
        except socket.timeout:
            raise BridgeError(f"bridge did not answer within {timeout:.1f} s") from None
        except protocol.ProtocolError as e:
            raise BridgeError(f"bridge sent an unreadable answer: {e}") from None
        except OSError as e:  # PermissionError, ConnectionResetError, BrokenPipeError, ...
            raise BridgeError(f"cannot talk to the bridge at {self.path}: {type(e).__name__}: {e}") from None
        finally:
            if sock is not None:
                sock.close()
