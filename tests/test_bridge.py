"""Tests for the state cache and the bridge (fake MIDI backend, real Unix socket)."""

import os
import shutil
import socket
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock

from src import bridge as bridge_mod
from src import protocol
from src.bridge import Bridge, BridgeAlreadyRunning, PortInUse, RtMidiBackend, parse_alsa_port_names
from src.client import BridgeClient, BridgeNotRunning
from src.protocol import Bye, Heartbeat, Hello, StateUpdate
from src.state import StateCache
from tests.fakes import FakeMidiBackend, FakeMixxx

# /proc/asound/seq/clients as seen with Mixxx 2.5.6.
ALSA_SAMPLE = """Client info
  cur  clients : 3
Client   0 : "System" [Kernel]
  Port   0 : "Timer" (Rwe-)
  Port   1 : "Announce" (R-e-)
Client 128 : "RtMidiOut Client" [User UMP-MIDI1.0]
  Port   0 : "mixxx-mcp" (R-e-)
    Connected To: 131:1
Client 129 : "RtMidiIn Client" [User UMP-MIDI1.0]
  Port   0 : "mixxx-mcp" (-We-)
Client 131 : "Client-131" [User]
  Port   1 : "port-1" (-We-)
"""


class StateCacheTest(unittest.TestCase):
    def test_updates_with_timestamps(self):
        c = StateCache(clock=lambda: 100.0)
        self.assertFalse(c.connected)
        self.assertEqual(c.apply([StateUpdate("[Channel1]", "bpm", 124.5)]), 1)
        self.assertFalse(c.connected)  # feedback alone: no hello since this cache started
        c.apply([Hello("mixxx-mcp", 1), StateUpdate("[Channel1]", "bpm", 124.5)])
        self.assertTrue(c.connected)
        self.assertEqual(c.get("[Channel1]", "bpm"), (124.5, 100.0))
        self.assertEqual(c.last_rx, 100.0)
        self.assertEqual(c.snapshot(), {"[Channel1]": {"bpm": {"value": 124.5, "ts": 100.0}}})
        self.assertEqual(c.snapshot(["[Master]"]), {})

    def test_hello_resets_and_bye_disconnects(self):
        c = StateCache()
        c.apply([StateUpdate("[Channel1]", "play", 1.0)])
        c.apply([Hello("mixxx-mcp", 1), StateUpdate("[Channel2]", "play", 0.0)])
        self.assertIsNone(c.get("[Channel1]", "play"))
        self.assertIsNotNone(c.get("[Channel2]", "play"))
        self.assertEqual(c.hello["controller"], "mixxx-mcp")
        c.apply([Bye()])
        self.assertFalse(c.connected)

    def test_empty_apply_changes_nothing(self):
        c = StateCache()
        c.apply([])
        self.assertFalse(c.connected)
        self.assertIsNone(c.last_rx)

    def test_wait_for_wakes_on_update(self):
        c = StateCache()
        threading.Timer(0.05, lambda: c.apply([StateUpdate("[Master]", "crossfader", 0.5)])).start()
        t0 = time.monotonic()
        self.assertEqual(c.wait_for("[Master]", "crossfader", equals=0.5, timeout=2)[:2], (True, 0.5))
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_wait_for_times_out_with_latest_value(self):
        c = StateCache()
        c.apply([StateUpdate("[Master]", "crossfader", 0.1)])
        matched, value, _ = c.wait_for("[Master]", "crossfader", equals=0.5, timeout=0.05)
        self.assertEqual((matched, value), (False, 0.1))
        matched, value, ts = c.wait_for("[Master]", "crossfader", equals=0.5, tolerance=0.5, timeout=0)
        self.assertTrue(matched)
        self.assertFalse(c.wait_for("[Master]", "crossfader", after=ts, timeout=0)[0])


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class HeartbeatTimeoutTest(unittest.TestCase):
    def test_no_feedback_for_longer_than_the_timeout_disconnects(self):
        clock = Clock()
        mono = Clock(50.0)
        c = StateCache(clock=clock, monotonic=mono)
        self.assertEqual(c.disconnect_reason(), protocol.NOT_CONNECTED_MSG)
        c.apply([Hello("mixxx-mcp", 1)])
        self.assertTrue(c.connected)
        mono.t += protocol.HEARTBEAT_TIMEOUT  # exactly the timeout: still connected
        self.assertTrue(c.connected)
        self.assertIsNone(c.disconnect_reason())
        mono.t += 0.5
        self.assertFalse(c.connected)
        self.assertIn("no feedback for 6.5 s", c.disconnect_reason())
        c.apply([Heartbeat(4)])  # a heartbeat alone reconnects
        self.assertTrue(c.connected)
        self.assertEqual(c.heartbeat, {"seq": 4, "ts": clock.t})

    def test_staleness_ignores_wall_clock_jumps(self):
        clock, mono = Clock(), Clock(50.0)
        c = StateCache(clock=clock, monotonic=mono)
        c.apply([Hello("mixxx-mcp", 1)])
        clock.t += 3600  # NTP step forward: still connected
        self.assertTrue(c.connected)
        clock.t -= 7200  # and backwards
        self.assertTrue(c.connected)
        mono.t += protocol.HEARTBEAT_TIMEOUT + 1  # real silence disconnects
        self.assertFalse(c.connected)
        self.assertEqual(c.last_rx, 1000.0)  # value/last_rx timestamps stay Unix time

    def test_feedback_without_hello_since_start_is_not_connected(self):
        # Bridge restarted under a running Mixxx: heartbeats and state may still
        # arrive (same ALSA client id), but commands cannot reach Mixxx
        # (documentation/arc42/08-concepts.md).
        c = StateCache()
        for seq in range(1, 5):
            c.apply([Heartbeat(seq), StateUpdate("[Channel1]", "play", 1.0)])
        self.assertFalse(c.connected)
        self.assertEqual(c.disconnect_reason(), protocol.NO_HELLO_MSG)
        self.assertIn("restart Mixxx after the bridge", c.disconnect_reason())
        self.assertEqual(c.get("[Channel1]", "play")[0], 1.0)  # values are still cached
        c.apply([Hello("mixxx-mcp", 1)])
        self.assertTrue(c.connected)

    def test_heartbeats_keep_the_controller_connected_without_state_changes(self):
        clock = Clock()
        c = StateCache(clock=clock, monotonic=clock)
        c.apply([Hello("mixxx-mcp", 1), StateUpdate("[Channel1]", "play", 0.0)])
        for seq in range(1, 20):
            clock.t += protocol.HEARTBEAT_INTERVAL
            c.apply([Heartbeat(seq)])
            self.assertTrue(c.connected)
        # values keep their own (old) timestamps; heartbeats do not touch them
        self.assertEqual(c.get("[Channel1]", "play"), (0.0, 1000.0))

    def test_bye_reason(self):
        c = StateCache()
        c.apply([Hello("mixxx-mcp", 1)])
        c.apply([Bye()])
        self.assertFalse(c.connected)
        self.assertEqual(c.disconnect_reason(), protocol.BYE_MSG)

    def test_bridge_refuses_commands_after_heartbeat_timeout(self):
        clock = Clock()
        backend = FakeMidiBackend()
        tmp = tempfile.mkdtemp(prefix="mmb-")
        self.addCleanup(shutil.rmtree, tmp, True)
        b = Bridge(os.path.join(tmp, "b.sock"), backend, clock=clock, monotonic=clock)
        backend.open("x", b._on_midi)
        backend.inject_payload("H|mixxx-mcp|1;K|1")
        ping = b.handle({"op": "ping"})
        self.assertTrue(ping["connected"])
        self.assertEqual(ping["heartbeat"], {"seq": 1, "ts": clock.t})
        self.assertIsNone(ping["disconnect_reason"])
        self.assertTrue(b.handle({"op": "send_cc", "messages": [[0xB0, 0, 127]]})["ok"])
        clock.t += 10
        r = b.handle({"op": "send_cc", "messages": [[0xB0, 0, 0]]})
        self.assertEqual((r["ok"], r["code"], r["connected"]), (False, protocol.CODE_NOT_CONNECTED, False))
        self.assertIn("no feedback for 10.0 s", r["error"])
        self.assertEqual(r["disconnect_reason"], r["error"])
        self.assertEqual(backend.sent, [[0xB0, 0, 127]])
        backend.inject_payload("K|6")
        self.assertTrue(b.handle({"op": "send_cc", "messages": [[0xB0, 0, 0]]})["ok"])

    def test_bridge_refuses_commands_on_feedback_without_hello(self):
        backend = FakeMidiBackend()
        tmp = tempfile.mkdtemp(prefix="mmb-")
        self.addCleanup(shutil.rmtree, tmp, True)
        b = Bridge(os.path.join(tmp, "b.sock"), backend)
        backend.open("x", b._on_midi)
        with self.assertLogs("mixxx-mcp.bridge", "WARNING") as logs:
            backend.inject_payload("K|41;S|[Channel1]|play|0")
            backend.inject_payload("K|42")  # logged once, not per heartbeat
        self.assertEqual(len(logs.records), 1)
        r = b.handle({"op": "send_cc", "messages": [[0xB0, 1, 127]]})
        self.assertEqual((r["ok"], r["code"], r["error"]),
                         (False, protocol.CODE_NOT_CONNECTED, protocol.NO_HELLO_MSG))
        self.assertFalse(b.handle({"op": "ping"})["connected"])
        self.assertEqual(backend.sent, [])
        backend.inject_payload("H|mixxx-mcp|1")
        self.assertTrue(b.handle({"op": "send_cc", "messages": [[0xB0, 1, 127]]})["ok"])


class BridgeTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mmb-")
        self.sock = os.path.join(self.tmp, "run", "bridge.sock")
        self.backend = FakeMidiBackend()
        self.bridge = Bridge(self.sock, self.backend, port_name="mixxx-mcp-test")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def start(self):
        self.bridge.start()
        self.addCleanup(self.bridge.stop)
        return BridgeClient(self.sock, timeout=3)


class BridgeFeedbackTest(BridgeTestBase):
    def test_sysex_updates_cache_and_ignores_garbage(self):
        self.start()
        self.backend.inject([0xB0, 1, 42])                           # stray CC
        self.backend.inject([0xF0, 0x7E, 0x41, 0xF7])                # other vendor
        self.backend.inject([0xF0, 0x7D, 0x80, 0xF7])                # bad byte
        self.assertFalse(self.bridge.cache.connected)
        self.backend.inject_payload("H|mixxx-mcp|1;S|[Channel1]|bpm|92.66666666666667")
        self.assertTrue(self.bridge.cache.connected)
        self.assertEqual(self.bridge.cache.get("[Channel1]", "bpm")[0], 92.66666666666667)

    def test_send_cc_refused_until_feedback(self):
        self.start()
        r = self.bridge.handle({"op": "send_cc", "messages": [[0xB0, 0, 127]]})
        self.assertFalse(r["ok"])
        self.assertEqual(r["code"], protocol.CODE_NOT_CONNECTED)
        self.assertEqual(r["error"], protocol.NOT_CONNECTED_MSG)
        self.assertEqual(self.backend.sent, [])
        self.backend.inject_payload("H|mixxx-mcp|1")
        r = self.bridge.handle({"op": "send_cc", "messages": [[0xB0, 0, 127], [0xB0, 20, 64]]})
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.backend.sent, [[0xB0, 0, 127], [0xB0, 20, 64]])

    def test_bad_request(self):
        r = self.bridge.handle({"op": "send_cc", "messages": [[0x90, 1, 1]]})
        self.assertEqual((r["ok"], r["code"]), (False, protocol.CODE_BAD_REQUEST))

    def test_backend_error_is_reported_not_raised(self):
        self.start()
        self.backend.inject_payload("H|mixxx-mcp|1")
        self.backend.on_send = mock.Mock(side_effect=OSError("ALSA gone"))
        with self.assertLogs("mixxx-mcp.bridge", "ERROR"):
            r = self.bridge.handle({"op": "send_cc", "messages": [[0xB0, 0, 127]]})
        self.assertEqual((r["ok"], r["code"]), (False, protocol.CODE_INTERNAL))
        self.assertIn("ALSA gone", r["error"])


class BridgeSocketTest(BridgeTestBase):
    def test_round_trip_over_real_socket(self):
        client = self.start()
        mixxx = FakeMixxx(self.backend)
        ping = client.request({"op": "ping"})
        self.assertTrue(ping["ok"])
        self.assertFalse(ping["connected"])
        self.assertEqual(ping["port"], "mixxx-mcp-test")
        mixxx.boot()
        r = client.request({"op": "send_cc", "messages": [[0xB0, 0, 127]]})
        self.assertTrue(r["ok"], r)
        w = client.request({"op": "wait_for", "group": "[Channel1]", "key": "play", "equals": 1, "timeout": 1})
        self.assertTrue(w["matched"], w)
        st = client.request({"op": "get_state", "groups": ["[Channel1]"]})
        self.assertEqual(st["state"]["[Channel1]"]["play"]["value"], 1.0)
        self.assertEqual(list(st["state"]), ["[Channel1]"])

    def test_multiple_requests_per_connection_and_bad_json(self):
        self.start()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2)
        s.connect(self.sock)
        f = s.makefile("rwb")
        f.write(b"garbage\n" + protocol.dumps_line({"op": "ping"}))
        f.flush()
        first = protocol.loads_line(f.readline())
        second = protocol.loads_line(f.readline())
        s.close()
        self.assertEqual((first["ok"], first["code"]), (False, protocol.CODE_BAD_REQUEST))
        self.assertTrue(second["ok"])

    def test_deeply_nested_line_gets_an_error_reply(self):
        self.start()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3)
        s.connect(self.sock)
        f = s.makefile("rwb")
        f.write(b"[" * 30000 + b"]" * 30000 + b"\n" + protocol.dumps_line({"op": "ping"}))
        f.flush()
        err = protocol.loads_line(f.readline())
        ok = protocol.loads_line(f.readline())
        s.close()
        self.assertEqual((err["ok"], err["code"]), (False, protocol.CODE_BAD_REQUEST))
        self.assertTrue(ok["ok"])

    def test_idle_connection_is_closed(self):
        self.bridge.idle_timeout = 0.2
        client = self.start()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3)
        s.connect(self.sock)
        t0 = time.monotonic()
        self.assertEqual(s.recv(10), b"", "server should close the idle connection")
        self.assertLess(time.monotonic() - t0, 2.0)
        s.close()
        self.assertTrue(client.request({"op": "ping"})["ok"])

    def test_socket_is_private(self):
        self.start()
        mode = stat.S_IMODE(os.stat(self.sock).st_mode)
        self.assertEqual(mode, 0o600)
        self.assertTrue(stat.S_ISSOCK(os.stat(self.sock).st_mode))

    def test_client_reports_bridge_not_running(self):
        with self.assertRaises(BridgeNotRunning) as cm:
            BridgeClient(self.sock).request({"op": "ping"})
        self.assertIn("bridge not running", str(cm.exception))

    def test_stop_removes_socket_and_closes_midi(self):
        self.bridge.start()
        self.bridge.stop()
        self.assertFalse(os.path.exists(self.sock))
        self.assertTrue(self.backend.closed)


class SingleInstanceTest(BridgeTestBase):
    def test_second_bridge_refuses_and_first_keeps_working(self):
        client = self.start()
        second_backend = FakeMidiBackend()
        second = Bridge(self.sock, second_backend, port_name="mixxx-mcp-test")
        with self.assertRaises(BridgeAlreadyRunning):
            second.start()
        self.assertIsNone(second_backend.port_name, "second bridge must not open MIDI ports")
        self.assertTrue(client.request({"op": "ping"})["ok"])
        self.assertTrue(os.path.exists(self.sock))

    def test_live_socket_without_lock_is_respected(self):
        # A live listener on the path (e.g. lock file deleted by hand) also blocks start.
        os.makedirs(os.path.dirname(self.sock))
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.sock)
        srv.listen(1)
        self.addCleanup(srv.close)
        with self.assertRaises(BridgeAlreadyRunning):
            self.bridge.start()
        self.assertIsNone(self.backend.port_name)
        self.assertTrue(os.path.exists(self.sock))

    def test_stale_socket_is_cleaned(self):
        os.makedirs(os.path.dirname(self.sock))
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(self.sock)
        dead.close()  # file stays, nobody listens
        client = self.start()
        self.assertTrue(client.request({"op": "ping"})["ok"])

    def test_restart_after_stop(self):
        self.bridge.start()
        self.bridge.stop()
        again = Bridge(self.sock, FakeMidiBackend(), port_name="mixxx-mcp-test")
        again.start()
        self.addCleanup(again.stop)
        self.assertTrue(BridgeClient(self.sock).request({"op": "ping"})["ok"])

    def test_port_name_already_in_alsa_is_refused(self):
        self.assertEqual(parse_alsa_port_names(ALSA_SAMPLE), {"Timer", "Announce", "mixxx-mcp", "port-1"})
        with mock.patch.object(bridge_mod, "existing_alsa_port_names", return_value={"mixxx-mcp"}):
            with self.assertRaises(PortInUse):
                RtMidiBackend().open("mixxx-mcp", lambda m: None)

    def test_port_in_use_releases_lock(self):
        backend = mock.Mock()
        backend.open.side_effect = PortInUse("taken")
        b = Bridge(self.sock, backend)
        with self.assertRaises(PortInUse):
            b.start()
        self.assertFalse(os.path.exists(self.sock))
        # Lock released: a fresh bridge can start.
        client = self.start()
        self.assertTrue(client.request({"op": "ping"})["ok"])

    def test_main_exits_3_when_already_running(self):
        self.start()
        with mock.patch.object(bridge_mod, "RtMidiBackend", FakeMidiBackend):
            self.assertEqual(bridge_mod.main(["--socket", self.sock, "--log-level", "CRITICAL"]),
                             bridge_mod.EXIT_ALREADY_RUNNING)


def _alsa_available():
    if not os.path.exists("/dev/snd/seq"):
        return False
    try:
        import rtmidi
        rtmidi.MidiOut().get_ports()
        return True
    except Exception:  # noqa: BLE001
        return False


@unittest.skipUnless(_alsa_available(), "ALSA sequencer / python-rtmidi not available")
class RealAlsaIntegrationTest(unittest.TestCase):
    """Real virtual ports, named mixxx-mcp-test-<pid> so they never look like the live pair."""

    def setUp(self):
        import rtmidi
        self.rtmidi = rtmidi
        self.tmp = tempfile.mkdtemp(prefix="mmb-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.name = f"mixxx-mcp-test-{os.getpid()}"
        self.sock = os.path.join(self.tmp, "bridge.sock")
        self.bridge = Bridge(self.sock, RtMidiBackend(), port_name=self.name)
        self.bridge.start()
        self.addCleanup(self.bridge.stop)

    def _open(self, cls):
        port = cls()
        for i, n in enumerate(port.get_ports()):
            if f":{self.name} " in n:
                port.open_port(i)
                self.addCleanup(port.close_port)
                return port
        self.fail(f"port {self.name} not visible in {port.get_ports()}")

    def test_sysex_in_and_cc_out(self):
        to_bridge = self._open(self.rtmidi.MidiOut)
        from_bridge = self._open(self.rtmidi.MidiIn)
        received = []
        from_bridge.set_callback(lambda ev, _=None: received.append(ev[0]))
        payload = protocol.join_records([protocol.format_hello()] +
                                        [protocol.format_state("[Channel1]", "bpm", 92.66666666666667)] * 25)
        to_bridge.send_message(protocol.encode_sysex(payload))
        client = BridgeClient(self.sock)
        w = client.request({"op": "wait_for", "group": "[Channel1]", "key": "bpm", "timeout": 3})
        self.assertTrue(w["matched"], w)
        self.assertEqual(w["value"], 92.66666666666667)
        self.assertTrue(client.request({"op": "send_cc", "messages": [[0xB1, 20, 100], [0xB1, 21, 7]]})["ok"])
        deadline = time.monotonic() + 3
        while len(received) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(received, [[0xB1, 20, 100], [0xB1, 21, 7]])

    def test_second_port_pair_with_same_name_is_refused(self):
        with self.assertRaises(PortInUse):
            RtMidiBackend().open(self.name, lambda m: None)


if __name__ == "__main__":
    unittest.main()
