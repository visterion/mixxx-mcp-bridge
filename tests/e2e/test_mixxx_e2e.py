"""Headless end-to-end test against a real Mixxx 2.5.6 (skipped unless MIXXX_E2E=1).

    MIXXX_E2E=1 MIXXX_MCP_MUSIC_ROOT=~/Music \\
        MIXXX_E2E_TRACK1=artist/one.mp3 MIXXX_E2E_TRACK2=artist/two.wav \\
        .venv/bin/python -m unittest tests.e2e.test_mixxx_e2e -v

Environment:
- MIXXX_E2E=1                 enables the test.
- MIXXX_MCP_MUSIC_ROOT        the music folder (default ~/Music); must hold both tracks.
- MIXXX_E2E_TRACK1 / _TRACK2  two audio files, paths relative to the music folder (required;
  the test is skipped when either is unset). Pick two whose analysed tempos differ by a few
  percent (but less than 10 %), so that sync has something to do and stays within
  crossfade's limit; one MP3 (memory-mapped by MAD: the /proc maps oracle) and one WAV
  (libsndfile keeps an fd: the /proc fd oracle) exercise both ways load_track verifies a load.
- MIXXX_E2E_BASE              scratch directory. Unset: a private temporary directory
  (tempfile.mkdtemp, mode 0700) is created and removed again after a passing run (kept
  for inspection after a failure). Set: it is created with mode 0700 if missing and
  must be a real directory (not a symlink) owned by you with no group/other access
  (mode & 0o077 == 0), otherwise the test is skipped with that reason. It is never
  removed.

The test needs Xvfb, mixxx, pactl (PipeWire or PulseAudio) and unshare on PATH, and it needs
root: Mixxx runs in a private mount namespace (`unshare -m`, which needs CAP_SYS_ADMIN) in which
the music folder is read-only. Without that permission the test is skipped with a clear reason.
It runs with the current environment (XDG_RUNTIME_DIR must point at the audio server's runtime
dir).

What it sets up (and removes again):
- Xvfb on DISPLAY :97 (refuses to run if :97 is taken).
- A temporary PipeWire null sink `mixxx-e2e-null-<pid>`; the test profile's
  soundconfig.xml names it, so Mixxx's output never reaches your real output
  device (Mixxx does not fall back to another device when the named one is
  missing). The test sink must never become the default sink; it is removed
  by name.
- A fresh profile in <scratch directory>/e2e-profile: mixxx.cfg with the
  controller enabled for the test port, the repo's mapping and script copied
  into controllers/, and mixxxdb.sqlite seeded with the library root
  (the music folder; no first-run dialog). The DB, analysis data and
  logs stay inside the profile.
- The bridge on its own ALSA port name `mixxx-mcp-e2e` and a socket in the
  run folder (a live bridge keeps the port name `mixxx-mcp`).
- Mixxx, started after the bridge, in a private mount namespace in which the
  music folder is bind-mounted read-only (no writes there are possible).
A Mixxx you already run (for example on ~/.mixxx) is not touched: the tools
find the test Mixxx by its profile (MixxxHost(settings_path=PROFILE)).

Leftovers of an earlier run that was killed before its teardown are cleaned up
only when they belong to the same scratch directory and to you: a Mixxx whose
--settings-path or a bridge whose --socket lies inside it, and test null sinks
whose pid is gone. A leftover Xvfb or ALSA port of another run is never
killed; the test skips and says so.

Steps: wait for the controller hello, load two different tracks into decks 1
and 2 through the library walk, wait for analysis (BPM), beatjump on a loaded
deck, play deck 1, crossfade 2 bars with sync, read the state back.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from src import library
from src.client import BridgeClient
from src.library import MixxxHost
from src.ops import MixxxOps

REPO = Path(__file__).resolve().parents[2]
MUSIC_ROOT = library.default_music_root()
TEMP_BASE_PREFIX = "mixxx-mcp-e2e-"
# The scratch directory and what lives in it; set by use_base() in setUpClass.
BASE: Path | None = None
PROFILE: Path | None = None
RUN: Path | None = None
DISPLAY = ":97"
X_LOCK = Path(f"/tmp/.X{DISPLAY[1:]}-lock")
PORT = "mixxx-mcp-e2e"
SINK_PREFIX = "mixxx-e2e-null-"
SINK = f"{SINK_PREFIX}{os.getpid()}"
XVFB_ARGV = ["Xvfb", DISPLAY, "-screen", "0", "1600x900x24", "-nolisten", "tcp"]
ENV_PW = dict(os.environ)
# Two tracks relative to the music folder, no default (see the module docstring for what to pick).
TRACK1 = os.environ.get("MIXXX_E2E_TRACK1", "")
TRACK2 = os.environ.get("MIXXX_E2E_TRACK2", "")

ENABLED = os.environ.get("MIXXX_E2E") == "1"


def prepare_base() -> tuple[Path, bool]:
    """The scratch directory: (path, created_here). Skips the test when it is not safe.

    Unset MIXXX_E2E_BASE: a fresh private (0700) temporary directory. Set: the directory is
    created with mode 0700 if missing; it must be a real directory (lstat, so no symlink)
    owned by the current user with no group/other permission bits, because the profile, the
    bridge socket and the logs live there and a shared predictable path invites symlink attacks.
    """
    configured = os.environ.get("MIXXX_E2E_BASE")
    if not configured:
        return Path(tempfile.mkdtemp(prefix=TEMP_BASE_PREFIX)), True
    base = Path(os.path.expanduser(configured))
    try:
        os.mkdir(base, 0o700)
    except FileExistsError:
        pass
    except OSError as e:
        raise unittest.SkipTest(f"cannot create MIXXX_E2E_BASE {base}: {e}") from None
    try:
        st = os.lstat(base)
    except OSError as e:
        raise unittest.SkipTest(f"cannot inspect MIXXX_E2E_BASE {base}: {e}") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise unittest.SkipTest(f"MIXXX_E2E_BASE {base} is not a real directory (symlinks are refused)")
    if st.st_uid != os.getuid():
        raise unittest.SkipTest(f"MIXXX_E2E_BASE {base} is not owned by the current user")
    if st.st_mode & 0o077:
        raise unittest.SkipTest(f"MIXXX_E2E_BASE {base} is accessible by group/others "
                                f"(mode {stat.S_IMODE(st.st_mode):04o}); chmod 700 it")
    return base, False


def check_mount_namespace() -> None:
    """Skip unless this user may create a mount namespace (`unshare -m` needs root)."""
    try:
        ok = subprocess.run(["unshare", "-m", "true"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    if not ok:
        raise unittest.SkipTest("e2e needs permission to create a mount namespace (run as root)")


def check_audio_server() -> None:
    """Skip unless pactl can reach an audio server (PipeWire or PulseAudio)."""
    try:
        ok = subprocess.run(["pactl", "info"], env=ENV_PW, capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    if not ok:
        raise unittest.SkipTest("pactl cannot reach an audio server (XDG_RUNTIME_DIR must point at its "
                                "runtime directory)")


def use_base(base: Path) -> None:
    global BASE, PROFILE, RUN
    BASE, PROFILE, RUN = base, base / "e2e-profile", base / "e2e-run"


def log(msg: str) -> None:
    print(f"[e2e {time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def show(title: str, obj) -> None:
    log(f"{title}: {json.dumps(obj, sort_keys=True, default=str)}")


def pactl(*args: str) -> str:
    return subprocess.run(["pactl", *args], env=ENV_PW, check=True, capture_output=True, text=True).stdout.strip()


MIXXX_CFG = """[Config]
show_menubar_hint 0
InhibitScreensaver 0

[Direct Rendering]
Warned yes

[Controller]
{port} 1

[ControllerPreset]
{port} {xml}

[Library]
RescanOnStartup 1
SyncTrackMetadataExport 0
SeratoMetadataExport 0
SearchDebouncingTimeoutMillis 300
"""

SOUNDCONFIG = """<!DOCTYPE SoundManagerConfig>
<SoundManagerConfig api="PulseAudio" samplerate="48000" latency="5" sync_buffers="2" force_network_clock="0" deck_count="4">
 <SoundDevice name="{sink}" portAudioIndex="0">
  <output type="Master" index="0" channel="0" channel_count="2"/>
 </SoundDevice>
</SoundManagerConfig>
"""

RUN_MIXXX = r"""
mount --bind "$1" "$1" && mount -o remount,bind,ro "$1" || exit 99
exec mixxx --settings-path "$2" --controller-debug --log-level debug --log-flush-level debug
"""


class PrepareBaseTest(unittest.TestCase):
    """The scratch-directory rules (always run; they need no Mixxx)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mml-base-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def env(self, **kw):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("MIXXX_E2E_BASE", None)
        os.environ.update(kw)

    def test_unset_creates_a_private_temporary_directory(self):
        self.env()
        base, created = prepare_base()
        self.addCleanup(shutil.rmtree, base, True)
        self.assertTrue(created)
        self.assertTrue(base.name.startswith(TEMP_BASE_PREFIX))
        self.assertEqual(stat.S_IMODE(os.lstat(base).st_mode), 0o700)
        other, _ = prepare_base()   # a fresh directory every time
        self.addCleanup(shutil.rmtree, other, True)
        self.assertNotEqual(other, base)

    def test_missing_directory_is_created_with_mode_0700(self):
        base = os.path.join(self.tmp, "scratch")
        self.env(MIXXX_E2E_BASE=base)
        path, created = prepare_base()
        self.assertEqual((str(path), created), (base, False))
        self.assertEqual(stat.S_IMODE(os.lstat(base).st_mode), 0o700)

    def test_existing_private_directory_is_accepted(self):
        base = os.path.join(self.tmp, "mine")
        os.mkdir(base, 0o700)
        os.chmod(base, 0o700)
        self.env(MIXXX_E2E_BASE=base)
        self.assertEqual(prepare_base(), (Path(base), False))

    def test_group_or_other_access_is_refused(self):
        for mode in (0o750, 0o705, 0o755, 0o777):
            base = os.path.join(self.tmp, f"open-{mode:o}")
            os.mkdir(base)
            os.chmod(base, mode)
            self.env(MIXXX_E2E_BASE=base)
            with self.assertRaises(unittest.SkipTest, msg=oct(mode)) as cm:
                prepare_base()
            self.assertIn("group/others", str(cm.exception))

    def test_symlink_is_refused_even_to_a_private_directory(self):
        real = os.path.join(self.tmp, "real")
        os.mkdir(real, 0o700)
        link = os.path.join(self.tmp, "link")
        os.symlink(real, link)
        self.env(MIXXX_E2E_BASE=link)
        with self.assertRaises(unittest.SkipTest) as cm:
            prepare_base()
        self.assertIn("not a real directory", str(cm.exception))

    def test_dangling_symlink_is_refused(self):
        link = os.path.join(self.tmp, "dangling")
        os.symlink(os.path.join(self.tmp, "nowhere"), link)
        self.env(MIXXX_E2E_BASE=link)
        with self.assertRaises(unittest.SkipTest):
            prepare_base()
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "nowhere")))

    def test_a_file_is_refused(self):
        path = os.path.join(self.tmp, "file")
        open(path, "w").close()
        os.chmod(path, 0o600)
        self.env(MIXXX_E2E_BASE=path)
        with self.assertRaises(unittest.SkipTest) as cm:
            prepare_base()
        self.assertIn("not a real directory", str(cm.exception))

    def test_directory_of_another_user_is_refused(self):
        base = os.path.join(self.tmp, "theirs")
        os.mkdir(base, 0o700)
        self.env(MIXXX_E2E_BASE=base)
        with mock.patch.object(os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaises(unittest.SkipTest) as cm:
                prepare_base()
        self.assertIn("not owned", str(cm.exception))

    def test_uncreatable_directory_is_a_skip_with_the_reason(self):
        self.env(MIXXX_E2E_BASE=os.path.join(self.tmp, "no", "such", "parent"))
        with self.assertRaises(unittest.SkipTest) as cm:
            prepare_base()
        self.assertIn("cannot create", str(cm.exception))


class LeftoverCleanupTest(unittest.TestCase):
    """What the leftover cleanup may touch (always runs; nothing is killed)."""

    def setUp(self):
        saved = dict(BASE=BASE, PROFILE=PROFILE, RUN=RUN)
        self.addCleanup(lambda: globals().update(saved))
        use_base(Path("/scratch/mixxx-mcp-e2e-abc"))

    def test_mixxx_is_matched_by_a_settings_path_inside_the_scratch_directory(self):
        base = "/scratch/mixxx-mcp-e2e-abc"
        for exe in ("mixxx", "/usr/bin/mixxx"):
            self.assertTrue(_leftover([exe, "--settings-path", f"{base}/e2e-profile", "--controller-debug"]))
        self.assertFalse(_leftover(["mixxx", "--settings-path", "/scratch/mixxx-mcp-e2e-abcd/e2e-profile"]))
        self.assertFalse(_leftover(["mixxx", "--settings-path", "/scratch/other/e2e-profile"]))
        self.assertFalse(_leftover(["mixxx", "--settings-path", f"{base}/../elsewhere"]))
        self.assertFalse(_leftover(["/usr/bin/mixxx"]))                     # a desktop Mixxx
        self.assertFalse(_leftover(["mixxx", "--settings-path"]))            # flag without a value

    def test_bridge_needs_the_e2e_port_and_a_socket_inside_the_scratch_directory(self):
        base = "/scratch/mixxx-mcp-e2e-abc"
        argv = ["/venv/bin/python", "-m", "src.bridge", "--port-name", PORT, "--socket", f"{base}/e2e-run/b.sock"]
        self.assertTrue(_leftover(argv))
        self.assertFalse(_leftover(["/venv/bin/python", "-m", "src.bridge"]))   # a live bridge
        self.assertFalse(_leftover(argv[:-1] + ["/run/user/1000/mixxx-mcp-bridge.sock"]))
        self.assertFalse(_leftover(argv[:4] + ["mixxx-mcp"] + argv[5:]))     # other port name

    def test_xvfb_and_unrelated_processes_are_never_matched(self):
        self.assertFalse(_leftover(XVFB_ARGV))
        self.assertFalse(_leftover(["bash", "-c", "echo", "/scratch/mixxx-mcp-e2e-abc"]))
        self.assertFalse(_leftover([]))

    def test_nothing_matches_without_a_scratch_directory(self):
        globals().update(BASE=None, PROFILE=None, RUN=None)
        self.assertFalse(_leftover(["mixxx", "--settings-path", "/scratch/mixxx-mcp-e2e-abc/e2e-profile"]))

    def test_only_processes_of_the_current_user_qualify(self):
        self.assertTrue(_owned_by_me(os.getpid()))
        with mock.patch.object(os, "getuid", return_value=os.getuid() + 1):
            self.assertFalse(_owned_by_me(os.getpid()))
        self.assertFalse(_owned_by_me(4194303))   # no such process

    def test_only_sinks_of_dead_test_processes_are_stale(self):
        self.assertFalse(_sink_is_stale(f"{SINK_PREFIX}{os.getpid()}"))
        self.assertTrue(_sink_is_stale(f"{SINK_PREFIX}4194303"))
        self.assertFalse(_sink_is_stale(f"{SINK_PREFIX}notapid"))

    def test_a_process_we_may_not_signal_does_not_break_the_cleanup(self):
        cmdline = b"\0".join([b"mixxx", b"--settings-path", b"/scratch/mixxx-mcp-e2e-abc/e2e-profile"]) + b"\0"
        this = sys.modules[__name__]
        with mock.patch.object(os, "listdir", return_value=["4194303"]), \
                mock.patch.object(Path, "read_bytes", return_value=cmdline), \
                mock.patch.object(this, "_owned_by_me", return_value=True), \
                mock.patch.object(this, "unload_test_sinks"), \
                mock.patch.object(this, "log"), \
                mock.patch.object(os, "kill", side_effect=PermissionError(1, "not permitted")) as kill:
            cleanup_leftovers()
        kill.assert_called_once_with(4194303, signal.SIGTERM)


class MountNamespaceCheckTest(unittest.TestCase):
    """The preflight that turns a missing CAP_SYS_ADMIN into a clear skip (always runs)."""

    def run_check(self, **kw):
        with mock.patch.object(subprocess, "run", **kw) as run:
            check_mount_namespace()
        return run

    def test_passes_when_unshare_succeeds(self):
        run = self.run_check(return_value=subprocess.CompletedProcess([], 0))
        self.assertEqual(run.call_args.args[0], ["unshare", "-m", "true"])

    def test_audio_server_check(self):
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            check_audio_server()
        self.assertEqual(run.call_args.args[0], ["pactl", "info"])
        for kw in (dict(return_value=subprocess.CompletedProcess([], 1)), dict(side_effect=OSError("no pactl"))):
            with mock.patch.object(subprocess, "run", **kw), self.assertRaises(unittest.SkipTest) as cm:
                check_audio_server()
            self.assertIn("audio server", str(cm.exception))

    def test_skips_with_the_reason_when_unshare_is_not_permitted(self):
        for kw in (dict(return_value=subprocess.CompletedProcess([], 1)),
                   dict(side_effect=OSError("no unshare")),
                   dict(side_effect=subprocess.TimeoutExpired("unshare", 10))):
            with self.assertRaises(unittest.SkipTest, msg=str(kw)) as cm:
                self.run_check(**kw)
            self.assertEqual(str(cm.exception),
                             "e2e needs permission to create a mount namespace (run as root)")


@unittest.skipUnless(ENABLED, "set MIXXX_E2E=1 to run the headless Mixxx end-to-end test")
class MixxxEndToEnd(unittest.TestCase):
    procs: dict
    module_id: str | None = None

    # ── setup / teardown ─────────────────────────────────────────────────
    @classmethod
    def setUpClass(cls):
        if not TRACK1 or not TRACK2:
            raise unittest.SkipTest("set MIXXX_E2E_TRACK1 and MIXXX_E2E_TRACK2 to two audio files "
                                    "relative to the music folder (MIXXX_MCP_MUSIC_ROOT, default ~/Music)")
        if not os.path.isdir(MUSIC_ROOT):
            raise unittest.SkipTest(f"music folder {MUSIC_ROOT} does not exist (set MIXXX_MCP_MUSIC_ROOT)")
        for tool in ("Xvfb", "mixxx", "pactl", "unshare"):
            if shutil.which(tool) is None:
                raise unittest.SkipTest(f"{tool} not installed")
        check_mount_namespace()
        check_audio_server()
        base, cls.base_is_temp = prepare_base()
        use_base(base)
        cls.passed = False
        try:
            holder = _x_lock_holder()
            if holder is not None:   # before any cleanup: do not disturb a run that is in progress
                raise unittest.SkipTest(f"DISPLAY {DISPLAY} is in use by pid {holder} (another e2e run? "
                                        f"stop a leftover Xvfb of an earlier run by hand)")
            cleanup_leftovers()  # from a run that was killed before its teardown
            if X_LOCK.exists():
                raise unittest.SkipTest(f"DISPLAY {DISPLAY} is in use ({X_LOCK} exists)")
            if PORT in (library_ports() or set()):
                raise unittest.SkipTest(f"an ALSA port named {PORT} already exists (a leftover bridge "
                                        f"of another run?)")
        except BaseException:   # a skip or an error before anything was started: no scratch dir to keep
            cls._remove_temp_base()
            raise
        log(f"scratch directory {BASE}" + (" (temporary)" if cls.base_is_temp else ""))
        cls.procs = {}
        cls.default_sink = pactl("get-default-sink")
        try:
            cls._start()
        except BaseException as start_error:
            try:
                cls._stop()
            except Exception as stop_error:  # noqa: BLE001 - report it, but keep the start error
                log(f"teardown after a failed start also failed: {stop_error}")
            if cls.base_is_temp:
                log(f"kept {BASE} for inspection")
            raise start_error

    @classmethod
    def _remove_temp_base(cls):
        """Remove the scratch directory, only when this run created it (never a configured one)."""
        if getattr(cls, "base_is_temp", False) and BASE is not None:
            shutil.rmtree(BASE, ignore_errors=True)

    @classmethod
    def _start(cls):
        if RUN.exists():
            shutil.rmtree(RUN)
        RUN.mkdir(parents=True)
        cls.socket = str(RUN / "bridge.sock")

        # 1. temporary null sink
        cls.module_id = pactl("load-module", "module-null-sink", f"sink_name={SINK}",
                              f"sink_properties=device.description={SINK}")
        log(f"null sink {SINK} = module {cls.module_id}; default sink {cls.default_sink}")
        cls._check_default_sink("after creating the test sink")

        # 2. fresh profile
        if PROFILE.exists():
            shutil.rmtree(PROFILE)
        (PROFILE / "controllers").mkdir(parents=True)
        for name in ("mixxx-mcp.js", "mixxx-mcp.midi.xml"):
            shutil.copy(REPO / name, PROFILE / "controllers" / name)
        (PROFILE / "mixxx.cfg").write_text(MIXXX_CFG.format(
            port=PORT, xml=PROFILE / "controllers" / "mixxx-mcp.midi.xml"))
        (PROFILE / "soundconfig.xml").write_text(SOUNDCONFIG.format(sink=SINK))
        con = sqlite3.connect(PROFILE / "mixxxdb.sqlite")
        con.execute("CREATE TABLE directories (directory TEXT UNIQUE)")
        con.execute("INSERT INTO directories VALUES (?)", (MUSIC_ROOT,))
        con.commit()
        con.close()

        # 3. Xvfb
        cls._spawn("xvfb", XVFB_ARGV)
        wait(lambda: subprocess.run(["xdpyinfo", "-display", DISPLAY], capture_output=True).returncode == 0,
             10, "Xvfb did not come up")

        # 4. bridge (before Mixxx: Mixxx opens controllers only at start-up)
        cls._spawn("bridge", [sys.executable, "-m", "src.bridge", "--port-name", PORT, "--socket", cls.socket,
                              "--log-level", "INFO"], cwd=REPO)
        cls.client = BridgeClient(cls.socket)
        wait(lambda: _ping(cls.client) is not None, 10, "bridge did not answer")

        # 5. Mixxx, music folder read-only in a private mount namespace
        env = {**ENV_PW, "DISPLAY": DISPLAY}
        cls._spawn("mixxx", ["unshare", "-m", "--propagation", "private", "bash", "-c", RUN_MIXXX, "run-mixxx",
                             MUSIC_ROOT, str(PROFILE)], env=env)
        cls.ops = MixxxOps(cls.client, host=MixxxHost(str(PROFILE)))
        wait(lambda: (_ping(cls.client) or {}).get("connected"), 90, "controller never said hello")
        log("controller connected: " + json.dumps(cls.ops.bridge_status()))
        # first run: Mixxx scans the library (about a second for a small one)
        wait(lambda: len(_tracks()) >= 2 and Path(MUSIC_ROOT, TRACK2).resolve().as_posix()
             in {t.location for t in _tracks()}, 60, "library scan did not finish")
        time.sleep(2.0)

    @classmethod
    def _spawn(cls, name, argv, **kw):
        with open(RUN / f"{name}.log", "wb") as out:  # the child keeps its own copy of the fd
            cls.procs[name] = subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT,
                                               start_new_session=True, **kw)
        log(f"started {name} pid {cls.procs[name].pid}")

    @classmethod
    def _check_default_sink(cls, when):
        """The test sink must never be the default sink (checked while it exists)."""
        default = pactl("get-default-sink")
        if default == SINK:
            raise AssertionError(f"the test sink {SINK} became the default sink ({when})")
        if default != getattr(cls, "default_sink", default):
            # some other application switched the default sink; not our doing
            log(f"info: default sink is now {default} (was {cls.default_sink}) {when}")

    @classmethod
    def _stop(cls):
        failures = []
        if cls.module_id:
            try:
                cls._check_default_sink("before teardown")
            except AssertionError as e:
                failures.append(str(e))  # raised after the teardown, which must always complete
        for name in ("mixxx", "bridge", "xvfb"):
            p = cls.procs.get(name) if hasattr(cls, "procs") else None
            if p is None or p.poll() is not None:
                continue
            p.send_signal(signal.SIGTERM)
            try:
                p.wait(15)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(5)
            log(f"stopped {name} (exit {p.returncode})")
        if cls.module_id:
            # unload by our sink name, never by a bare id: module ids are reused (other
            # applications create and remove their own null sinks)
            unload_test_sinks(lambda name: name == SINK)
            cls.module_id = None
        left = PORT in (library_ports() or set())
        sinks = pactl("list", "short", "sinks")
        log(f"cleanup: test ALSA port left={left}, test sink left={SINK in sinks}, "
            f"default sink={pactl('get-default-sink')}")
        if left or SINK in sinks:
            failures.append("e2e cleanup incomplete (ALSA port or null sink left)")
        if failures:
            raise AssertionError("; ".join(failures))

    @classmethod
    def tearDownClass(cls):
        cls._stop()
        if cls.passed:
            cls._remove_temp_base()
        elif cls.base_is_temp:
            log(f"kept {BASE} for inspection")

    # ── helpers ──────────────────────────────────────────────────────────
    def deck(self, n):
        return self.ops.get_deck_state(n)["state"]

    def wait_state(self, n, key, pred, timeout, what):
        wait(lambda: pred(self.deck(n).get(key)), timeout, what)
        return self.deck(n).get(key)

    # ── the scenario ─────────────────────────────────────────────────────
    def test_load_play_beatjump_crossfade(self):
        ops = self.ops
        lib = {t.location: t for t in _tracks()}
        p1 = os.path.realpath(os.path.join(MUSIC_ROOT, TRACK1))
        p2 = os.path.realpath(os.path.join(MUSIC_ROOT, TRACK2))
        self.assertNotEqual(p1, p2)
        self.assertIn(p1, lib)
        self.assertIn(p2, lib)
        self.assertTrue(ops.bridge_status()["connected"])

        # load two tracks
        r1 = ops.load_track(1, TRACK1)
        show("load_track(1)", r1)
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(r1["new"]["path"], p1)
        r2 = ops.load_track(2, p2)
        show("load_track(2)", r2)
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r2["new"]["path"], p2)
        for n, p in ((1, p1), (2, p2)):
            st = self.deck(n)
            self.assertEqual(st["track_loaded"], 1.0)
            self.assertAlmostEqual(st["duration"], lib[p].duration, delta=0.05)
        self.assertEqual(ops.get_all_state()["state"]["[PreviewDeck1]"]["track_loaded"], 0.0)

        # analysis gives the BPMs
        bpm1 = self.wait_state(1, "file_bpm", lambda v: (v or 0) > 0, 120, "deck 1 never got a BPM")
        bpm2 = self.wait_state(2, "file_bpm", lambda v: (v or 0) > 0, 120, "deck 2 never got a BPM")
        log(f"file_bpm deck1={bpm1} deck2={bpm2}")

        # beatjump on a loaded (paused) deck: +4 beats moves playposition by 4*60/bpm seconds
        dur = self.deck(1)["duration"]
        pos0 = self.deck(1)["playposition"]
        bj = ops.beatjump(1, 4)
        show("beatjump(1, +4)", bj)
        self.assertTrue(bj["ok"], bj)
        expect = pos0 + 4 * 60 / bpm1 / dur
        pos1 = self.wait_state(1, "playposition", lambda v: v is not None and abs(v - expect) < 0.01, 3,
                               "beatjump +4 did not move deck 1")
        bj = ops.beatjump(1, -4)
        self.assertTrue(bj["ok"], bj)
        pos2 = self.wait_state(1, "playposition", lambda v: v is not None and abs(v - pos0) < 0.01, 3,
                               "beatjump -4 did not move deck 1 back")
        log(f"beatjump playposition {pos0:.5f} -> {pos1:.5f} (expected {expect:.5f}) -> {pos2:.5f}")

        # play deck 1, crossfader on deck 1's side
        show("set_crossfader(-1)", ops.set_crossfader(-1.0, ramp_ms=300))
        play = ops.play(1)
        show("play(1)", play)
        self.assertTrue(play["confirmed"], play)

        refused = ops.load_track(1, TRACK2)
        show("load_track into playing deck 1", refused)
        self.assertFalse(refused["ok"])
        self.assertIn("is playing", refused["error"])

        # the track deck 1 is playing, once more into deck 3: Mixxx shows rows of tracks that
        # are modified in memory out of order, so this may need corrections or a scan
        again = ops.load_track(3, TRACK1)
        show("load_track(3, same track as deck 1)", again)
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["new"]["path"], p1)
        self.assertEqual(self.deck(1)["play"], 1.0)

        time.sleep(1.0)
        xf = ops.crossfade(1, 2, bars=2, sync=True)
        show("crossfade(1, 2, bars=2, sync=True)", xf)
        self.assertTrue(xf["ok"], xf)
        timing = xf["timing"]
        self.assertAlmostEqual(timing["duration_s"], 8 * 60 / self.deck(1)["bpm"], delta=0.05)
        self.assertAlmostEqual(timing["elapsed_s"], timing["duration_s"], delta=max(0.25, 0.05 * timing["duration_s"]))

        # read the state back
        time.sleep(0.3)
        master = ops.get_mixer_state()["master"]
        d1, d2 = self.deck(1), self.deck(2)
        show("state after crossfade", {"master": master,
                                       "deck1": {k: d1.get(k) for k in ("play", "bpm", "sync_enabled", "volume")},
                                       "deck2": {k: d2.get(k) for k in ("play", "bpm", "sync_enabled", "volume",
                                                                        "rate_ratio", "file_bpm")}})
        self.assertAlmostEqual(master["crossfader"], 1.0, delta=1e-3)
        self.assertEqual(d2["play"], 1.0)
        self.assertEqual(d2["sync_enabled"], 1.0)
        self.assertAlmostEqual(d2["bpm"], d1["bpm"], delta=0.1)
        if abs(bpm2 - bpm1) > 0.5:
            self.assertIn(("[Channel2]", "bpm"), {(c["group"], c["key"]) for c in xf["changes"]})
        self.assertEqual(d1["play"], 1.0)  # crossfade does not stop the old deck

        for n in (1, 2):
            ops.stop(n)
        type(self).passed = True


def unload_test_sinks(wanted) -> None:
    """Unload null-sink modules whose sink_name satisfies wanted(name); never by a bare id
    (module ids are reused: other applications create and remove their own null sinks)."""
    for line in pactl("list", "short", "modules").splitlines():
        parts = line.split("\t")
        if len(parts) < 3 or parts[1] != "module-null-sink":
            continue
        name = next((a.split("=", 1)[1] for a in parts[2].split() if a.startswith("sink_name=")), "")
        if name.startswith(SINK_PREFIX) and wanted(name):
            pactl("unload-module", parts[0])
            log(f"unloaded null sink module {parts[0]} ({name})")


def _option(argv: list, flag: str) -> str | None:
    """The value after `flag` in argv, or None."""
    i = argv.index(flag) if flag in argv else -1
    return argv[i + 1] if 0 <= i < len(argv) - 1 else None


def _inside_base(path: str | None) -> bool:
    if not path or BASE is None:
        return False
    try:
        return os.path.commonpath([os.path.abspath(path), str(BASE)]) == str(BASE)
    except ValueError:
        return False


def _leftover(argv: list) -> bool:
    """Is argv a Mixxx or bridge that a run on THIS scratch directory started?

    Matched by what only that run has: Mixxx by a --settings-path inside the scratch directory,
    the bridge by its e2e port name and a --socket inside it. Xvfb has no such mark and is
    never matched.
    """
    if not argv:
        return False
    if argv[0] in ("mixxx", "/usr/bin/mixxx"):
        return _inside_base(_option(argv, "--settings-path"))
    return "src.bridge" in argv and _option(argv, "--port-name") == PORT and _inside_base(_option(argv, "--socket"))


def _owned_by_me(pid: int) -> bool:
    try:
        return os.stat(f"/proc/{pid}").st_uid == os.getuid()
    except OSError:
        return False


def _x_lock_holder() -> int | None:
    """The pid in the display lock file, if that process is alive."""
    try:
        holder = int(X_LOCK.read_text().strip())
    except (OSError, ValueError):
        return None
    return holder if Path(f"/proc/{holder}").exists() else None


def _sink_is_stale(name: str) -> bool:
    """A test sink (`<prefix><pid>`) whose creating test process no longer exists."""
    pid = name[len(SINK_PREFIX):]
    return pid.isdigit() and not Path(f"/proc/{pid}").exists()


def cleanup_leftovers() -> None:
    """Stop processes and sinks of an earlier run that died before its teardown (e.g. SIGKILL).

    Only processes owned by the current user whose command line points into this run's scratch
    directory (see _leftover), and test sinks whose pid is gone; nothing else is touched.
    """
    victims = []
    for name in os.listdir("/proc"):
        if not name.isdigit() or int(name) == os.getpid():
            continue
        try:
            argv = Path(f"/proc/{name}/cmdline").read_bytes().decode(errors="replace").split("\0")[:-1]
        except OSError:
            continue
        if _leftover(argv) and _owned_by_me(int(name)):
            victims.append(int(name))
    for pid in victims:
        log(f"stopping leftover from an earlier run: pid {pid}")
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.monotonic() + 10
    while victims and time.monotonic() < deadline:
        victims = [p for p in victims if Path(f"/proc/{p}").exists()]
        time.sleep(0.2)
    for pid in victims:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        holder = int(X_LOCK.read_text().strip())
        if not Path(f"/proc/{holder}").exists():
            X_LOCK.unlink()
            log(f"removed stale {X_LOCK}")
    except (OSError, ValueError):
        pass
    unload_test_sinks(_sink_is_stale)


def library_ports():
    from src.bridge import existing_alsa_port_names
    return existing_alsa_port_names()


def _tracks():
    try:
        return library.read_library(str(PROFILE / "mixxxdb.sqlite"))
    except library.LibraryError:
        return []


def _ping(client):
    try:
        return client.request({"op": "ping"}, timeout=1.0)
    except Exception:  # noqa: BLE001 - not up yet
        return None


def wait(pred, timeout, what):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if pred():
                return
        except Exception:  # noqa: BLE001 - keep polling until the deadline
            pass
        time.sleep(0.2)
    raise AssertionError(f"timeout after {timeout} s: {what}")


if __name__ == "__main__":
    unittest.main()
