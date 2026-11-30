"""The controller script (mixxx-mcp.js + mixxx-mcp.midi.xml) against the Python side.

Runs mixxx-mcp.js in a real QJSEngine from the system libQt6Qml (the library
/usr/bin/mixxx links) via tests/js/qjs_runner, with fake `engine`/`midi`
objects (tests/js/fake_mixxx.js) and Mixxx's common-controller-scripts.js
loaded first, as Mixxx does. Every CC vector goes through its XML binding and
the wrapper Mixxx evaluates for <script-binding/>; the result must equal
src.controls.CCDecoder. Every SysEx frame the script sends is decoded with
src.protocol.

Skipped (with the reason) when the runner cannot be built: tests/js/build.sh
needs g++ and the Qt 6 QtCore/QtQml/QtNetwork headers.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from src import controller_xml, protocol
from src.controls import BRIDGE_GROUP, CCDecoder
from src.protocol import Bye, Heartbeat, Hello, StateUpdate

REPO = Path(__file__).resolve().parent.parent
JS_DIR = REPO / "tests" / "js"
RUNNER = JS_DIR / "build" / "qjs_runner"
COMMON_JS = Path("/usr/share/mixxx/controllers/common-controller-scripts.js")
SCRIPT = REPO / "mixxx-mcp.js"
XML = REPO / "mixxx-mcp.midi.xml"
PREFIX = "MixxxMCP"
HANDLER = "MixxxMCP.incomingCC"

DECKS = [f"[Channel{d}]" for d in range(1, 5)]
# What the tools read and confirm, plus what crossfade and load_track need.
REQUIRED_WATCH = {
    *[(g, k) for g in DECKS for k in (
        "play", "volume", "pregain", "bpm", "rate_ratio", "sync_enabled", "loop_enabled",
        "beatloop_size", "filterLow", "filterMid", "filterHigh",
        "track_loaded", "duration", "playposition", "file_bpm", "orientation")],
    ("[Master]", "crossfader"), ("[Master]", "gain"),
    *[(f"[EffectRack1_EffectUnit{u}]", "mix") for u in range(1, 5)],
    *[(f"[EffectRack1_EffectUnit{u}_Effect{e}]", "enabled") for u in range(1, 5) for e in range(1, 4)],
    ("[PreviewDeck1]", "track_loaded"),
}
THROTTLED = {"playposition"}

_build_error: str | None = None


def setUpModule():
    global _build_error
    proc = subprocess.run(["bash", str(JS_DIR / "build.sh"), str(RUNNER)], capture_output=True, text=True)
    if proc.returncode == 77:
        _build_error = proc.stderr.strip()
    elif proc.returncode != 0:
        raise RuntimeError(f"tests/js/build.sh failed:\n{proc.stdout}\n{proc.stderr}")


def payload_of(frame: list[int]) -> str:
    assert frame[0] == 0xF0 and frame[1] == 0x7D and frame[-1] == 0xF7, frame[:3]
    return bytes(frame[2:-1]).decode("ascii")


def records_of(frames: list[list[int]]) -> list:
    out = []
    for f in frames:
        recs = protocol.decode_sysex(f)
        # every record the script sends must survive the bridge's parser
        assert len(recs) == len(payload_of(f).split(";")), payload_of(f)
        out += recs
    return out


def state_of(frames) -> dict:
    return {(r.group, r.key): r.value for r in records_of(frames) if isinstance(r, StateUpdate)}


def cc_map_json() -> dict:
    out = subprocess.run([sys.executable, "-m", "src.controls", "--json"], cwd=REPO,
                         capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def xml_bindings() -> dict:
    root = ET.parse(XML).getroot()
    out = {}
    for c in root.iter("control"):
        status = int(c.findtext("status"), 0)
        midino = int(c.findtext("midino"), 0)
        assert (status, midino) not in out, (status, midino)
        assert c.find("options/script-binding") is not None
        out[(status, midino)] = {"key": c.findtext("key"), "group": c.findtext("group")}
    return out


def build_vectors(routes: list[dict]) -> list[list[int]]:
    """CC messages covering every route and the edge cases of every encoding."""
    vecs = []
    # LSB before any MSB first: must be ignored on both sides.
    for r in routes:
        if r["encoding"] == "u14_lsb":
            vecs.append([r["status"], r["cc"], 5])
    for r in routes:
        s, c, enc = r["status"], r["cc"], r["encoding"]
        if enc == "binary":
            vals = [0, 1, 63, 64, 127]
        elif enc == "trigger":
            vals = [0, 1, 127]
        elif enc == "beats":
            vals = list(range(12)) + [12, 64, 127]
        elif enc == "sbeats":
            vals = list(range(12)) + list(range(64, 76)) + [12, 63, 76, 127]
        elif enc == "raw":
            vals = [0, 11, 127]
        elif enc == "rel":
            vals = [0, 1, 63, 64, 65, 127]
        elif enc == "u14_msb":
            for code in (0, 1, 127, 128, 8191, 8192, 12345, 16381, 16382, 16383):
                vecs += [[s, c, code >> 7], [s, c + 1, code & 0x7F]]
            vecs += [[s, c, 64], [s, c + 1, 0], [s, c + 1, 1]]  # repeated LSB reuses the MSB
            continue
        else:  # u14_lsb is driven by its MSB row
            continue
        vecs += [[s, c, v] for v in vals]
    # Interleaved u14 pairs: MSB/LSB state is per (status, cc), across decks and
    # across pairs on the same status byte.
    vecs += INTERLEAVED
    # Pairs the map does not use: no binding in the XML, nothing happens.
    vecs += [[0xB0, 19, 127], [0xB0, 34, 127], [0xB4, 100, 127], [0xB5, 96, 127], [0xB6, 0, 127]]
    return vecs


INTERLEAVED = [
    [0xB0, 20, 100], [0xB1, 20, 27], [0xB0, 21, 11], [0xB1, 21, 99],     # volume deck 1 / deck 2
    [0xB0, 20, 3], [0xB0, 22, 90], [0xB0, 21, 5], [0xB0, 23, 7],         # volume and pregain, deck 1
    [0xB4, 0, 64], [0xB4, 2, 32], [0xB4, 10, 127], [0xB4, 3, 1], [0xB4, 1, 0], [0xB4, 11, 126],
]


class Harness:
    @staticmethod
    def run(inp: dict) -> dict:
        if _build_error is not None:
            raise unittest.SkipTest(f"QJSEngine harness not available: {_build_error}")
        if not COMMON_JS.exists():
            # Mixxx always loads it before the mapping; without it the run would not be like Mixxx.
            raise unittest.SkipTest(f"{COMMON_JS} missing (Mixxx not installed?)")
        with tempfile.TemporaryDirectory(prefix="mmjs-") as tmp:
            input_js = Path(tmp) / "input.js"
            # allow_nan: NaN/Infinity are valid JS tokens and test the "never sent" rule
            input_js.write_text("var __INPUT = " + json.dumps(inp, allow_nan=True) + ";\n")
            files = [str(JS_DIR / "fake_mixxx.js"), str(COMMON_JS),
                     str(SCRIPT), str(input_js), str(JS_DIR / "scenario.js")]
            proc = subprocess.run([str(RUNNER), "--prefix", PREFIX, *files],
                                  capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f"qjs_runner exit {proc.returncode}:\n{proc.stderr}")
        assert "Qt runtime 6." in proc.stderr, proc.stderr
        assert "WARNING" not in proc.stderr, proc.stderr  # e.g. header/runtime Qt version mismatch
        return json.loads(proc.stdout)


class MappingXmlTest(unittest.TestCase):
    """Pure-Python checks of the committed XML; they never need the harness."""

    @classmethod
    def setUpClass(cls):
        cls.routes = cc_map_json()["routes"]
        cls.bindings = xml_bindings()

    def test_committed_xml_is_generated_from_the_cc_map(self):
        self.assertEqual(XML.read_text(), controller_xml.render())

    def test_xml_binds_every_route_and_nothing_else_to_the_handler(self):
        pairs = {(r["status"], r["cc"]) for r in self.routes}
        self.assertEqual(set(self.bindings), pairs)
        for (s, c), b in self.bindings.items():
            self.assertEqual(b["key"], HANDLER, (s, c))
        by_pair = {(r["status"], r["cc"]): r for r in self.routes}
        for pair, b in self.bindings.items():
            self.assertEqual(b["group"], by_pair[pair]["group"])

    def test_interleaved_vectors_exercise_several_pairs(self):
        dec = CCDecoder()
        sets = [r for r in (dec.feed(*v) for v in INTERLEAVED) if r is not None]
        self.assertEqual([(g, k) for _, g, k, _ in sets], [
            ("[Channel1]", "volume"), ("[Channel2]", "volume"),
            ("[Channel1]", "volume"), ("[Channel1]", "pregain"),
            ("[Master]", "gain"), ("[Master]", "crossfader"), ("[EffectRack1_EffectUnit1]", "mix")])


class ControllerScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.map = cc_map_json()
        cls.routes = cls.map["routes"]
        cls.bindings = xml_bindings()
        cls.vectors = build_vectors(cls.routes)
        # distinct initial values so the snapshot proves it read each control
        watch_guess = sorted(REQUIRED_WATCH)
        cls.initial = {f"{g}|{k}": round(0.25 + i / 1000, 6) for i, (g, k) in enumerate(watch_guess)}
        inp = {
            "prefix": PREFIX, "mode": "full",
            "bindings": {f"{s}:{c}": b for (s, c), b in cls.bindings.items()},
            "initial": cls.initial,
            "vectors": cls.vectors,
            "feedback": None,
        }
        # first pass only to learn the watch list, then the real run with feedback vectors
        probe = Harness.run({**inp, "mode": "init", "feedback": []})
        cls.watch = [tuple(w) for w in probe["init"]["watch"]]
        fb = [[g, k, 1000 + i * 0.5] for i, (g, k) in enumerate(cls.watch)]
        fb += [["[Channel2]", "bpm", math.nan], ["[Channel2]", "volume", math.inf]]
        cls.feedback_vectors = fb
        cls.out = Harness.run({**inp, "feedback": fb})

    # ── environment ──────────────────────────────────────────────────────
    def test_engine_is_like_mixxx(self):
        self.assertEqual(self.out["env"], {"setTimeout": "undefined", "XMLHttpRequest": "undefined"})

    def test_no_short_messages(self):
        # state goes out as SysEx only; nothing may hit the CC >127 drop
        self.assertEqual(self.out["short_msgs"], [])
        self.assertEqual(self.out["dropped_short"], 0)

    # ── maps ─────────────────────────────────────────────────────────────
    def test_js_route_table_equals_python(self):
        js = sorted((r["status"], r["cc"], r["group"], r["key"], r["encoding"], r["lo"], r["hi"])
                    for r in self.out["init"]["routes"])
        py = sorted((r["status"], r["cc"], r["group"], r["key"], r["encoding"], r["lo"], r["hi"])
                    for r in self.routes)
        self.assertEqual(js, py)

    def test_every_vector_decodes_like_ccdecoder(self):
        dec = CCDecoder()
        results = self.out["decode"]
        self.assertEqual(len(results), len(self.vectors))
        seen_kinds = set()
        for vec, got in zip(self.vectors, results):
            exp = dec.feed(*vec)
            with self.subTest(vector=vec, expected=exp):
                self.assertIsNone(got["error"])
                if (vec[0], vec[1]) not in self.bindings:
                    self.assertIsNone(exp)
                    self.assertFalse(got["bound"])
                    continue
                self.assertTrue(got["bound"])
                sets = [tuple(s) for s in got["sets"]]
                if exp is None:
                    self.assertEqual(sets, [])
                    seen_kinds.add("none")
                elif exp[0] == "set":
                    self.assertEqual(sets, [exp[1:]])
                    self.assertEqual(sets[0][2], exp[3])  # exact float, not approx
                    seen_kinds.add("set")
                elif exp[1] == BRIDGE_GROUP:
                    self.assertEqual(sets, [])
                    snap = state_of(got["frames"])
                    self.assertEqual(set(snap), set(self.watch))
                    seen_kinds.add("snapshot")
                else:
                    self.assertEqual(sets, [(exp[1], exp[2], 1), (exp[1], exp[2], 0)])
                    seen_kinds.add("trigger")
        self.assertEqual(seen_kinds, {"none", "set", "snapshot", "trigger"})

    def test_writes_to_watched_controls_are_confirmed_by_feedback(self):
        watched = set(self.watch)
        n = 0
        for got in self.out["decode"]:
            for g, k, v in got["sets"]:
                if (g, k) in watched and k not in THROTTLED:
                    with self.subTest(control=(g, k), value=v):
                        self.assertEqual(state_of(got["frames"]).get((g, k)), v)
                    n += 1
        self.assertGreater(n, 500)

    # ── init / snapshot ──────────────────────────────────────────────────
    def test_init_subscribes_to_every_required_control(self):
        conns = {tuple(c) for c in self.out["init"]["connections"]}
        self.assertEqual(self.out["init"]["error"], None)
        self.assertEqual(conns, set(self.watch))
        self.assertEqual(REQUIRED_WATCH - conns, set())
        # extras that tools may use: hotcue slot state, beatjump size, preview transport
        extras = {(g, f"hotcue_{s}_status") for g in DECKS for s in range(1, 9)}
        extras |= {(g, "beatjump_size") for g in DECKS}
        extras |= {("[PreviewDeck1]", "play"), ("[PreviewDeck1]", "duration")}
        extras |= {("[Mixer Profile]", "xFaderReverse")}
        self.assertEqual(conns - REQUIRED_WATCH, extras)

    def test_init_sends_hello_then_full_snapshot(self):
        frames = self.out["init"]["frames"]
        self.assertGreater(len(frames), 2)  # hello + a snapshot split into several frames
        self.assertEqual(records_of(frames[:1]), [Hello("mixxx-mcp", protocol.PROTOCOL_VERSION)])
        recs = records_of(frames[1:])
        self.assertTrue(all(isinstance(r, StateUpdate) for r in recs))
        snap = state_of(frames[1:])
        self.assertEqual(set(snap), set(self.watch))
        for (g, k), v in snap.items():
            self.assertEqual(v, self.initial.get(f"{g}|{k}", 0), (g, k))
        self.assertEqual(self.out["init"]["sets"], [])  # init never writes to Mixxx

    def test_every_frame_fits_the_payload_limit(self):
        def frames():
            yield from self.out["init"]["frames"]
            for d in self.out["decode"]:
                yield from d["frames"]
            for f in self.out["feedback"]:
                yield from f["immediate"] + f["after_tick"]
            yield from self.out["throttle"]["frames"]
            yield from self.out["heartbeat"]["frames"]
            yield from self.out["shutdown"]["frames"]
        n = 0
        for f in frames():
            body = f[2:-1]
            self.assertLessEqual(len(body), protocol.MAX_PAYLOAD)
            self.assertTrue(all(0x20 <= b <= 0x7E for b in body))
            self.assertTrue(protocol.decode_sysex(f))
            n += 1
        self.assertGreater(n, 100)
        biggest = max(len(f) - 3 for f in self.out["init"]["frames"])
        self.assertGreater(biggest, protocol.MAX_PAYLOAD * 3 // 4)  # batches are packed

    # ── feedback ─────────────────────────────────────────────────────────
    def test_every_subscribed_control_reports_changes(self):
        by_control = {tuple(f["control"]): f for f in self.out["feedback"][:len(self.watch)]}
        self.assertEqual(set(by_control), set(self.watch))
        for (g, k), f in by_control.items():
            with self.subTest(control=(g, k)):
                if k in THROTTLED:
                    self.assertNotIn((g, k), state_of(f["immediate"]))
                    self.assertEqual(state_of(f["after_tick"]).get((g, k)), f["value"])
                else:
                    self.assertEqual(state_of(f["immediate"]), {(g, k): f["value"]})

    def test_non_finite_values_are_never_sent(self):
        for f in self.out["feedback"][len(self.watch):]:
            # (a heartbeat may fall into the window; no state record may)
            self.assertEqual(state_of(f["immediate"] + f["after_tick"]), {}, f["control"])

    def test_playposition_is_rate_limited_and_coalesced(self):
        t = self.out["throttle"]
        self.assertGreaterEqual(t["changes"], 90)  # ~47 callbacks per second for 2 s
        pos = [r.value for r in records_of(t["frames"])
               if isinstance(r, StateUpdate) and r.key == "playposition"]
        self.assertLessEqual(len(pos), 2 * 10 + 1)  # <= 10 Hz
        self.assertGreaterEqual(len(pos), 15)
        self.assertEqual(pos, sorted(pos))
        self.assertAlmostEqual(pos[-1], t["last_value"], places=12)  # the latest value wins

    def test_heartbeat_every_two_seconds(self):
        timers = self.out["init"]["timers"]
        self.assertIn({"ms": 2000, "oneShot": False}, [{"ms": x["ms"], "oneShot": x["oneShot"]} for x in timers])
        recs = records_of(self.out["heartbeat"]["frames"])
        beats = [r.seq for r in recs if isinstance(r, Heartbeat)]
        # 6.5 s of silence holds 3 or 4 ticks of a 2 s timer, depending on the timer's
        # phase (which shifts with the number of watched controls before this window)
        self.assertIn(len(beats), (3, 4))
        self.assertEqual(beats, list(range(beats[0], beats[0] + len(beats))))
        self.assertTrue(all(isinstance(r, Heartbeat) for r in recs))
        self.assertLess(protocol.HEARTBEAT_INTERVAL * 2, protocol.HEARTBEAT_TIMEOUT)

    def test_errors_in_the_engine_do_not_escape_the_handler(self):
        self.assertEqual(self.out["guard"], {"bound": True, "error": None})

    # ── shutdown ─────────────────────────────────────────────────────────
    def test_shutdown_sends_bye_and_stops_everything(self):
        sd = self.out["shutdown"]
        self.assertIsNone(sd["error"])
        self.assertEqual(records_of(sd["frames"]), [Bye()])
        self.assertEqual(sd["timers_left"], 0)
        self.assertEqual(sorted(sd["stopped"]), sorted(t["id"] for t in self.out["init"]["timers"]))
        self.assertEqual(sd["connections_left"], 0)
        self.assertEqual(self.out["after_shutdown"]["frames"], [])


class ControllerScriptRobustnessTest(unittest.TestCase):
    def test_unknown_controls_and_failing_reads_do_not_break_init(self):
        bindings = {f"{s}:{c}": b for (s, c), b in xml_bindings().items()}
        out = Harness.run({
            "prefix": PREFIX, "mode": "init", "bindings": bindings, "initial": {},
            "vectors": [], "feedback": [],
            "unknown": ["[Channel4]|file_bpm", "[PreviewDeck1]|duration"],
            "throwOnGet": ["[Channel2]|bpm"],
        })
        self.assertIsNone(out["init"]["error"])
        frames = out["init"]["frames"]
        self.assertEqual(records_of(frames[:1]), [Hello("mixxx-mcp", 1)])
        snap = state_of(frames[1:])
        self.assertNotIn(("[Channel4]", "file_bpm"), snap)     # never connected: not reported
        self.assertNotIn(("[PreviewDeck1]", "duration"), snap)
        self.assertNotIn(("[Channel2]", "bpm"), snap)          # read failed: skipped
        self.assertIn(("[Channel1]", "bpm"), snap)
        self.assertEqual(records_of(out["shutdown"]["frames"]), [Bye()])


if __name__ == "__main__":
    unittest.main()
