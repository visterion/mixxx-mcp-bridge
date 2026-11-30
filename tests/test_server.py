"""Tool behaviour of the thin MCP client against a fake bridge and a simulated Mixxx."""

import asyncio
import os
import shutil
import tempfile
import threading
import time
import unittest

from src import controls, protocol, server
from src.bridge import Bridge
from src.client import BridgeClient, BridgeError
from src.controls import DECK_STATUS, HOTCUE_STATUS, hotcue_cc, route_for
from src.ops import MixxxOps
from tests.fakes import DownClient, FakeMidiBackend, FakeMixxx, InProcessClient


class OpsTestBase(unittest.TestCase):
    boot = True

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mms-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.backend = FakeMidiBackend()
        self.bridge = Bridge(os.path.join(self.tmp, "b.sock"), self.backend)
        self.backend.open("mixxx-mcp", self.bridge._on_midi)  # no socket needed in-process
        self.mixxx = FakeMixxx(self.backend)
        if self.boot:
            self.mixxx.boot()
        self.sleeps = []
        self.ops = MixxxOps(InProcessClient(self.bridge), sleep=self.sleeps.append, confirm_timeout=0.2)


class NotRunningTest(unittest.TestCase):
    def test_every_kind_of_tool_reports_bridge_not_running(self):
        ops = MixxxOps(DownClient())
        for call in (lambda: ops.play(1), lambda: ops.get_deck_state(1), lambda: ops.bridge_status(),
                     lambda: ops.set_crossfader(0.5)):
            r = call()
            self.assertFalse(r["ok"])
            self.assertIn("bridge not running", r["error"])

    def test_module_tools_use_the_shared_ops(self):
        old = server.ops
        server.ops = MixxxOps(DownClient())
        try:
            r = asyncio.run(server.play(1))
        finally:
            server.ops = old
        self.assertFalse(r["ok"])
        self.assertIn("bridge not running", r["error"])

    def test_real_socket_without_bridge(self):
        tmp = tempfile.mkdtemp(prefix="mms-")
        self.addCleanup(shutil.rmtree, tmp, True)
        r = MixxxOps(BridgeClient(os.path.join(tmp, "none.sock"))).get_mixer_state()
        self.assertFalse(r["ok"])
        self.assertIn("bridge not running", r["error"])


class NotConnectedTest(OpsTestBase):
    boot = False

    def test_tools_report_controller_not_connected(self):
        for call in (lambda: self.ops.play(1), lambda: self.ops.get_deck_state(1),
                     lambda: self.ops.set_volume(1, 0.5), lambda: self.ops.exit_loop(1),
                     lambda: self.ops.get_all_state()):
            r = call()
            self.assertFalse(r["ok"])
            self.assertEqual(r["error"], protocol.NOT_CONNECTED_MSG)
        self.assertEqual(self.backend.sent, [])

    def test_bridge_status_still_answers(self):
        r = self.ops.bridge_status()
        self.assertTrue(r["ok"])
        self.assertFalse(r["connected"])
        self.assertIn("not connected", r["note"])


class HeartbeatStatusTest(OpsTestBase):
    def test_stale_controller_is_reported_with_the_reason(self):
        now = [time.monotonic()]
        self.bridge.cache._monotonic = lambda: now[0]
        self.backend.inject_payload(protocol.format_heartbeat(3))  # after the boot hello
        r = self.ops.bridge_status()
        self.assertTrue(r["connected"])
        self.assertIsNotNone(r["heartbeat_age_s"])
        now[0] += protocol.HEARTBEAT_TIMEOUT + 1
        r = self.ops.bridge_status()
        self.assertFalse(r["connected"])
        self.assertIn("heartbeat timeout", r["note"])
        r = self.ops.play(1)
        self.assertFalse(r["ok"])
        self.assertIn("no feedback for", r["error"])


class NoHelloStatusTest(OpsTestBase):
    boot = False

    def test_feedback_without_hello_is_reported_and_commands_refused(self):
        self.backend.inject_payload("K|9;S|[Channel1]|play|0")
        r = self.ops.bridge_status()
        self.assertFalse(r["connected"])
        self.assertIn("restart Mixxx after the bridge", r["note"])
        for call in (lambda: self.ops.play(1), lambda: self.ops.cue(1), lambda: self.ops.beatjump(1, 4)):
            r = call()
            self.assertFalse(r["ok"])
            self.assertEqual(r["error"], protocol.NO_HELLO_MSG)
        self.assertEqual(self.backend.sent, [])


class TransportTest(OpsTestBase):
    def test_play_reports_old_and_new(self):
        r = self.ops.play(2)
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["old"], r["new"], r["confirmed"]), (0.0, 1.0, True))
        self.assertEqual(self.mixxx.sets("[Channel2]", "play")[-1][3], 1.0)

    def test_stop_and_cue_and_sync(self):
        self.ops.play(1)
        self.assertEqual(self.ops.stop(1)["new"], 0.0)
        self.assertTrue(self.ops.cue(1)["ok"])
        self.assertIn(("[Channel1]", "cue_default"), self.mixxx.triggers())
        self.assertEqual(self.ops.sync(1)["new"], 1.0)       # toggle from 0
        self.assertEqual(self.ops.sync(1, enabled=False)["new"], 0.0)

    def test_deck_validation(self):
        for bad in (0, 5):
            r = self.ops.play(bad)
            self.assertFalse(r["ok"])
            self.assertIn("deck must be 1-4", r["error"])


class RampTest(OpsTestBase):
    def test_volume_ramp_produces_many_small_steps(self):
        r = self.ops.set_volume(1, 0.0, ramp_ms=500)
        self.assertTrue(r["ok"], r)
        steps = [e[3] for e in self.mixxx.sets("[Channel1]", "volume")]
        self.assertGreaterEqual(len(steps), 20)
        self.assertEqual(r["steps"], len(steps))
        self.assertAlmostEqual(steps[-1], 0.0)
        diffs = [a - b for a, b in zip([1.0] + steps, steps)]
        self.assertTrue(all(d > 0 for d in diffs), "monotonic")
        self.assertLessEqual(max(diffs), 0.05 + 1e-4, "no jumps")
        self.assertEqual(len(self.sleeps), len(steps) - 1)
        self.assertAlmostEqual(sum(self.sleeps), 0.5, delta=0.05)
        self.assertEqual((r["old"], r["confirmed"]), (1.0, True))

    def test_crossfader_ramp_even_when_asked_for_zero_time(self):
        r = self.ops.set_crossfader(-1.0, ramp_ms=0)
        steps = [e[3] for e in self.mixxx.sets("[Master]", "crossfader")]
        self.assertGreaterEqual(len(steps), 10)   # 1.0 of travel / 0.1 max step
        self.assertEqual(steps[-1], -1.0)
        self.assertTrue(r["confirmed"])

    def test_no_move_no_messages(self):
        r = self.ops.set_crossfader(0.0)
        self.assertTrue(r["ok"])
        self.assertEqual((r["steps"], r["new"]), (0, 0.0))
        self.assertEqual(self.mixxx.sets("[Master]", "crossfader"), [])

    def test_ramp_needs_a_known_start_value(self):
        del self.mixxx.state["[Channel3]"]["volume"]
        self.bridge.cache.apply([protocol.Hello("mixxx-mcp", 1)])  # wipes cache
        r = self.ops.set_volume(3, 0.5)
        self.assertFalse(r["ok"])
        self.assertIn("no feedback", r["error"])

    def test_range_validation(self):
        for call in (lambda: self.ops.set_volume(1, 1.5), lambda: self.ops.set_crossfader(-1.2),
                     lambda: self.ops.set_volume(1, float("nan")), lambda: self.ops.set_volume(1, 0.5, ramp_ms=-1)):
            self.assertFalse(call()["ok"])
        self.assertEqual(self.backend.sent, [])


class RampFailureTest(OpsTestBase):
    def test_failure_mid_ramp_reports_last_value_and_step(self):
        client = self.ops.client
        real = client.request
        count = {"n": 0}

        def flaky(req, timeout=5.0):
            if req.get("op") == "send_cc":
                count["n"] += 1
                if count["n"] == 6:
                    raise BridgeError("bridge did not answer within 5.0 s")
            return real(req, timeout)

        client.request = flaky
        r = self.ops.set_volume(1, 0.0, ramp_ms=500)
        self.assertFalse(r["ok"])
        self.assertIn("failed at step 6/20", r["error"])
        self.assertEqual(r["step"], 5)
        self.assertAlmostEqual(r["last_sent"], 0.75)
        self.assertEqual((r["old"], r["target"], r["steps"]), (1.0, 0.0, 20))

    def test_explicit_cancel_event_stops_between_steps(self):
        ev = threading.Event()
        self.ops._sleep = lambda s: (self.sleeps.append(s), len(self.sleeps) >= 3 and ev.set())
        with self.assertRaises(Exception) as cm:
            self.ops.ramp("[Master]", "crossfader", 1.0, 500, cancel=ev)
        self.assertTrue(cm.exception.details["cancelled"])
        self.assertEqual(cm.exception.details["step"], 3)
        self.assertEqual(len(self.mixxx.sets("[Master]", "crossfader")), 3)


class AsyncToolTest(unittest.TestCase):
    """Tools run in a worker thread: the MCP event loop keeps ticking during a ramp."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="mms-")
        self.addCleanup(shutil.rmtree, tmp, True)
        self.backend = FakeMidiBackend()
        self.bridge = Bridge(os.path.join(tmp, "b.sock"), self.backend)
        self.backend.open("mixxx-mcp", self.bridge._on_midi)
        self.mixxx = FakeMixxx(self.backend)
        self.mixxx.boot()
        old = server.ops
        server.ops = MixxxOps(InProcessClient(self.bridge), sleep=time.sleep, confirm_timeout=0.2)
        self.addCleanup(setattr, server, "ops", old)

    def test_event_loop_stays_responsive_during_ramp(self):
        async def scenario():
            ticks = 0
            stop = asyncio.Event()

            async def ticker():
                nonlocal ticks
                while not stop.is_set():
                    ticks += 1
                    await asyncio.sleep(0.01)

            t = asyncio.create_task(ticker())
            t0 = time.monotonic()
            r = await server.set_volume(1, 0.0, ramp_ms=400)
            elapsed = time.monotonic() - t0
            stop.set()
            await t
            return r, ticks, elapsed

        r, ticks, elapsed = asyncio.run(scenario())
        self.assertTrue(r["ok"], r)
        self.assertGreaterEqual(elapsed, 0.35)
        self.assertGreaterEqual(ticks, 15, "event loop was blocked during the ramp")

    def test_cancelling_the_tool_stops_the_ramp(self):
        async def scenario():
            task = asyncio.create_task(server.set_crossfader(1.0, ramp_ms=3000))
            await asyncio.sleep(0.2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(scenario())
        time.sleep(0.3)  # let the abandoned worker notice the cancel flag
        n = len(self.mixxx.sets("[Master]", "crossfader"))
        time.sleep(0.3)
        self.assertEqual(len(self.mixxx.sets("[Master]", "crossfader")), n, "ramp kept running")
        self.assertLess(n, 40)
        self.assertLess(self.mixxx.state["[Master]"]["crossfader"], 0.5)


class GainTest(OpsTestBase):
    """No volume caps by design: only Mixxx's own control ranges apply."""

    def test_pregain_full_mixxx_range_passes_through(self):
        r = self.ops.set_pregain(1, 3.5)
        self.assertTrue(r["ok"], r)
        self.assertAlmostEqual(r["new"], 3.5, delta=controls.resolution("[Channel1]", "pregain"))
        self.assertTrue(r["confirmed"])
        self.assertFalse(self.ops.set_pregain(1, 4.5)["ok"])     # beyond Mixxx's +12 dB
        self.assertFalse(self.ops.set_pregain(1, -0.1)["ok"])

    def test_master_gain_above_unity_is_allowed(self):
        r = self.ops.set_master_gain(2.0)
        self.assertTrue(r["ok"], r)
        self.assertAlmostEqual(r["new"], 2.0, delta=controls.resolution("[Master]", "gain"))
        self.assertFalse(self.ops.set_master_gain(6.0)["ok"])    # beyond Mixxx's +14 dB

    def test_eq_bands(self):
        r = self.ops.set_eq(2, low=0.0, high=3.0)
        self.assertTrue(r["ok"], r)
        self.assertEqual(set(r["bands"]), {"filterLow", "filterHigh"})
        self.assertEqual(self.mixxx.sets("[Channel2]", "filterMid"), [])
        self.assertFalse(self.ops.set_eq(2, mid=4.5)["ok"])
        self.assertFalse(self.ops.set_eq(2)["ok"])


class TempoTest(OpsTestBase):
    def test_tempo_by_bpm_writes_bpm_not_rate(self):
        r = self.ops.set_tempo(1, bpm=124.5)
        self.assertTrue(r["ok"], r)
        self.assertAlmostEqual(r["new"], 124.5, delta=0.01 + 1e-9)
        self.assertEqual(r["key"], "bpm")
        keys = {e[2] for e in self.mixxx.events}
        self.assertNotIn("rate", keys)

    def test_tempo_by_ratio(self):
        r = self.ops.set_tempo(2, rate_ratio=1.04)
        self.assertEqual(r["key"], "rate_ratio")
        self.assertAlmostEqual(r["new"], 1.04, delta=4e-5)

    def test_tempo_argument_rules(self):
        self.assertFalse(self.ops.set_tempo(1)["ok"])
        self.assertFalse(self.ops.set_tempo(1, bpm=120, rate_ratio=1.0)["ok"])
        self.assertFalse(self.ops.set_tempo(1, bpm=0)["ok"])
        self.assertFalse(self.ops.set_tempo(1, rate_ratio=2.0)["ok"])

    def test_nudge_is_per_deck(self):
        self.assertTrue(self.ops.nudge_tempo(3, "up")["ok"])
        self.assertTrue(self.ops.nudge_tempo(4, "down", "large")["ok"])
        self.assertEqual(self.mixxx.triggers(), [("[Channel3]", "rate_perm_up_small"),
                                                 ("[Channel4]", "rate_perm_down")])
        sent_status = {m[0] for m in self.backend.sent}
        self.assertEqual(sent_status, {DECK_STATUS[3], DECK_STATUS[4]})
        self.assertFalse(self.ops.nudge_tempo(1, "sideways")["ok"])


class LoopTest(OpsTestBase):
    def test_fractional_loop_sizes(self):
        for beats, expect in [(0.5, 0.5), (0.25, 0.25), ("1/32", 0.03125), ("1/4", 0.25), (64, 64.0)]:
            self.mixxx.state["[Channel2]"]["loop_enabled"] = 0.0
            self.mixxx.report("[Channel2]", "loop_enabled", 0.0)
            r = self.ops.set_loop(2, beats)
            self.assertTrue(r["ok"], (beats, r))
            self.assertEqual(self.mixxx.sets("[Channel2]", "beatloop_size")[-1][3], expect)
            self.assertEqual(r["loop_enabled"], 1.0)
        for bad in (3, 0, 128, "1/3", "x"):
            self.assertFalse(self.ops.set_loop(2, bad)["ok"], bad)

    def test_set_loop_while_looping_resizes_without_toggling_off(self):
        self.ops.set_loop(1, 4)
        n = len(self.mixxx.triggers())
        r = self.ops.set_loop(1, 0.5)
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(self.mixxx.triggers()), n, "no second beatloop_activate (it toggles)")
        self.assertEqual(self.mixxx.state["[Channel1]"]["loop_enabled"], 1.0)

    def test_exit_loop_really_turns_the_loop_off(self):
        self.ops.set_loop(1, 4)
        r = self.ops.exit_loop(1)
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["old"], r["new"]), (1.0, 0.0))
        last = self.mixxx.sets("[Channel1]", "loop_enabled")[-1]
        self.assertEqual(last[3], 0.0)

    def test_set_loop_with_unknown_state_asks_for_a_snapshot(self):
        self.ops.set_loop(1, 4)                                    # loop active in Mixxx
        self.bridge.cache.apply([protocol.Hello("mixxx-mcp", 1)])  # cache forgets everything
        n = len(self.mixxx.triggers())
        r = self.ops.set_loop(1, 0.5)
        self.assertTrue(r["ok"], r)
        self.assertIn((controls.BRIDGE_GROUP, "snapshot"), self.mixxx.triggers()[n:])
        self.assertNotIn(("[Channel1]", "beatloop_activate"), self.mixxx.triggers()[n:])
        self.assertEqual(self.mixxx.state["[Channel1]"]["loop_enabled"], 1.0, "loop must stay on")
        self.assertTrue(r["resized_active_loop"])

    def test_set_loop_refuses_when_state_stays_unknown(self):
        del self.mixxx.state["[Channel2]"]["loop_enabled"]
        self.bridge.cache.apply([protocol.Hello("mixxx-mcp", 1)])
        r = self.ops.set_loop(2, 4)
        self.assertFalse(r["ok"])
        self.assertIn("loop state of deck 2 unknown", r["error"])
        self.assertIn("refresh_state", r["error"])
        self.assertEqual(self.mixxx.triggers(), [(controls.BRIDGE_GROUP, "snapshot")])
        self.assertEqual(self.mixxx.sets("[Channel2]", "beatloop_size"), [])

    def test_exit_loop_with_unknown_state_still_sends(self):
        self.ops.set_loop(3, 4)
        self.bridge.cache.apply([protocol.Hello("mixxx-mcp", 1)])
        r = self.ops.exit_loop(3)
        self.assertTrue(r["ok"], r)
        self.assertIsNone(r["old"])
        self.assertEqual(self.mixxx.sets("[Channel3]", "loop_enabled")[-1][3], 0.0)
        self.assertEqual(self.mixxx.state["[Channel3]"]["loop_enabled"], 0.0)

    def test_exit_loop_when_not_looping_sends_nothing(self):
        r = self.ops.exit_loop(3)
        self.assertTrue(r["ok"])
        self.assertIn("no loop", r["note"])
        self.assertEqual(self.backend.sent, [])

    def test_halve_double(self):
        self.ops.halve_loop(4)
        self.ops.double_loop(4)
        self.assertEqual(self.mixxx.triggers(), [("[Channel4]", "loop_halve"), ("[Channel4]", "loop_double")])


class BeatjumpHotcueTest(OpsTestBase):
    def test_beatjump_is_per_deck_and_signed(self):
        self.assertTrue(self.ops.beatjump(2, -0.5)["ok"])
        self.assertTrue(self.ops.beatjump(3, 16)["ok"])
        self.assertEqual(self.mixxx.sets("[Channel2]", "beatjump")[-1][3], -0.5)
        self.assertEqual(self.mixxx.sets("[Channel3]", "beatjump")[-1][3], 16.0)
        self.assertEqual(self.mixxx.sets(key="beatjump_size"), [])  # GUI jump size untouched
        self.assertEqual(self.mixxx.triggers(), [])
        self.assertTrue(self.ops.beatjump(2, "-1/32")["ok"])
        self.assertEqual(self.mixxx.sets("[Channel2]", "beatjump")[-1][3], -0.03125)
        self.assertFalse(self.ops.beatjump(1, 0)["ok"])
        self.assertFalse(self.ops.beatjump(1, 3)["ok"])

    def test_hotcues_go_out_on_the_hotcue_channel(self):
        self.ops.set_hotcue(4, 8)
        self.ops.goto_hotcue(1, 1)
        self.ops.clear_hotcue(2, 3)
        self.assertEqual(self.backend.sent, [
            [HOTCUE_STATUS, hotcue_cc(4, 8, "set"), 127],
            [HOTCUE_STATUS, hotcue_cc(1, 1, "goto"), 127],
            [HOTCUE_STATUS, hotcue_cc(2, 3, "clear"), 127],
        ])
        self.assertFalse(self.ops.set_hotcue(1, 9)["ok"])


class StateAndMiscTest(OpsTestBase):
    def test_get_deck_state(self):
        r = self.ops.get_deck_state(1)
        self.assertTrue(r["ok"])
        self.assertEqual(r["state"]["bpm"], 120.0)
        self.assertIn("age_s", r)

    def test_get_mixer_and_all(self):
        self.assertEqual(self.ops.get_mixer_state()["master"]["crossfader"], 0.0)
        self.assertIn("[Channel4]", self.ops.get_all_state()["state"])

    def test_send_control_only_mapped(self):
        self.assertTrue(self.ops.send_control("[Channel1]", "play", 1)["ok"])
        self.assertTrue(self.ops.send_control("[Playlist]", "SelectTrackKnob", -3)["ok"])
        self.assertTrue(self.ops.send_control("[Channel2]", "beatjump_forward", 1)["ok"])
        r = self.ops.send_control("[Channel3]", "play", 5)   # binary: normalised to 1 before confirming
        self.assertEqual((r["requested"], r["new"], r["confirmed"]), (1.0, 1.0, True))
        r = self.ops.send_control("[Channel1]", "rate", 0.5)
        self.assertFalse(r["ok"])
        self.assertIn("not in the CC map", r["error"])

    def test_effects(self):
        self.assertTrue(self.ops.toggle_effect(3, 2, True)["ok"])
        self.assertEqual(self.mixxx.sets("[EffectRack1_EffectUnit3_Effect2]", "enabled")[-1][3], 1.0)
        r = self.ops.set_effect_mix(2, 0.25)
        self.assertTrue(r["ok"], r)
        self.assertFalse(self.ops.toggle_effect(5, 1, True)["ok"])

    def test_refresh_state(self):
        self.assertTrue(self.ops.refresh_state()["ok"])
        self.assertIn((controls.BRIDGE_GROUP, "snapshot"), self.mixxx.triggers())

    def test_unconfirmed_write_is_flagged(self):
        self.mixxx.echo = False
        r = self.ops.play(1)
        self.assertTrue(r["ok"])
        self.assertFalse(r["confirmed"])
        self.assertIn("warning", r)


class EndToEndSocketTest(unittest.TestCase):
    """MixxxOps -> BridgeClient -> real Unix socket -> Bridge -> fake MIDI -> FakeMixxx."""

    def test_crossfade_style_ramp_through_socket(self):
        tmp = tempfile.mkdtemp(prefix="mms-")
        self.addCleanup(shutil.rmtree, tmp, True)
        backend = FakeMidiBackend()
        b = Bridge(os.path.join(tmp, "b.sock"), backend)
        b.start()
        self.addCleanup(b.stop)
        mixxx = FakeMixxx(backend)
        mixxx.boot()
        ops = MixxxOps(BridgeClient(b.socket_path), sleep=lambda s: None)
        r = ops.set_crossfader(1.0, ramp_ms=300)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["confirmed"])
        self.assertEqual(mixxx.state["[Master]"]["crossfader"], 1.0)
        self.assertGreaterEqual(r["steps"], 10)


class ToolRegistrationTest(unittest.TestCase):
    def test_tool_names(self):
        names = {t.name for t in asyncio.run(server.mcp.list_tools())}
        expected = {
            "bridge_status", "play", "stop", "cue", "sync", "set_volume", "set_crossfader", "set_eq",
            "set_pregain", "set_master_gain", "set_tempo", "nudge_tempo", "set_loop", "exit_loop",
            "halve_loop", "double_loop", "set_hotcue", "goto_hotcue", "clear_hotcue", "beatjump",
            "get_deck_state", "get_mixer_state", "get_all_state", "send_control", "toggle_effect",
            "set_effect_mix", "refresh_state", "load_track", "crossfade",
        }
        self.assertEqual(names, expected)
        self.assertNotIn("set_rate", names)

    def test_main_prints_nothing_on_stdout_before_serving(self):
        import subprocess
        import sys
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        out = subprocess.run([sys.executable, "main.py"], cwd=repo, input=b"", capture_output=True, timeout=30)
        self.assertEqual(out.stdout, b"")


if __name__ == "__main__":
    unittest.main()
