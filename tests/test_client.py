"""BridgeClient maps every way a request can fail to BridgeError (so tools return {"ok": false})."""

import unittest
from unittest import mock

from src import client
from src.client import BridgeClient, BridgeError, BridgeNotRunning
from src.ops import MixxxOps


class FakeSocket:
    """Stands in for socket.socket; each test sets what fails (class attributes)."""
    connect_exc = None
    send_exc = None
    recv_result = b'{"ok":true}\n'  # bytes, or an exception instance to raise
    instances = []

    def __init__(self, *args):
        self.closed = False
        type(self).instances.append(self)

    def settimeout(self, t):
        pass

    def connect(self, path):
        if self.connect_exc:
            raise self.connect_exc

    def sendall(self, data):
        if self.send_exc:
            raise self.send_exc

    def recv(self, n):
        if isinstance(self.recv_result, BaseException):
            raise self.recv_result
        return self.recv_result

    def close(self):
        self.closed = True


def fake(**attrs):
    cls = type("Sock", (FakeSocket,), {"instances": [], **attrs})
    return mock.patch.object(client.socket, "socket", cls), cls


class ClientErrorMappingTest(unittest.TestCase):
    def request(self, **attrs):
        patch, cls = fake(**attrs)
        with patch:
            try:
                return BridgeClient("/x/b.sock").request({"op": "ping"}), cls
            except BridgeError as e:
                return e, cls

    def test_baseline_answer(self):
        r, cls = self.request()
        self.assertEqual(r, {"ok": True})
        self.assertTrue(cls.instances[0].closed)

    def test_missing_or_refused_socket_is_not_running(self):
        for exc in (FileNotFoundError(2, "no such file"), ConnectionRefusedError(111, "refused")):
            e, _ = self.request(connect_exc=exc)
            self.assertIsInstance(e, BridgeNotRunning, exc)
            self.assertIn("systemctl --user start mixxx-mcp-bridge", str(e))

    def test_other_oserrors_become_bridge_errors(self):
        cases = [
            dict(connect_exc=PermissionError(13, "Permission denied")),
            dict(send_exc=BrokenPipeError(32, "Broken pipe")),
            dict(recv_result=ConnectionResetError(104, "Connection reset by peer")),
            dict(connect_exc=OSError(24, "Too many open files")),
        ]
        for attrs in cases:
            e, cls = self.request(**attrs)
            self.assertIsInstance(e, BridgeError, attrs)
            self.assertNotIsInstance(e, BridgeNotRunning, attrs)
            self.assertIn("cannot talk to the bridge", str(e))
            self.assertTrue(cls.instances[0].closed, "socket closed on failure")

    def test_timeout_keeps_its_message(self):
        e, _ = self.request(recv_result=TimeoutError("timed out"))
        self.assertIsInstance(e, BridgeError)
        self.assertIn("did not answer within", str(e))

    def test_protocol_errors_become_bridge_errors(self):
        for answer in (b"this is not json\n", b"[1,2]\n", b"\xff\xfe\n"):
            e, _ = self.request(recv_result=answer)
            self.assertIsInstance(e, BridgeError, answer)
            self.assertIn("unreadable answer", str(e))

    def test_closed_without_answer_and_oversized_answer(self):
        e, _ = self.request(recv_result=b"")
        self.assertIn("without an answer", str(e))
        e, _ = self.request(recv_result=b"x" * (client.MAX_RESPONSE + 1))
        self.assertIn("too long", str(e))

    def test_socket_creation_failure_is_a_bridge_error(self):
        with mock.patch.object(client.socket, "socket", side_effect=OSError(24, "Too many open files")):
            with self.assertRaises(BridgeError):
                BridgeClient("/x/b.sock").request({"op": "ping"})

    def test_tools_return_the_ok_false_shape(self):
        for attrs in (dict(connect_exc=PermissionError(13, "Permission denied")),
                      dict(recv_result=ConnectionResetError(104, "reset")),
                      dict(recv_result=b"garbage\n")):
            patch, _ = fake(**attrs)
            with patch:
                ops = MixxxOps(BridgeClient("/x/b.sock"))
                for call in (lambda: ops.play(1), lambda: ops.get_deck_state(1), ops.bridge_status):
                    r = call()
                    self.assertFalse(r["ok"], attrs)
                    self.assertIn("error", r)


if __name__ == "__main__":
    unittest.main()
