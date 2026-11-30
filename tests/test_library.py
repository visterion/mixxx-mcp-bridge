"""library.py: path confinement, library order, the /proc oracle and Mixxx PID discovery."""

import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from collections import Counter
from unittest import mock

from src import library
from src.library import LibraryError, MixxxHost


class ConfineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mml-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "musik")
        os.makedirs(os.path.join(self.root, "album"))
        self.song = os.path.join(self.root, "album", "song.mp3")
        open(self.song, "wb").close()
        open(os.path.join(self.root, "album", "cover.png"), "wb").close()
        self.outside = os.path.join(self.tmp, "secret.mp3")
        open(self.outside, "wb").close()

    def test_absolute_and_relative_paths_inside_the_root(self):
        self.assertEqual(library.confine(self.song, self.root), self.song)
        self.assertEqual(library.confine("album/song.mp3", self.root), self.song)
        self.assertEqual(library.confine(os.path.join(self.root, "album", ".", "song.mp3"), self.root), self.song)

    def test_escapes_are_refused(self):
        for p in ("../secret.mp3", os.path.join(self.root, "..", "secret.mp3"), self.outside,
                  "/etc/passwd", self.root + "-evil/x.mp3"):
            with self.assertRaises(LibraryError, msg=p) as cm:
                library.confine(p, self.root)
            self.assertIn("outside", str(cm.exception))

    def test_symlink_pointing_out_is_refused(self):
        link = os.path.join(self.root, "album", "link.mp3")
        os.symlink(self.outside, link)
        with self.assertRaises(LibraryError) as cm:
            library.confine(link, self.root)
        self.assertIn("outside", str(cm.exception))

    def test_symlink_inside_resolves_to_its_target(self):
        link = os.path.join(self.root, "alias.mp3")
        os.symlink(self.song, link)
        self.assertEqual(library.confine(link, self.root), self.song)

    def test_missing_non_audio_and_bad_values(self):
        with self.assertRaises(LibraryError):
            library.confine("album/nope.mp3", self.root)
        with self.assertRaises(LibraryError) as cm:
            library.confine("album/cover.png", self.root)
        self.assertIn("not an audio file", str(cm.exception))
        with self.assertRaises(LibraryError):
            library.confine("album", self.root)  # a directory
        for bad in ("", "  ", None, 5, "a\0b"):
            with self.assertRaises(LibraryError):
                library.confine(bad, self.root)


class MusicRootTest(unittest.TestCase):
    """The music folder comes from $MIXXX_MCP_MUSIC_ROOT, default ~/Music, read at call time."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mml-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.music = os.path.join(self.tmp, "library")
        os.makedirs(os.path.join(self.music, "artist"))
        self.song = os.path.join(self.music, "artist", "track.wav")
        open(self.song, "wb").close()

    def env(self, **kw):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(library.MUSIC_ROOT_ENV, None)
        os.environ.update(kw)

    def test_env_var_sets_the_root(self):
        self.env(**{library.MUSIC_ROOT_ENV: self.music})
        self.assertEqual(library.default_music_root(), self.music)
        self.assertEqual(library.confine("artist/track.wav"), self.song)
        self.assertEqual(MixxxHost().music_root, self.music)
        self.assertEqual(MixxxHost().confine(self.song), self.song)

    def test_unset_defaults_to_home_music(self):
        self.env(HOME=self.tmp)
        self.assertEqual(library.default_music_root(), os.path.join(self.tmp, "Music"))
        self.assertEqual(MixxxHost().music_root, os.path.join(self.tmp, "Music"))

    def test_empty_env_var_counts_as_unset(self):
        self.env(HOME=self.tmp, **{library.MUSIC_ROOT_ENV: ""})
        self.assertEqual(library.default_music_root(), os.path.join(self.tmp, "Music"))

    def test_tilde_in_the_env_var_is_expanded(self):
        self.env(HOME=self.tmp, **{library.MUSIC_ROOT_ENV: "~/library"})
        self.assertEqual(library.default_music_root(), os.path.join(self.tmp, "library"))

    def test_root_is_read_at_call_time_not_import_time(self):
        host = MixxxHost()   # created before the variable is set
        self.env(HOME=self.tmp)
        self.assertEqual(host.music_root, os.path.join(self.tmp, "Music"))
        os.environ[library.MUSIC_ROOT_ENV] = self.music
        self.assertEqual(host.music_root, self.music)
        self.assertEqual(host.confine("artist/track.wav"), self.song)

    def test_explicit_root_wins_over_the_env_var(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        self.env(**{library.MUSIC_ROOT_ENV: self.music})
        self.assertEqual(MixxxHost(music_root=other).music_root, other)
        with self.assertRaises(LibraryError):
            library.confine(self.song, other)

    def test_files_outside_the_default_root_are_refused_and_the_error_names_the_variable(self):
        self.env(**{library.MUSIC_ROOT_ENV: self.music})
        outside = os.path.join(self.tmp, "elsewhere.wav")
        open(outside, "wb").close()
        with self.assertRaises(LibraryError) as cm:
            library.confine(outside)
        self.assertIn("outside", str(cm.exception))
        self.assertIn("MIXXX_MCP_MUSIC_ROOT", str(cm.exception))

    def test_open_handles_default_root_follows_the_env_var(self):
        self.env(**{library.MUSIC_ROOT_ENV: self.music})
        fd = os.open(self.song, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        self.assertEqual(set(library.open_audio(os.getpid())), {self.song})


class OrderTest(unittest.TestCase):
    def test_sqlite_lower_folds_ascii_only(self):
        self.assertEqual(library.sqlite_lower("ÄBC/Ölz"), "Äbc/Ölz")

    def test_order_matches_mixxx_native_location_sort(self):
        # From a walk over a real library: stems/ sorts before stems_v3/ ('/' 0x2F < '_' 0x5F),
        # upper case sorts as lower case, non-ASCII by UTF-8 bytes after ASCII.
        paths = ["/m/v/stems_v3/a.wav", "/m/v/stems/b.wav", "/m/v/Stems/a.wav", "/m/ä.wav", "/m/z.wav"]
        got = sorted(paths, key=library.sort_key)
        self.assertEqual(got, ["/m/v/Stems/a.wav", "/m/v/stems/b.wav", "/m/v/stems_v3/a.wav",
                               "/m/z.wav", "/m/ä.wav"])

    def test_case_twins(self):
        self.assertEqual(library.case_twins(["/m/A.mp3", "/m/a.mp3", "/m/b.mp3"], "/m/a.mp3"), ["/m/A.mp3"])
        self.assertEqual(library.case_twins(["/m/a.mp3", "/m/b.mp3"], "/m/a.mp3"), [])


def make_db(path, rows):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE track_locations (id INTEGER PRIMARY KEY, location TEXT, fs_deleted INTEGER)")
    con.execute("CREATE TABLE library (id INTEGER PRIMARY KEY, location INTEGER, duration REAL, bpm REAL, "
                "artist TEXT, title TEXT, mixxx_deleted INTEGER)")
    for i, (loc, dur, bpm, mixxx_deleted, fs_deleted) in enumerate(rows, 1):
        con.execute("INSERT INTO track_locations VALUES (?, ?, ?)", (i, loc, fs_deleted))
        con.execute("INSERT INTO library VALUES (?, ?, ?, ?, ?, ?, ?)", (i, i, dur, bpm, "A", f"t{i}", mixxx_deleted))
    con.commit()
    con.close()


class ReadLibraryTest(unittest.TestCase):
    def test_reads_visible_rows_in_view_order(self):
        tmp = tempfile.mkdtemp(prefix="mml-")
        self.addCleanup(shutil.rmtree, tmp, True)
        db = os.path.join(tmp, "mixxxdb.sqlite")
        make_db(db, [("/m/b.mp3", 43.677, 112.0, 0, 0), ("/m/A.wav", 36.68, 0, 0, 0),
                     ("/m/hidden.mp3", 1.0, 0, 1, 0), ("/m/missing.mp3", 1.0, 0, 0, 1)])
        tracks = library.read_library(db)
        self.assertEqual([t.location for t in tracks], ["/m/A.wav", "/m/b.mp3"])
        self.assertEqual((tracks[1].duration, tracks[1].bpm, tracks[1].title), (43.677, 112.0, "t1"))
        before = os.stat(db).st_mtime_ns
        library.read_library(db)
        self.assertEqual(os.stat(db).st_mtime_ns, before, "read-only")

    def test_missing_db(self):
        with self.assertRaises(LibraryError):
            library.read_library("/nonexistent/mixxxdb.sqlite")

    def test_search_debounce_from_mixxx_cfg(self):
        tmp = tempfile.mkdtemp(prefix="mml-")
        self.addCleanup(shutil.rmtree, tmp, True)
        self.assertEqual(library.search_debounce_ms(tmp), 300)
        with open(os.path.join(tmp, "mixxx.cfg"), "w") as f:
            f.write("[Config]\nSearchDebouncingTimeoutMillis 5\n\n[Library]\nRescanOnStartup 0\n"
                    "SearchDebouncingTimeoutMillis 750\n")
        self.assertEqual(library.search_debounce_ms(tmp), 750)


class FakeProc:
    """A /proc look-alike: <root>/<pid>/{comm,fd/,maps,stat} and <root>/stat."""

    def __init__(self, tmp, btime=1_800_000_000):
        self.root = os.path.join(tmp, "proc")
        os.makedirs(self.root)
        with open(os.path.join(self.root, "stat"), "w") as f:
            f.write(f"cpu  1 2 3\nbtime {btime}\nprocesses 5\n")
        self.btime = btime

    def add(self, pid, comm, fds=(), maps=(), start_s=100.0):
        d = os.path.join(self.root, str(pid))
        os.makedirs(os.path.join(d, "fd"))
        with open(os.path.join(d, "comm"), "w") as f:
            f.write(comm + "\n")
        for i, target in enumerate(fds, 3):
            os.symlink(target, os.path.join(d, "fd", str(i)))
        with open(os.path.join(d, "maps"), "w") as f:
            for i, path in enumerate(maps):
                f.write(f"7f00{i:04x}0000-7f00{i:04x}1000 r--s 00000000 fc:07 123   {path}\n")
            f.write("7fff0000-7fff1000 rw-p 00000000 00:00 0      [stack]\n")
        ticks = int(start_s * os.sysconf("SC_CLK_TCK"))
        fields = ["S"] + ["0"] * 18 + [str(ticks)] + ["0"] * 10
        with open(os.path.join(d, "stat"), "w") as f:
            f.write(f"{pid} ({comm} with) spaces) " + " ".join(fields) + "\n")


class ProcOracleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mml-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.proc = FakeProc(self.tmp)
        self.live = os.path.join(self.tmp, "live")
        self.test = os.path.join(self.tmp, "test")
        for p in (self.live, self.test):
            os.makedirs(p)
            open(os.path.join(p, "mixxxdb.sqlite"), "w").close()
        self.music = os.path.join(self.tmp, "musik")
        os.makedirs(self.music)

    def test_pid_is_the_mixxx_holding_this_profiles_db(self):
        self.proc.add(100, "mixxx", fds=[os.path.join(self.live, "mixxxdb.sqlite")])
        self.proc.add(200, "mixxx", fds=["/dev/null", os.path.join(self.test, "mixxxdb.sqlite")])
        self.proc.add(300, "python3", fds=[os.path.join(self.test, "mixxxdb.sqlite")])  # e.g. sqlite3 reader
        self.assertEqual(MixxxHost(self.test, self.music, self.proc.root).pid(), 200)
        self.assertEqual(MixxxHost(self.live, self.music, self.proc.root).pid(), 100)

    def test_no_or_several_processes(self):
        with self.assertRaises(LibraryError) as cm:
            MixxxHost(self.test, self.music, self.proc.root).pid()
        self.assertIn("MIXXX_MCP_SETTINGS_PATH", str(cm.exception))
        db = os.path.join(self.test, "mixxxdb.sqlite")
        self.proc.add(1, "mixxx", fds=[db])
        self.proc.add(2, "mixxx", fds=[db])
        with self.assertRaises(LibraryError) as cm:
            MixxxHost(self.test, self.music, self.proc.root).pid()
        self.assertIn("several", str(cm.exception))

    def test_permission_denied_is_named(self):
        self.proc.add(100, "mixxx", fds=[os.path.join(self.test, "mixxxdb.sqlite")])
        fd_dir = os.path.join(self.proc.root, "100", "fd")
        real_listdir = os.listdir

        def listdir(path):
            if path == fd_dir:
                raise PermissionError(13, "Permission denied", path)
            return real_listdir(path)
        library.os.listdir = listdir
        try:
            with self.assertRaises(LibraryError) as cm:
                MixxxHost(self.test, self.music, self.proc.root).pid()
            self.assertIn("permission denied", str(cm.exception))
            self.assertIn("[100]", str(cm.exception))
            with self.assertRaises(LibraryError) as cm:
                library.open_handles(100, self.music, self.proc.root)
            self.assertIn("permission denied", str(cm.exception))
        finally:
            library.os.listdir = real_listdir

    def test_process_started_after_the_hello_is_rejected(self):
        self.proc.add(100, "mixxx", fds=[os.path.join(self.test, "mixxxdb.sqlite")], start_s=500.0)
        host = MixxxHost(self.test, self.music, self.proc.root)
        started = library.process_start_time(100, self.proc.root)
        self.assertAlmostEqual(started, self.proc.btime + 500.0, places=1)
        self.assertEqual(host.pid(hello_ts=started + 10), 100)
        with self.assertRaises(LibraryError) as cm:
            host.pid(hello_ts=started - 60)
        self.assertIn("started after", str(cm.exception))

    def test_open_audio_counts_fds_and_maps_under_the_root_only(self):
        wav = os.path.join(self.music, "a.wav")
        mp3 = os.path.join(self.music, "b c.mp3")
        self.proc.add(100, "mixxx", fds=[wav, wav, "/tmp/other.wav", os.path.join(self.tmp, "musik-x", "z.mp3")],
                      maps=[mp3, mp3, "/usr/lib/libmad.so", mp3 + " (deleted)"])
        self.assertEqual(library.open_audio(100, self.music, self.proc.root), Counter({wav: 2, mp3: 2}))

    def test_handles_and_new_paths(self):
        wav = os.path.join(self.music, "a.wav")
        mp3 = os.path.join(self.music, "b.mp3")
        self.proc.add(100, "mixxx", fds=[wav, "/tmp/x.wav"], maps=[mp3])
        h = library.open_handles(100, self.music, self.proc.root)
        self.assertEqual(sorted(h.values()), [wav, mp3])
        self.assertEqual({k[0] for k in h}, {"fd", "map"})
        # same count, but the analyzer closed fd 3 while a deck opened fd 9: a new handle
        after = {k: v for k, v in h.items() if k != ("fd", "3")}
        after[("fd", "9")] = wav
        self.assertEqual(library.new_paths(h, after), {wav})
        self.assertEqual(library.new_paths(h, h), set())
        # a reused fd number now pointing to another file is new as well
        self.assertEqual(library.new_paths({("fd", "3"): mp3}, {("fd", "3"): wav}), {wav})

    def test_open_audio_of_a_gone_process(self):
        with self.assertRaises(LibraryError):
            library.open_audio(999, self.music, self.proc.root)

    def test_real_proc_self(self):
        # The parser works on the real /proc as well (this process maps no music files).
        self.assertEqual(library.open_audio(os.getpid(), self.music), Counter())
        self.assertLess(abs(library.process_start_time(os.getpid()) - time.time()), 24 * 3600)


if __name__ == "__main__":
    unittest.main()
