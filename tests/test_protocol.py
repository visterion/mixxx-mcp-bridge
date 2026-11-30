"""Tests for the SysEx state format and the bridge socket protocol."""

import os
import unittest
from unittest import mock

from src import protocol as p


def sx(payload: str) -> list[int]:
    return [0xF0, 0x7D] + list(payload.encode("ascii")) + [0xF7]


class SysexTest(unittest.TestCase):
    def test_state_roundtrip_full_precision(self):
        msg = p.encode_sysex(p.format_state("[Channel1]", "bpm", 92.66666666666667))
        self.assertEqual(msg[:2], [0xF0, 0x7D])
        self.assertEqual(msg[-1], 0xF7)
        self.assertEqual(p.decode_sysex(msg), [p.StateUpdate("[Channel1]", "bpm", 92.66666666666667)])

    def test_js_number_spellings(self):
        for text, value in [("1", 1.0), ("0", 0.0), ("-0.989", -0.989), ("1e-7", 1e-7),
                            ("39.192", 39.192), ("-1", -1.0)]:
            self.assertEqual(p.decode_sysex(sx(f"S|[Master]|crossfader|{text}")),
                             [p.StateUpdate("[Master]", "crossfader", value)])

    def test_nested_group_names(self):
        self.assertEqual(
            p.decode_sysex(sx("S|[EqualizerRack1_[Channel1]_Effect1]|parameter1|1")),
            [p.StateUpdate("[EqualizerRack1_[Channel1]_Effect1]", "parameter1", 1.0)],
        )

    def test_group_names_with_spaces(self):
        self.assertEqual(p.decode_sysex(sx("S|[Mixer Profile]|xFaderReverse|1")),
                         [p.StateUpdate("[Mixer Profile]", "xFaderReverse", 1.0)])

    def test_batch_of_records(self):
        payload = p.join_records([
            p.format_state("[Channel1]", "play", 1),
            p.format_state("[Channel2]", "volume", 0.5),
        ])
        self.assertEqual(p.decode_sysex(p.encode_sysex(payload)), [
            p.StateUpdate("[Channel1]", "play", 1.0),
            p.StateUpdate("[Channel2]", "volume", 0.5),
        ])

    def test_hello_and_bye(self):
        self.assertEqual(p.decode_sysex(sx("H|mixxx-mcp|1")), [p.Hello("mixxx-mcp", 1)])
        self.assertEqual(p.decode_sysex(sx("B")), [p.Bye()])
        self.assertEqual(p.decode_sysex(p.encode_sysex(p.format_hello())),
                         [p.Hello("mixxx-mcp", p.PROTOCOL_VERSION)])

    def test_heartbeat(self):
        self.assertEqual(p.format_heartbeat(7), "K|7")
        self.assertEqual(p.decode_sysex(p.encode_sysex(p.format_heartbeat(7))), [p.Heartbeat(7)])
        self.assertEqual(p.decode_sysex(sx("K|1;S|[Channel1]|play|1")),
                         [p.Heartbeat(1), p.StateUpdate("[Channel1]", "play", 1.0)])
        for bad in ("K", "K|", "K|-1", "K|1.5", "K|x", "K|1|2"):
            self.assertEqual(p.decode_sysex(sx(bad)), [], bad)
        self.assertLess(p.HEARTBEAT_INTERVAL * 2, p.HEARTBEAT_TIMEOUT)

    def test_max_length(self):
        rec = "S|[Channel1]|play|1"
        n = (p.MAX_PAYLOAD + 1) // (len(rec) + 1)
        payload = ";".join([rec] * n)
        payload += ";" * (p.MAX_PAYLOAD - len(payload))  # empty records are skipped
        self.assertEqual(len(payload), p.MAX_PAYLOAD)
        msg = p.encode_sysex(payload)
        self.assertEqual(len(msg), p.MAX_PAYLOAD + 3)
        self.assertEqual(len(p.decode_sysex(msg)), n)
        with self.assertRaises(ValueError):
            p.encode_sysex(payload + ";")
        self.assertEqual(p.decode_sysex(sx(payload + ";")), [])  # one byte too long: dropped whole

    def test_encode_rejects_non_ascii_and_control_chars(self):
        for bad in ["S|[Channel1]|bpm|1\n", "S|[Channel1]|bpm|ä1", ""]:
            with self.assertRaises(ValueError):
                p.encode_sysex(bad)

    def test_malformed_frames_are_ignored(self):
        good = sx("S|[Channel1]|play|1")
        for bad in [
            [],
            good[1:],                      # no F0
            good[:-1],                     # no F7
            [0xF0, 0x7E] + good[2:],       # other manufacturer id
            [0xF0, 0x7D, 0xF7],            # empty payload
            good[:5] + [0x80] + good[5:],  # data byte >= 0x80
            [0xB0, 1, 2],                  # not sysex at all
        ]:
            self.assertEqual(p.decode_sysex(bad), [], bad)

    def test_malformed_records_are_skipped_individually(self):
        payload = ";".join([
            "S|[Channel1]|play|1",
            "S|[Channel1]|play",           # too few fields
            "S|Channel1|play|1",           # group without brackets
            "S|[Channel1]|pl ay|1",        # bad key
            "S|[Channel1]|bpm|NaN",        # non-finite
            "S|[Channel1]|bpm|Infinity",
            "S|[Channel1]|bpm|true",
            "S|[Channel1]|bpm|1|2",        # too many fields
            "Q|whatever",                  # unknown record type
            "H|mixxx-mcp|x",               # bad version
            "",
            "S|[Channel2]|play|0",
        ])
        self.assertEqual(p.decode_sysex(sx(payload)), [
            p.StateUpdate("[Channel1]", "play", 1.0),
            p.StateUpdate("[Channel2]", "play", 0.0),
        ])

    def test_accepts_tuple_and_bytes_input(self):
        self.assertEqual(len(p.decode_sysex(bytes(sx("S|[Channel1]|play|1")))), 1)
        self.assertEqual(len(p.decode_sysex(tuple(sx("S|[Channel1]|play|1")))), 1)


class SocketProtocolTest(unittest.TestCase):
    def test_line_roundtrip(self):
        line = p.dumps_line({"op": "ping"})
        self.assertTrue(line.endswith(b"\n"))
        self.assertEqual(line.count(b"\n"), 1)
        self.assertEqual(p.loads_line(line), {"op": "ping"})

    def test_bad_lines(self):
        for bad in [b"not json\n", b"[1,2]\n", b"\n", b"\xff\n"]:
            with self.assertRaises(p.ProtocolError):
                p.loads_line(bad)
        with self.assertRaises(p.ProtocolError):
            p.loads_line(b"{" + b" " * p.MAX_LINE + b"}")
        deep = b"[" * 30000 + b"]" * 30000 + b"\n"   # under MAX_LINE, but too deep for json
        self.assertLess(len(deep), p.MAX_LINE)
        with self.assertRaises(p.ProtocolError) as cm:
            p.loads_line(deep)
        self.assertIn("nested too deeply", str(cm.exception))

    def test_validate_send_cc(self):
        ok = p.validate_request({"op": "send_cc", "messages": [[0xB0, 0, 127], [0xB5, 95, 127]]})
        self.assertEqual(ok["messages"], [(0xB0, 0, 127), (0xB5, 95, 127)])
        for bad in [
            {"op": "send_cc"},
            {"op": "send_cc", "messages": []},
            {"op": "send_cc", "messages": [[0x90, 0, 1]]},     # note-on: not a CC
            {"op": "send_cc", "messages": [[0xB0, 128, 1]]},
            {"op": "send_cc", "messages": [[0xB0, 1, -1]]},
            {"op": "send_cc", "messages": [[0xB0, 1]]},
            {"op": "send_cc", "messages": [[0xB0, 1, 1.5]]},
            {"op": "send_cc", "messages": [[0xB0, 1, True]]},
            {"op": "send_cc", "messages": [[0xB0, 0, 0]] * (p.MAX_MESSAGES + 1)},
            {"op": "nope"},
            {},
        ]:
            with self.assertRaises(p.ProtocolError, msg=bad):
                p.validate_request(bad)

    def test_validate_wait_for(self):
        r = p.validate_request({"op": "wait_for", "group": "[Channel1]", "key": "play", "equals": 1})
        self.assertEqual(r["timeout"], p.DEFAULT_WAIT_TIMEOUT)
        self.assertEqual(r["tolerance"], 0.0)
        with self.assertRaises(p.ProtocolError):
            p.validate_request({"op": "wait_for", "group": "[Channel1]", "key": "play", "timeout": 999})
        with self.assertRaises(p.ProtocolError):
            p.validate_request({"op": "wait_for", "key": "play"})

    def test_validate_get_state(self):
        self.assertEqual(p.validate_request({"op": "get_state"})["groups"], None)
        self.assertEqual(p.validate_request({"op": "get_state", "groups": ["[Master]"]})["groups"], ["[Master]"])
        with self.assertRaises(p.ProtocolError):
            p.validate_request({"op": "get_state", "groups": "[Master]"})

    def test_default_socket_path(self):
        self.assertTrue(p.default_socket_path().endswith("/mixxx-mcp-bridge.sock"))

    def _env(self, **kw):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in (p.SOCKET_ENV, "XDG_RUNTIME_DIR"):
            os.environ.pop(name, None)
        os.environ.update(kw)

    def test_socket_env_override_comes_first(self):
        self._env(**{p.SOCKET_ENV: "/tmp/custom.sock", "XDG_RUNTIME_DIR": "/run/user/4711"})
        self.assertEqual(p.default_socket_path(), "/tmp/custom.sock")

    def test_socket_path_prefers_xdg_runtime_dir(self):
        self._env(XDG_RUNTIME_DIR="/run/user/4711")
        self.assertEqual(p.default_socket_path(), "/run/user/4711/mixxx-mcp-bridge.sock")

    def test_socket_path_falls_back_to_run_user_uid(self):
        self._env()
        self.assertEqual(p.default_socket_path(), f"/run/user/{os.getuid()}/mixxx-mcp-bridge.sock")

    def test_empty_xdg_runtime_dir_counts_as_unset(self):
        self._env(XDG_RUNTIME_DIR="")
        self.assertEqual(p.default_socket_path(), f"/run/user/{os.getuid()}/mixxx-mcp-bridge.sock")


if __name__ == "__main__":
    unittest.main()
