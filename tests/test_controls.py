"""Tests for the single CC map (Python -> Mixxx commands)."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

from src import controls
from src.controls import (
    BEAT_SIZES,
    CCDecoder,
    DECK_STATUS,
    GLOBAL_STATUS,
    HOTCUE_STATUS,
    U14_MAX_CODE,
    cc_map,
    encode,
    route_for,
)

REPO = Path(__file__).resolve().parent.parent


class CCMapShapeTest(unittest.TestCase):
    def test_no_duplicate_status_cc_pairs(self):
        pairs = [(r.status, r.cc) for r in cc_map()]
        dupes = {p for p in pairs if pairs.count(p) > 1}
        self.assertEqual(dupes, set())

    def test_no_duplicate_group_key_roles(self):
        keys = [(r.group, r.key, r.encoding) for r in cc_map()]
        self.assertEqual(len(keys), len(set(keys)))

    def test_all_values_are_7_bit(self):
        for r in cc_map():
            self.assertTrue(0xB0 <= r.status <= 0xBF, r)
            self.assertTrue(0 <= r.cc <= 127, r)

    def test_hotcues_live_on_their_own_channel(self):
        hot = [r for r in cc_map() if r.key.startswith("hotcue_")]
        self.assertEqual(len(hot), 4 * 8 * 3)  # 4 decks, 8 slots, set/goto/clear
        self.assertEqual({r.status for r in hot}, {HOTCUE_STATUS})
        others = [r for r in cc_map() if r.status == HOTCUE_STATUS and not r.key.startswith("hotcue_")]
        self.assertEqual(others, [])

    def test_each_deck_has_its_own_status_byte(self):
        for deck in range(1, 5):
            rows = [r for r in cc_map() if r.group == f"[Channel{deck}]" and not r.key.startswith("hotcue_")]
            self.assertTrue(rows)
            self.assertEqual({r.status for r in rows}, {DECK_STATUS[deck]})
        self.assertEqual(len(set(DECK_STATUS.values()) | {GLOBAL_STATUS, HOTCUE_STATUS}), 6)

    def test_u14_rows_come_in_msb_lsb_pairs(self):
        rows = cc_map()
        msb = {(r.status, r.group, r.key): r for r in rows if r.encoding == "u14_msb"}
        lsb = {(r.status, r.group, r.key): r for r in rows if r.encoding == "u14_lsb"}
        self.assertEqual(set(msb), set(lsb))
        for k, m in msb.items():
            self.assertEqual(lsb[k].cc, m.cc + 1)
            self.assertEqual((lsb[k].lo, lsb[k].hi), (m.lo, m.hi))
            self.assertLess(m.lo, m.hi)

    def test_only_known_encodings(self):
        self.assertEqual(
            {r.encoding for r in cc_map()},
            {"binary", "trigger", "u14_msb", "u14_lsb", "beats", "sbeats", "raw", "rel"},
        )

    def test_ranges_are_mixxx_own_control_ranges(self):
        # No extra safety caps: the full Mixxx range is encodable.
        self.assertAlmostEqual(route_for("[Master]", "gain").hi, 5.011872336272722)
        self.assertEqual(route_for("[Master]", "crossfader")[5:], (-1.0, 1.0))
        for deck in range(1, 5):
            g = f"[Channel{deck}]"
            self.assertEqual(route_for(g, "volume")[5:], (0.0, 1.0))
            self.assertAlmostEqual(route_for(g, "pregain").hi, 3.981071705534973)
            for band in ("filterLow", "filterMid", "filterHigh"):
                self.assertEqual(route_for(g, band)[5:], (0.0, 4.0))

    def test_tempo_is_written_via_bpm_and_rate_ratio_not_rate(self):
        keys = {r.key for r in cc_map() if r.group == "[Channel1]"}
        self.assertIn("bpm", keys)
        self.assertIn("rate_ratio", keys)
        self.assertNotIn("rate", keys)

    def test_old_colliding_layout_is_gone(self):
        # Upstream put hotcues 3-8 onto CC 50-85 of status 0xB0 (Channel3/4/Master).
        r = [x for x in cc_map() if x.status == 0xB0 and x.key.startswith("hotcue_")]
        self.assertEqual(r, [])

    def test_machine_readable_export_is_json(self):
        out = subprocess.run(
            [sys.executable, "-m", "src.controls", "--json"],
            cwd=REPO, capture_output=True, text=True, check=True,
        )
        data = json.loads(out.stdout)
        self.assertEqual(len(data["routes"]), len(cc_map()))
        self.assertEqual(data["beat_sizes"], list(BEAT_SIZES))
        self.assertEqual(data["u14_max_code"], U14_MAX_CODE)
        self.assertEqual(set(data["routes"][0]), {"status", "cc", "group", "key", "encoding", "lo", "hi"})


class EncodingTest(unittest.TestCase):
    def roundtrip(self, group, key, value):
        dec = CCDecoder()
        out = []
        for msg in encode(group, key, value):
            r = dec.feed(*msg)
            if r is not None:
                out.append(r)
        return out

    def test_binary(self):
        self.assertEqual(encode("[Channel2]", "play", 1), [(DECK_STATUS[2], route_for("[Channel2]", "play").cc, 127)])
        self.assertEqual(encode("[Channel2]", "play", 0)[0][2], 0)

    def test_trigger_always_sends_127(self):
        (msg,) = encode("[Channel3]", "beatjump_forward", 1)
        self.assertEqual(msg[2], 127)
        self.assertEqual(self.roundtrip("[Channel3]", "beatjump_forward", 1),
                         [("trigger", "[Channel3]", "beatjump_forward", 1.0)])

    def test_u14_sends_msb_then_lsb_and_decodes_exactly_at_key_points(self):
        msgs = encode("[Channel1]", "volume", 0.5)
        self.assertEqual(len(msgs), 2)
        r = route_for("[Channel1]", "volume")
        self.assertEqual([m[1] for m in msgs], [r.cc, r.cc + 1])
        for v in (0.0, 0.5, 1.0):
            ((kind, g, k, got),) = self.roundtrip("[Channel1]", "volume", v)
            self.assertEqual((kind, g, k), ("set", "[Channel1]", "volume"))
            self.assertEqual(got, v)
        for v in (-1.0, 0.0, 1.0):
            self.assertEqual(self.roundtrip("[Master]", "crossfader", v)[0][3], v)
        self.assertAlmostEqual(self.roundtrip("[Channel1]", "pregain", 1.0)[0][3], 1.0,
                               delta=controls.resolution("[Channel1]", "pregain") / 2)
        self.assertEqual(self.roundtrip("[Channel1]", "rate_ratio", 1.0)[0][3], 1.0)

    def test_u14_precision(self):
        # Documented resolution: (hi - lo) / 16382.
        for group, key, values, tol in [
            ("[Channel1]", "bpm", [92.66666, 124.0, 174.33], 0.01 + 1e-9),
            ("[Channel1]", "rate_ratio", [0.96, 1.0123, 1.08], 3.1e-5),
            ("[Master]", "crossfader", [-0.3333, 0.77], 6.2e-5),
            ("[Channel4]", "volume", [0.123, 0.999], 3.1e-5),
        ]:
            for v in values:
                got = self.roundtrip(group, key, v)[0][3]
                self.assertAlmostEqual(got, v, delta=tol, msg=(group, key, v))
        self.assertAlmostEqual(controls.resolution("[Channel1]", "bpm"), 0.02, places=9)

    def test_u14_clamps_out_of_range(self):
        self.assertAlmostEqual(self.roundtrip("[Master]", "gain", 9.0)[0][3], controls.MASTER_GAIN_MAX)
        self.assertAlmostEqual(self.roundtrip("[Channel1]", "pregain", 9.0)[0][3], controls.PREGAIN_MAX)
        self.assertEqual(self.roundtrip("[Channel1]", "volume", -1.0)[0][3], 0.0)

    def test_lsb_without_msb_is_ignored(self):
        r = route_for("[Channel1]", "volume")
        self.assertIsNone(CCDecoder().feed(r.status, r.cc + 1, 5))

    def test_fractional_beat_sizes(self):
        self.assertEqual(BEAT_SIZES[0], 1 / 32)
        self.assertEqual(BEAT_SIZES[-1], 64)
        self.assertIn(0.5, BEAT_SIZES)
        self.assertIn(0.25, BEAT_SIZES)
        for size in BEAT_SIZES:
            ((_, _, _, got),) = self.roundtrip("[Channel2]", "beatloop_size", size)
            self.assertEqual(got, size)
        with self.assertRaises(ValueError):
            encode("[Channel2]", "beatloop_size", 3)

    def test_signed_beatjump(self):
        r = route_for("[Channel4]", "beatjump")
        self.assertEqual((r.status, r.cc, r.encoding), (DECK_STATUS[4], 18, "sbeats"))
        for size in BEAT_SIZES:
            for signed in (size, -size):
                ((kind, g, k, got),) = self.roundtrip("[Channel4]", "beatjump", signed)
                self.assertEqual((kind, g, k, got), ("set", "[Channel4]", "beatjump", signed))
        self.assertEqual(encode("[Channel4]", "beatjump", -0.03125), [(DECK_STATUS[4], 18, 64)])
        self.assertEqual(encode("[Channel4]", "beatjump", 64), [(DECK_STATUS[4], 18, 11)])
        for bad in (0, 3, -3):
            with self.assertRaises(ValueError):
                encode("[Channel4]", "beatjump", bad)
        dec = CCDecoder()
        for value in (12, 63, 76, 127):  # neither a size index nor a negative one
            self.assertIsNone(dec.feed(r.status, r.cc, value))

    def test_rel_and_raw(self):
        self.assertEqual(self.roundtrip("[Playlist]", "SelectTrackKnob", -5)[0][3], -5.0)
        self.assertEqual(self.roundtrip("[Playlist]", "SelectTrackKnob", 63)[0][3], 63.0)
        with self.assertRaises(ValueError):
            encode("[Playlist]", "SelectTrackKnob", 64)
        self.assertEqual(self.roundtrip("[Library]", "sort_column", 11)[0][3], 11.0)
        with self.assertRaises(ValueError):
            encode("[Library]", "sort_column", 128)

    def test_unknown_control_raises(self):
        with self.assertRaises(KeyError):
            encode("[Channel1]", "no_such_key", 1)
        with self.assertRaises(KeyError):
            encode("[Channel5]", "play", 1)


if __name__ == "__main__":
    unittest.main()
