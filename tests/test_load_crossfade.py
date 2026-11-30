"""load_track (library walk) and crossfade against the fake bridge and a simulated Mixxx."""

import os
import shutil
import stat
import tempfile
import threading
import unittest

from src import controls
from src.bridge import Bridge
from src.library import Track, sort_key
from src.ops import MixxxOps
from tests.fakes import (DEFAULT_STATE, PREVIEW, FakeHost, FakeLibraryMixxx, FakeMidiBackend, FakeMixxx,
                         InProcessClient)


def make_music(tmp, n=12):
    root = os.path.join(tmp, "musik")
    tracks = []
    for i in range(n):
        sub = os.path.join(root, f"album{i % 3}")
        os.makedirs(sub, exist_ok=True)
        ext = "wav" if i % 2 else "mp3"
        path = os.path.join(sub, f"Track_{i:03d}.{ext}")
        open(path, "wb").close()
        # durations deliberately not unique (alternative versions of a track share lengths)
        tracks.append(Track(os.path.realpath(path), 30.0 + (i % 4), 110.0 + i, "artist", f"title {n - i:03d}"))
    return root, tracks


class LoadTestBase(unittest.TestCase):
    n_tracks = 12

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mml-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root, self.tracks = make_music(self.tmp, self.n_tracks)
        self.order = sorted(self.tracks, key=lambda t: sort_key(t.location))
        self.backend = FakeMidiBackend()
        self.bridge = Bridge(os.path.join(self.tmp, "b.sock"), self.backend)
        self.backend.open("mixxx-mcp", self.bridge._on_midi)
        self.mixxx = FakeLibraryMixxx(self.backend, self.tracks)
        self.mixxx.boot()
        self.host = FakeHost(self.mixxx, self.root)
        self.sleeps = []
        self.ops = MixxxOps(InProcessClient(self.bridge), sleep=self.sleeps.append, confirm_timeout=0.2,
                            host=self.host)
        ld = self.ops.loader
        ld.preview_timeout = ld.deck_timeout = 0.3
        ld.lock_path = os.path.join(self.tmp, "load.lock")

    def track(self, i):
        return self.order[i]


class LoadTrackTest(LoadTestBase):
    def test_loads_the_exact_file_from_a_messy_view(self):
        target = self.track(7)
        r = self.ops.load_track(1, target.location)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.mixxx.loaded["[Channel1]"], target)
        self.assertEqual(r["new"]["path"], target.location)
        self.assertEqual(r["new"]["duration"], target.duration)
        self.assertIsNone(r["old"])
        self.assertEqual(r["changes"], [{"group": "[Channel1]", "key": "track", "old": None,
                                         "new": target.location}])
        self.assertIn("library view moved", r["note"])
        # the view was brought to Tracks / no search / location ascending
        self.assertEqual((self.mixxx.sidebar, self.mixxx.search, self.mixxx.sort), (0, "", (11, 0)))
        # the preview deck was used and is empty again, never ejected while empty
        self.assertNotIn(PREVIEW, self.mixxx.loaded)
        self.assertEqual(self.mixxx.state[PREVIEW]["track_loaded"], 0.0)
        self.assertEqual(self.mixxx.reloads_from_empty_eject, 0)
        self.assertGreaterEqual(r["walk"]["probes"], 2)

    def test_relative_path_and_second_deck_report_old_track(self):
        a, b = self.track(2), self.track(9)
        self.assertTrue(self.ops.load_track(2, os.path.relpath(a.location, self.root))["ok"])
        r = self.ops.load_track(2, b.location)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["old"]["path"], a.location)
        self.assertEqual(r["changes"][0]["old"], a.location)
        self.assertEqual(self.mixxx.loaded["[Channel2]"], b)

    def test_target_already_open_in_another_deck(self):
        t = self.track(4)
        self.assertTrue(self.ops.load_track(1, t.location)["ok"])
        r = self.ops.load_track(2, t.location)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.mixxx.loaded["[Channel2]"], t)
        self.assertEqual(self.mixxx.open_files[t.location], 2)

    def test_large_distance_is_sent_in_chunks_of_the_rel_range(self):
        self.mixxx.tracks = self.tracks = make_music(self.tmp, 150)[1]
        self.order = sorted(self.tracks, key=lambda t: sort_key(t.location))
        target = self.track(75)  # the walk starts on the last row (+1, -1 without a selection)
        r = self.ops.load_track(3, target.location)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.mixxx.loaded["[Channel3]"], target)
        knob = [v for _, g, k, v in self.mixxx.sets("[Playlist]", "SelectTrackKnob")]
        self.assertTrue(all(-64 <= v <= 63 for v in knob), knob)
        self.assertIn(-64.0, knob)
        self.assertGreater(sum(1 for v in knob if abs(v) > 1), 1, "one move split over several CCs")

    def test_preview_is_ejected_once_per_load_and_ejects_are_spaced(self):
        self.assertTrue(self.ops.load_track(1, self.track(5).location)["ok"])
        self.assertTrue(self.ops.load_track(2, self.track(9).location)["ok"])
        ejects = [e for e in self.mixxx.events if e[1:3] == (PREVIEW, "eject")]
        self.assertEqual(len(ejects), 2)
        # the second eject waits out Mixxx's 500 ms double-eject window
        self.assertTrue(any(0.5 < s <= 0.6 for s in self.sleeps), self.sleeps)
        self.assertEqual(self.mixxx.reloads_from_empty_eject, 0)

    def test_displaced_rows_are_corrected(self):
        # a track loaded elsewhere sits further down (Mixxx's in-memory re-sort), so the
        # rows between shift by one and the first move lands one row off
        self.mixxx.displaced = {self.track(2).location: 9}
        target = self.track(6)
        r = self.ops.load_track(1, target.location)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.mixxx.loaded["[Channel1]"], target)
        self.assertGreaterEqual(len(r["walk"]["moves"]), 2, r["walk"])

    def test_displaced_target_is_found_by_scanning(self):
        target = self.track(5)
        self.mixxx.displaced = {target.location: 10}
        r = self.ops.load_track(1, target.location)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.mixxx.loaded["[Channel1]"], target)
        self.assertGreater(r["walk"]["scanned"], 0)

    def test_ambiguous_probe_steps_on(self):
        # another file gets a new handle during the first probe (e.g. the analyzer starts on it)
        noise = self.track(3)
        real = self.mixxx._load
        state = {"done": False}

        def load(group, track):
            real(group, track)
            if group == PREVIEW and not state["done"]:
                state["done"] = True
                self.mixxx.open_handle(noise.location)
                self.mixxx.report(PREVIEW, "duration", 0.0)  # duration cannot break the tie
        self.mixxx._load = load
        target = self.track(8)
        r = self.ops.load_track(1, target.location)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.mixxx.loaded["[Channel1]"], target)
        self.assertGreaterEqual(r["walk"]["scanned"], 1)

    def test_handle_reused_under_the_same_fd_falls_back_to_the_selection_probe(self):
        self.mixxx.reuse_fd = True
        target = self.track(4)
        r = self.ops.load_track(2, target.location)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["verified_by"], "selection_probe")
        self.assertIn("weaker", r["note"])
        self.mixxx.reuse_fd = False
        r = self.ops.load_track(3, self.track(7).location)
        self.assertEqual(r["verified_by"], "new_handle")

    def test_wrong_duration_after_load_is_an_error(self):
        target = self.track(2)
        real = self.mixxx._load

        def load(group, track):
            real(group, track)
            if group == "[Channel1]":
                self.mixxx.report(group, "duration", track.duration + 1.0)
        self.mixxx._load = load
        r = self.ops.load_track(1, target.location)
        self.assertFalse(r["ok"])
        self.assertIn("does not match", r["error"])
        self.assertEqual(self.mixxx.state[PREVIEW]["track_loaded"], 0.0, "preview still ejected")

    def test_a_second_walk_in_another_process_is_refused(self):
        import fcntl
        other = os.open(self.ops.loader.lock_path, os.O_RDWR | os.O_CREAT, 0o600)  # e.g. a 2nd session
        fcntl.flock(other, fcntl.LOCK_EX)
        try:
            r = self.ops.load_track(2, self.track(1).location)
        finally:
            os.close(other)
        self.assertFalse(r["ok"])
        self.assertIn("still walking", r["error"])
        self.assertEqual(self.backend.sent, [])
        self.assertTrue(self.ops.load_track(2, self.track(1).location)["ok"])

    def test_lock_path_is_next_to_the_bridge_socket(self):
        from unittest import mock
        from src import loader, protocol
        sock = os.path.join(self.tmp, "b.sock")
        with mock.patch.dict(os.environ, {protocol.SOCKET_ENV: sock, "XDG_RUNTIME_DIR": "/nonexistent"}):
            self.assertEqual(loader.default_lock_path(), os.path.join(self.tmp, loader.LOCK_NAME))
        # the default socket path lives in /run/user/<uid>: same directory, same uid logic
        with mock.patch.dict(os.environ):
            os.environ.pop(protocol.SOCKET_ENV, None)
            with mock.patch.object(loader.os.path, "isdir", return_value=True):
                self.assertEqual(loader.default_lock_path(),
                                 os.path.join(os.path.dirname(protocol.default_socket_path()), loader.LOCK_NAME))

    def test_lock_path_falls_back_to_a_private_temp_dir(self):
        from unittest import mock
        from src import loader, protocol
        gone = os.path.join(self.tmp, "no-such-run-dir", "b.sock")
        with mock.patch.dict(os.environ, {protocol.SOCKET_ENV: gone}), \
                mock.patch.object(loader.tempfile, "gettempdir", return_value=self.tmp), \
                self.assertLogs("mixxx-mcp.loader", "WARNING"):
            path = loader.default_lock_path()
        d = os.path.join(self.tmp, f"mixxx-mcp-{os.geteuid()}")
        self.assertEqual(path, os.path.join(d, loader.LOCK_NAME))
        self.assertEqual(stat.S_IMODE(os.lstat(d).st_mode), 0o700)

    def test_bad_private_dirs_are_refused(self):
        from unittest import mock
        from src import loader
        link = os.path.join(self.tmp, "link-dir")
        os.symlink(self.root, link)
        with self.assertRaisesRegex(loader.LockError, "not a real directory"):
            loader._private_dir(link)
        wide = os.path.join(self.tmp, "wide")
        os.mkdir(wide)
        os.chmod(wide, 0o777)
        with self.assertRaisesRegex(loader.LockError, "writable by group or others"):
            loader._private_dir(wide)
        mine = os.path.join(self.tmp, "mine")
        with mock.patch.object(loader.os, "geteuid", return_value=os.geteuid() + 4242):
            os.mkdir(mine, 0o700)
            with self.assertRaisesRegex(loader.LockError, "owned by uid"):
                loader._private_dir(mine)

    def test_symlinked_or_foreign_lock_file_is_refused(self):
        from unittest import mock
        from src import loader
        victim = os.path.join(self.tmp, "victim")
        open(victim, "w").close()
        link = os.path.join(self.tmp, "evil.lock")
        os.symlink(victim, link)
        with self.assertRaisesRegex(loader.LockError, "symlink"):
            loader.open_lock(link)
        self.ops.loader.lock_path = link
        r = self.ops.load_track(1, self.track(1).location)
        self.assertFalse(r["ok"])
        self.assertIn("symlink", r["error"])
        self.assertEqual(self.backend.sent, [])
        wide = os.path.join(self.tmp, "wide.lock")
        open(wide, "w").close()
        os.chmod(wide, 0o666)
        with self.assertRaisesRegex(loader.LockError, "writable by group or others"):
            loader.open_lock(wide)
        good = os.path.join(self.tmp, "good.lock")
        os.close(loader.open_lock(good))
        with mock.patch.object(loader.os, "geteuid", return_value=os.geteuid() + 4242):
            with self.assertRaisesRegex(loader.LockError, "owned by uid"):
                loader.open_lock(good)
        self.assertEqual(stat.S_IMODE(os.stat(good).st_mode), 0o600)

    def same_durations(self):
        # neighbouring rows share a duration, as in a real library
        self.mixxx.tracks = [Track(t.location, 37.3, t.bpm, t.artist, t.title) for t in self.mixxx.tracks]
        self.tracks = self.mixxx.tracks

    def test_click_between_last_probe_and_load_is_an_error_not_a_wrong_track(self):
        self.same_durations()
        target = self.track(5)
        real = self.mixxx.handle

        def handle(kind, group, key, value):
            if key == "LoadSelectedTrack" and group == "[Channel1]":
                self.mixxx.selected += 1   # the user clicks the next row in that moment
            real(kind, group, key, value)
        self.mixxx.handle = handle
        r = self.ops.load_track(1, target.location)
        self.assertFalse(r["ok"], r)
        self.assertIn("selection moved", r["error"])
        self.assertIn(self.track(6).location, r["error"])
        self.assertEqual(self.mixxx.state[PREVIEW]["track_loaded"], 0.0, "preview still ejected")

    def test_misidentified_probe_ends_in_an_error(self):
        # the first probe names the target although another row is selected (e.g. the analyzer
        # opened the target in that moment and the preview's own handle was invisible)
        self.same_durations()
        target = self.track(5)
        ld = self.ops.loader
        real = ld._new_file
        calls = {"n": 0}

        def new_file(pid, before, lib, duration):
            calls["n"] += 1
            return target.location if calls["n"] == 1 else real(pid, before, lib, duration)
        ld._new_file = new_file
        r = self.ops.load_track(1, target.location)
        self.assertFalse(r["ok"], r)
        self.assertNotEqual(self.mixxx.loaded["[Channel1]"], target)
        self.assertIn("not " + target.location, r["error"])

    def test_probe_ignores_a_new_file_of_another_duration(self):
        # an unrelated file (other length) gets a new handle while the preview reloads the same row
        noise = self.track(3)
        real = self.mixxx._load
        state = {"n": 0}

        def load(group, track):
            real(group, track)
            if group == PREVIEW:
                state["n"] += 1
                if state["n"] == 1:
                    self.mixxx.open_handle(noise.location)
        self.mixxx._load = load
        target = self.track(8)
        self.assertNotEqual(noise.duration, self.order[-1].duration)
        r = self.ops.load_track(1, target.location)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.mixxx.loaded["[Channel1]"], target)

    def test_wrong_process_stops_after_a_few_blind_probes(self):
        self.host.open_handles = lambda pid: {}   # the walk watches a Mixxx that does nothing
        r = self.ops.load_track(1, self.track(5).location)
        self.assertFalse(r["ok"])
        self.assertIn("opened no library file", r["error"])
        self.assertLessEqual(r["walk"]["probes"], 5)
        self.assertNotIn("[Channel1]", self.mixxx.loaded)

    def test_refuses_a_playing_deck_and_sends_nothing(self):
        self.mixxx.report("[Channel1]", "play", 1.0)
        self.backend.sent.clear()
        r = self.ops.load_track(1, self.track(3).location)
        self.assertFalse(r["ok"])
        self.assertIn("is playing", r["error"])
        self.assertEqual(self.backend.sent, [])

    def test_path_confinement(self):
        outside = os.path.join(self.tmp, "outside.mp3")
        open(outside, "wb").close()
        os.symlink(outside, os.path.join(self.root, "album0", "escape.mp3"))
        for p in (outside, "../outside.mp3", "album0/escape.mp3", "/etc/passwd", "album0/missing.mp3"):
            r = self.ops.load_track(1, p)
            self.assertFalse(r["ok"], p)
        self.assertEqual(self.backend.sent, [])

    def test_file_not_in_library_suggests_a_rescan(self):
        new = os.path.join(self.root, "album1", "new_song.mp3")
        open(new, "wb").close()
        r = self.ops.load_track(1, new)
        self.assertFalse(r["ok"])
        self.assertIn("Rescan", r["error"])
        self.assertEqual(self.backend.sent, [])

    def test_case_twins_are_refused(self):
        a = os.path.join(self.root, "album2", "Twin.mp3")
        b = os.path.join(self.root, "album2", "twin.mp3")
        for p in (a, b):
            open(p, "wb").close()
        self.mixxx.tracks += [Track(a, 10.0, 0, "", "x"), Track(b, 11.0, 0, "", "y")]
        if not os.path.samefile(a, b):  # case-sensitive file system
            r = self.ops.load_track(1, b)
            self.assertFalse(r["ok"])
            self.assertIn("differ only in case", r["error"])

    def test_view_that_never_becomes_tracks_fails_without_loading(self):
        self.mixxx.sidebar = 1000            # far below "Tracks": the climb never gets there
        target = next(t for t in self.order if t.location not in self.mixxx.playlist)
        r = self.ops.load_track(1, target.location)
        self.assertFalse(r["ok"])
        self.assertIn("could not select", r["error"])
        self.assertNotIn("[Channel1]", self.mixxx.loaded)
        self.assertNotIn(("trigger", "[Channel1]", "LoadSelectedTrack", 1.0), self.mixxx.events)

    def test_deck_that_does_not_load_is_an_error(self):
        self.mixxx.refuse_load.add("[Channel4]")
        r = self.ops.load_track(4, self.track(1).location)
        self.assertFalse(r["ok"])
        self.assertIn("did not report a loaded track", r["error"])

    def test_wrong_mixxx_process_is_reported(self):
        self.host.pid_error = "no running Mixxx uses the profile /x"
        r = self.ops.load_track(1, self.track(1).location)
        self.assertFalse(r["ok"])
        self.assertIn("no running Mixxx", r["error"])
        self.assertEqual(self.backend.sent, [])

    def test_old_track_with_ambiguous_duration_lists_candidates(self):
        # two open files share the deck's duration and this process did not load either
        a, b = self.order[0], next(t for t in self.order[1:] if t.duration == self.order[0].duration)
        self.mixxx._load("[Channel1]", a)
        self.mixxx._load("[Channel3]", b)
        r = self.ops.load_track(1, self.track(6).location)
        self.assertTrue(r["ok"], r)
        self.assertIsNone(r["old"]["path"])
        self.assertEqual(sorted(r["old"]["candidates"]), sorted([a.location, b.location]))


class SyncingFakeMixxx(FakeMixxx):
    """Adds Mixxx's tempo reactions: sync_enabled matches the playing deck, rate_ratio sets bpm."""

    def handle(self, kind, group, key, value):
        super().handle(kind, group, key, value)
        if kind != "set" or not group.startswith("[Channel"):
            return
        if key == "sync_enabled" and value == 1.0:
            leader = next((g for g, s in self.state.items() if g.startswith("[Channel") and g != group
                           and s.get("play") == 1.0), None)
            if leader:
                ratio = self.state[leader]["bpm"] / self.state[group]["file_bpm"]
                self.report(group, "rate_ratio", ratio)
                self.report(group, "bpm", self.state[leader]["bpm"])
        elif key == "rate_ratio":
            self.report(group, "bpm", self.state[group]["file_bpm"] * value)


def xf_state(**over):
    import json
    st = json.loads(json.dumps(DEFAULT_STATE))
    st["[Channel1]"].update({"play": 1.0, "bpm": 120.0, "file_bpm": 120.0, "orientation": 0.0})
    st["[Channel2]"].update({"play": 0.0, "bpm": 116.0, "file_bpm": 116.0, "orientation": 2.0})
    st["[Master]"]["crossfader"] = -1.0
    for k, v in over.items():
        g, key = k.split("__")
        st[f"[{g}]"][key] = v
    return st


class CrossfadeTest(unittest.TestCase):
    def make(self, **over):
        tmp = tempfile.mkdtemp(prefix="mml-")
        self.addCleanup(shutil.rmtree, tmp, True)
        self.backend = FakeMidiBackend()
        self.bridge = Bridge(os.path.join(tmp, "b.sock"), self.backend)
        self.backend.open("mixxx-mcp", self.bridge._on_midi)
        self.mixxx = SyncingFakeMixxx(self.backend, xf_state(**over))
        self.mixxx.boot()
        self.sleeps = []
        self.ops = MixxxOps(InProcessClient(self.bridge), sleep=self.sleeps.append, confirm_timeout=0.2)
        return self.ops

    def xf_values(self):
        return [e[3] for e in self.mixxx.sets("[Master]", "crossfader")]

    def test_two_bars_at_120_bpm_take_four_seconds_of_smooth_steps(self):
        r = self.make().crossfade(1, 2, bars=2)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["timing"]["beats"], 8)
        self.assertAlmostEqual(r["timing"]["duration_s"], 4.0)
        self.assertEqual(r["timing"]["steps"], 160)           # 4 s / 25 ms
        self.assertAlmostEqual(sum(self.sleeps), 4.0, delta=0.05)
        xs = self.xf_values()
        self.assertEqual(len(xs), 160)
        diffs = [b - a for a, b in zip([-1.0] + xs, xs)]
        self.assertTrue(all(d > 0 for d in diffs), "monotonic")
        self.assertLessEqual(max(diffs), 0.1 + 1e-4, "at most 5 % of the range per step")
        self.assertEqual(xs[-1], 1.0)
        self.assertEqual(self.mixxx.state["[Master]"]["crossfader"], 1.0)

    def test_sync_lock_start_and_reported_changes(self):
        r = self.make().crossfade(1, 2, bars=1)
        ch = {(c["group"], c["key"]): (c["old"], c["new"]) for c in r["changes"]}
        self.assertEqual(ch[("[Channel2]", "sync_enabled")], (0.0, 1.0))
        self.assertEqual(ch[("[Channel2]", "bpm")], (116.0, 120.0))
        self.assertEqual(ch[("[Channel2]", "play")], (0.0, 1.0))
        self.assertEqual(ch[("[Channel2]", "rate_ratio")][0], 1.0)
        self.assertAlmostEqual(ch[("[Channel2]", "rate_ratio")][1], 120 / 116)
        self.assertEqual(ch[("[Master]", "crossfader")], (-1.0, 1.0))
        self.assertTrue(r["started_to_deck"])
        self.assertEqual(r["sync"], "lock")
        self.assertNotIn("warnings", r)
        # order: tempo first, then start, then the fade
        keys = [e[2] for e in self.mixxx.events]
        self.assertLess(keys.index("sync_enabled"), keys.index("play"))
        self.assertLess(keys.index("play"), keys.index("crossfader"))

    def test_sync_tempo_sets_rate_ratio(self):
        r = self.make().crossfade(1, 2, bars=1, sync="tempo")
        self.assertTrue(r["ok"], r)
        ratio = [e[3] for e in self.mixxx.sets("[Channel2]", "rate_ratio")]
        self.assertEqual(len(ratio), 1)
        self.assertAlmostEqual(ratio[0], 120 / 116, delta=controls.resolution("[Channel2]", "rate_ratio"))
        self.assertEqual(self.mixxx.sets("[Channel2]", "sync_enabled"), [])
        self.assertAlmostEqual(self.mixxx.state["[Channel2]"]["bpm"], 120.0, delta=0.01)

    def test_sync_off_and_no_start(self):
        r = self.make().crossfade(1, 2, bars=1, sync=False, start_to_deck=False)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.mixxx.sets("[Channel2]", "sync_enabled"), [])
        self.assertEqual(self.mixxx.sets("[Channel2]", "play"), [])
        self.assertFalse(r["started_to_deck"])

    def test_deck_2_to_deck_1_moves_left(self):
        r = self.make(Channel1__play=0.0, Channel2__play=1.0, Channel2__bpm=120.0, Channel2__file_bpm=120.0,
                      Master__crossfader=1.0).crossfade(2, 1, bars=1)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.xf_values()[-1], -1.0)

    def test_reversed_crossfader_moves_the_other_way(self):
        ops = self.make(Master__crossfader=1.0)
        self.mixxx.report("[Mixer Profile]", "xFaderReverse", 1.0)
        r = ops.crossfade(1, 2, bars=1)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["crossfader"]["reversed"])
        self.assertEqual((r["crossfader"]["from_side"], r["crossfader"]["to_side"]), (1.0, -1.0))
        self.assertEqual(self.xf_values()[-1], -1.0)
        self.assertNotIn("warnings", r)

    def test_preconditions(self):
        cases = [
            (dict(Channel1__play=0.0), {}, "not playing"),
            (dict(Channel2__track_loaded=0.0), {}, "no track loaded"),
            (dict(Channel1__bpm=0.0), {}, "unknown"),
            (dict(Channel2__file_bpm=0.0), {}, "unknown"),
            (dict(Channel2__file_bpm=140.0, Channel2__bpm=140.0), {}, "differ by 16.7 %"),
            (dict(Channel2__orientation=0.0), {}, "opposite crossfader sides"),
            (dict(Channel2__orientation=1.0), {}, "opposite crossfader sides"),
            ({}, dict(to_deck=1), "must differ"),
            ({}, dict(bars=0), "bars must be"),
            ({}, dict(bars=2.5), "bars must be"),
            ({}, dict(bars=True), "bars must be"),
            ({}, dict(sync="maybe"), "sync must be"),
            (dict(Channel1__bpm=60.0, Channel2__file_bpm=60.0), dict(bars=64), "limit"),
        ]
        for over, kwargs, msg in cases:
            with self.subTest(over=over, kwargs=kwargs):
                ops = self.make(**over)
                args = {"from_deck": 1, "to_deck": 2, "bars": 2, **kwargs}
                r = ops.crossfade(**args)
                self.assertFalse(r["ok"], r)
                self.assertIn(msg, r["error"])
                self.assertEqual(self.mixxx.events, [], "nothing sent on refusal")

    def test_force_allows_distant_tempos(self):
        r = self.make(Channel2__file_bpm=140.0, Channel2__bpm=140.0).crossfade(1, 2, bars=1, sync="off",
                                                                              force=True)
        self.assertTrue(r["ok"], r)

    def test_ten_percent_is_still_allowed(self):
        self.assertTrue(self.make(Channel2__file_bpm=132.0).crossfade(1, 2, bars=1)["ok"])

    def test_same_side_with_fade_volumes_uses_only_the_channel_faders(self):
        r = self.make(Channel2__orientation=0.0, Channel2__volume=0.0).crossfade(1, 2, bars=1, fade_volumes=True)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.xf_values(), [])
        self.assertFalse(r["crossfader"]["used"])
        v_to = [e[3] for e in self.mixxx.sets("[Channel2]", "volume")]
        v_from = [e[3] for e in self.mixxx.sets("[Channel1]", "volume")]
        self.assertEqual(len(v_to), len(v_from))               # lockstep
        self.assertEqual((v_to[-1], v_from[-1]), (1.0, 0.0))

    def test_fade_volumes_with_crossfader_moves_all_three_together(self):
        r = self.make(Channel2__volume=0.2).crossfade(1, 2, bars=1, fade_volumes=True)
        self.assertTrue(r["ok"], r)
        n = len(self.xf_values())
        self.assertEqual(n, len(self.mixxx.sets("[Channel2]", "volume")))
        self.assertEqual(n, len(self.mixxx.sets("[Channel1]", "volume")))

    def test_orientation_unknown_uses_mixxx_defaults(self):
        ops = self.make()
        for g in ("[Channel1]", "[Channel2]"):
            del self.mixxx.state[g]["orientation"]
        from src import protocol
        self.bridge.cache.apply([protocol.Hello("mixxx-mcp", 1)])
        self.mixxx.send_snapshot()
        r = ops.crossfade(1, 2, bars=1)
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["crossfader"]["orientation_reported"])
        self.assertEqual(self.xf_values()[-1], 1.0)

    def test_crossfader_not_on_the_from_side_warns_and_never_jumps(self):
        r = self.make(Master__crossfader=0.0).crossfade(1, 2, bars=1)
        self.assertTrue(r["ok"], r)
        self.assertIn("partly audible", " ".join(r["warnings"]))
        self.assertLessEqual(self.xf_values()[0], 0.1 + 1e-4)

    def test_cancel_stops_the_fade_and_reports_what_changed(self):
        ops = self.make()
        ev = threading.Event()
        ops._sleep = lambda s: (self.sleeps.append(s), len(self.sleeps) >= 10 and ev.set())
        ops.set_cancel_event(ev)
        r = ops.crossfade(1, 2, bars=2)
        self.assertFalse(r["ok"])
        self.assertTrue(r["cancelled"])
        self.assertEqual(r["step"], 10)
        self.assertLess(self.mixxx.state["[Master]"]["crossfader"], -0.8)
        self.assertIn(("[Channel2]", "play"), {(c["group"], c["key"]) for c in r["changes"]})

    def test_to_deck_that_does_not_start_leaves_the_crossfader_alone(self):
        ops = self.make()
        real = self.mixxx.handle

        def no_play(kind, group, key, value):
            if key != "play":
                real(kind, group, key, value)
        self.mixxx.handle = no_play
        r = ops.crossfade(1, 2, bars=1)
        self.assertFalse(r["ok"])
        self.assertIn("did not start", r["error"])
        self.assertEqual(self.xf_values(), [])


if __name__ == "__main__":
    unittest.main()
