"""loader.py - load_track: put one specific file into a deck through Mixxx's library.

Mixxx 2.5.6 cannot load a file by path from a controller. The verified walk
(documentation/arc42/08-concepts.md) works through the library GUI instead:

1. Known view: `[Playlist] SelectPlaylist -1` repeatedly (the sidebar's top item
   is "Tracks"), `[Library] clear_search`, wait for the search box' debounce,
   then `[Library] sort_column 11` (NativeLocation) and `sort_order 0`, and
   `SelectTrackKnob +1, -1` so that some row is selected.
2. Probe: load the selected row into `[PreviewDeck1]` and see which file the
   Mixxx process got a new handle on (`library.open_handles`). That names the
   selected row. If no single new file shows up, step one row and probe again.
3. Move by `SelectTrackKnob = target - current` in `library.read_library()`
   order (in chunks of at most 63/64 rows, the range of the relative CC), probe,
   and repeat. The order is only *nearly* right: Mixxx re-inserts tracks that
   are modified in memory (typically the ones loaded in decks and analysed) with
   a binary search that compares locations with its ICU collator, not with
   SQLite's lower() (basetrackcache.cpp filterAndSort / findSortInsertionPoint).
   Those rows sit elsewhere and shift their neighbours by a row; the e2e walk
   over a test library of about 90 tracks needed one or two corrections for such rows. If the
   corrections do not converge (the target itself is displaced, e.g. it is
   loaded in another deck), scan row by row through the whole view.
4. Refuse a playing deck (Mixxx refuses it silently,
   wtracktableview.cpp#L1387-L1411), then `[ChannelN] LoadSelectedTrack`.
   Confirm: track_loaded = 1 reported after the load, the deck's duration
   matches the library's (+-0.05 s), and the target got a new handle. If the
   handle is not visible (a handle closed and reopened under the same fd number),
   the probe right before the load, with no move in between, is the evidence.
5. Eject the preview deck once at the end, only while it holds a track (eject
   on an empty deck reloads the last ejected track) and never twice within
   500 ms (a double eject reloads the second-last track;
   basetrackplayer.cpp#L373-L406). Probes do not eject: loading a new track
   into the preview deck replaces the old one.

This visibly changes the user's library view (sidebar, search, sort, selection);
results say so. Each probe also queues the probed track for Mixxx's analysis
(the preview deck is analysed like any deck). A click in the library during the
walk can break a step; the probes detect that and retry or fail, they never
load an unverified row.
"""

from __future__ import annotations

import errno
import fcntl
import logging
import os
import stat
import tempfile
from typing import Optional

from . import protocol
from .controls import encode
from .library import SETTINGS_ENV, LibraryError, MixxxHost, Track, case_twins, new_paths

log = logging.getLogger("mixxx-mcp.loader")

PREVIEW = "[PreviewDeck1]"
SORT_NATIVE_LOCATION = 11  # TrackModel::SortColumnId::NativeLocation (columncache.cpp)
REL_MIN, REL_MAX = -64, 63  # SelectTrackKnob is a "rel" CC
DURATION_TOLERANCE = 0.05  # seconds; DB durations are rounded to ms, Mixxx reports full precision
PLAYPOSITION_SETTLE_S = 0.15  # mixxx-mcp.js sends playposition at most every 100 ms

GUI_NOTE = ("Mixxx's library view moved: the sidebar is on 'Tracks', the search is cleared, the "
            "list is sorted by location and the selected row is the loaded track. The preview "
            "deck was used to identify rows and is ejected again.")


LOCK_NAME = "mixxx-mcp-load.lock"


class LockError(Exception):
    pass


def _private_dir(path: str) -> str:
    """Create `path` with mode 0700, or accept it only if it is a real directory owned by us
    and not writable by group or others (fail closed: the server may run as root and the temp
    dir is shared, so a pre-created directory or a symlink there could redirect the lock)."""
    uid = os.geteuid()
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    except OSError as e:
        raise LockError(f"cannot create the private lock directory {path}: {e}") from None
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise LockError(f"refusing lock directory {path}: not a real directory (symlink or file)")
    if st.st_uid != uid:
        raise LockError(f"refusing lock directory {path}: owned by uid {st.st_uid}, not {uid}")
    if st.st_mode & 0o022:
        raise LockError(f"refusing lock directory {path}: writable by group or others "
                        f"(mode {stat.S_IMODE(st.st_mode):o})")
    return path


def default_lock_path() -> str:
    """The lock lives next to the bridge socket (`protocol.default_socket_path()`, so
    $MIXXX_MCP_BRIDGE_SOCKET moves both), so the bridge and the load_track lock always share
    one runtime directory. Only if that directory does not exist: a private 0700 directory
    in the temp dir (logged)."""
    run = os.path.dirname(os.path.abspath(protocol.default_socket_path()))
    if os.path.isdir(run):
        return os.path.join(run, LOCK_NAME)
    path = os.path.join(_private_dir(os.path.join(tempfile.gettempdir(), f"mixxx-mcp-{os.geteuid()}")),
                        LOCK_NAME)
    log.warning("the bridge socket directory %s does not exist; load_track lock is %s", run, path)
    return path


def open_lock(path: str) -> int:
    """Open (create) the lock file without following symlinks and check what was opened:
    a regular file owned by us, not writable by group or others. Fails closed."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as e:
        raise LockError(f"cannot open the load_track lock {path}: {e}"
                        + (" (it is a symlink)" if e.errno == errno.ELOOP else "")) from None
    st = os.fstat(fd)
    problem = None
    if not stat.S_ISREG(st.st_mode):
        problem = "not a regular file"
    elif st.st_uid != os.geteuid():
        problem = f"owned by uid {st.st_uid}, not {os.geteuid()}"
    elif st.st_mode & 0o022:
        problem = f"writable by group or others (mode {stat.S_IMODE(st.st_mode):o})"
    if problem:
        os.close(fd)
        raise LockError(f"refusing the load_track lock {path}: {problem}")
    return fd


class LoadError(Exception):
    def __init__(self, message: str, **details) -> None:
        super().__init__(message)
        self.details = details


class TrackLoader:
    sidebar_steps = (12, 40)      # first attempt, then once more with a deeper climb
    preview_timeout = 5.0         # s for [PreviewDeck1] track_loaded after LoadSelectedTrack
    deck_timeout = 10.0           # s for [ChannelN] track_loaded after LoadSelectedTrack
    eject_spacing = 0.6           # s between two ejects of the preview deck (> kUnreplaceDelay 500 ms)
    settle_s = 0.15               # s for Mixxx's GUI thread to apply queued library commands
    poll_s = 0.05
    open_polls = 10               # x poll_s for a new handle to show up after track_loaded
    move_attempts = 6             # delta corrections before scanning row by row
    blind_probes = 5              # probes in a row without any new handle -> wrong process?
    duration_wait_s = 0.1         # for a fresh [PreviewDeck1] duration after a probe load

    def __init__(self, ops, host: MixxxHost, lock_path: Optional[str] = None) -> None:
        self.ops = ops
        self.host = host
        self._last_preview_eject: Optional[float] = None
        self.loaded: dict[str, str] = {}   # group -> path this process loaded last
        # One walk at a time across all MCP server processes (two Claude sessions would move
        # each other's library selection): an flock on a file next to the bridge socket.
        self.lock_path = lock_path        # None: default_lock_path() on each load
        self._blind = 0                    # consecutive probes without any new handle

    # ── small helpers ────────────────────────────────────────────────────
    def _now(self) -> float:
        return self.ops._clock()

    def _sleep(self, s: float) -> None:
        if s > 0:
            self.ops._sleep(s)

    def _send(self, group: str, key: str, value: float) -> None:
        self.ops._send(encode(group, key, value))

    def _wait_loaded(self, group: str, after: float, timeout: float) -> bool:
        matched, _ = self.ops._wait(group, "track_loaded", 1.0, after=after, timeout=timeout)
        return matched

    def _move(self, delta: int) -> None:
        msgs = []
        while delta:
            step = max(REL_MIN, min(REL_MAX, delta))
            msgs += encode("[Playlist]", "SelectTrackKnob", step)
            delta -= step
        if msgs:
            self.ops._send(msgs)
            self._sleep(self.settle_s)

    def _eject_preview(self) -> None:
        """Eject [PreviewDeck1] if (and only if) it holds a track."""
        if self.ops._value(PREVIEW, "track_loaded") != 1.0:
            return
        if self._last_preview_eject is not None:
            self._sleep(self.eject_spacing - (self._now() - self._last_preview_eject))
        t0 = self._now() - 1e-6
        self._send(PREVIEW, "eject", 1)
        self._last_preview_eject = self._now()
        matched, _ = self.ops._wait(PREVIEW, "track_loaded", 0.0, after=t0, timeout=self.preview_timeout)
        if not matched:
            raise LoadError("the preview deck did not eject its track")

    def _new_file(self, pid: int, before: dict, lib: dict[str, Track], duration: Optional[float]) -> Optional[str]:
        """The one library file pid got a new handle on since `before` (polls briefly), else None.

        A file whose library duration differs from the preview deck's is not the preview's
        file (e.g. the analyzer opened it), so it never counts as the selected row.
        """
        saw_any = False
        for i in range(self.open_polls):
            new = [p for p in new_paths(before, self.host.open_handles(pid)) if p in lib]
            saw_any = saw_any or bool(new)
            if duration:
                new = [p for p in new if lib[p].duration <= 0
                       or abs(lib[p].duration - duration) <= DURATION_TOLERANCE]
            if len(new) == 1:
                self._blind = 0
                return new[0]
            if i + 1 < self.open_polls:
                self._sleep(self.poll_s)
        self._blind = 0 if saw_any else self._blind + 1
        return None

    def _probe(self, pid: int, lib: dict[str, Track], stats: dict) -> Optional[str]:
        """Load the selected row into the preview deck; return its path (None if unclear)."""
        stats["probes"] += 1
        before = self.host.open_handles(pid)
        t0 = self._now() - 1e-6
        self._send(PREVIEW, "LoadSelectedTrack", 1)
        if not self._wait_loaded(PREVIEW, t0, self.preview_timeout):
            raise LoadError(f"the preview deck did not load the selected library row within "
                            f"{self.preview_timeout:g} s (no row selected, or an empty view?)", walk=stats)
        # duration is reported only when it changes: no update means the cached value is current
        _, duration = self.ops._wait(PREVIEW, "duration", after=t0, timeout=self.duration_wait_s)
        cur = self._new_file(pid, before, lib, duration)
        if self._blind >= self.blind_probes:
            raise LoadError(f"{self._blind} preview loads in a row opened no library file in Mixxx pid "
                            f"{pid}: is this the Mixxx the controller belongs to (settings path "
                            f"{getattr(self.host, 'settings_path', '?')}, ${SETTINGS_ENV})?", walk=stats)
        return cur

    def _setup_view(self, sidebar_steps: int) -> None:
        msgs = []
        for _ in range(sidebar_steps):
            msgs += encode("[Playlist]", "SelectPlaylist", -1)
        msgs += encode("[Library]", "clear_search", 1)
        self.ops._send(msgs)
        # Clearing the search box starts its debounce timer; the view re-filters when it fires.
        self._sleep(self.host.search_debounce_ms() / 1000 + 0.25)
        self.ops._send(encode("[Library]", "sort_column", SORT_NATIVE_LOCATION)
                       + encode("[Library]", "sort_order", 0)
                       + encode("[Playlist]", "SelectTrackKnob", 1)
                       + encode("[Playlist]", "SelectTrackKnob", -1))
        self._sleep(self.settle_s)

    def _select(self, pid: int, target: str, lib: dict[str, Track], index: dict[str, int],
                stats: dict) -> bool:
        """Probe and move until the preview shows the target: corrections, then a full scan."""
        budget = len(lib) + self.move_attempts + 4
        corrections = 0
        seen: set = set()
        scanning = False
        start = stats["probes"]
        cur = self._probe(pid, lib, stats)
        while cur != target and stats["probes"] - start < budget:
            if cur in seen or corrections >= self.move_attempts:
                scanning = True  # corrections go in circles: the target is not where the order says
            if cur is not None and not scanning:
                seen.add(cur)
                delta = index[target] - index[cur]
                corrections += 1
                stats["moves"].append(delta)
            else:
                # unknown row, or corrections do not converge: next row (wraps at the end)
                delta = 1
                stats["scanned"] += 1
            self._move(delta)
            cur = self._probe(pid, lib, stats)
        return cur == target

    def identify(self, group: str, entries: dict, open_now: dict, lib: dict[str, Track]) -> Optional[dict]:
        """What the deck holds now: path if it can be told apart, else candidates."""
        if entries.get("track_loaded") != 1.0:
            return None
        duration = entries.get("duration")
        out = {"duration": duration, "file_bpm": entries.get("file_bpm")}
        cands = sorted({p for p in open_now.values() if p in lib and duration is not None
                        and abs(lib[p].duration - duration) <= DURATION_TOLERANCE})
        remembered = self.loaded.get(group)
        if remembered is not None and remembered in cands:
            out["path"] = remembered
        elif len(cands) == 1:
            out["path"] = cands[0]
        else:
            out["path"] = None
            out["candidates"] = cands
            out["note"] = ("several open library files have this duration" if cands else
                           "the loaded file is not in the library or not visible in /proc")
        return out

    # ── the tool ─────────────────────────────────────────────────────────
    def load(self, deck: int, group: str, path: str) -> dict:
        try:
            fd = open_lock(self.lock_path or default_lock_path())
        except LockError as e:
            raise LoadError(str(e)) from None
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise LoadError("another load_track (this or another Claude session) is still walking "
                                "the library; try again when it is done") from None
            self._blind = 0
            return self._load(deck, group, path)
        finally:
            os.close(fd)  # releases the flock

    def _load(self, deck: int, group: str, path: str) -> dict:
        started = self._now()
        try:
            target = self.host.confine(path)
        except LibraryError as e:
            raise LoadError(str(e)) from None
        state = self.ops._state([group, PREVIEW])["state"]
        entries = {k: e["value"] for k, e in state.get(group, {}).items()}
        if entries.get("play") == 1.0:
            raise LoadError(f"deck {deck} is playing; Mixxx refuses to load into a playing deck. "
                            f"Stop it first or load into another deck.")
        if PREVIEW not in state or "track_loaded" not in state[PREVIEW]:
            raise LoadError("no feedback from [PreviewDeck1] (needed to identify library rows); "
                            "try refresh_state")
        try:
            tracks = self.host.tracks()
        except LibraryError as e:
            raise LoadError(str(e)) from None
        lib = {t.location: t for t in tracks}
        index = {t.location: i for i, t in enumerate(tracks)}
        if target not in lib:
            raise LoadError(f"{target} is not in Mixxx's library (or is hidden/missing there). New files "
                            f"appear only after a rescan: Library > Rescan Library in Mixxx, or set "
                            f"[Library] RescanOnStartup 1 and restart Mixxx.")
        twins = case_twins(list(lib), target)
        if twins:
            raise LoadError(f"{target} sorts equal to {twins} (paths differ only in case); the library "
                            f"walk cannot tell them apart")
        hello = self.ops._req({"op": "ping"}).get("hello") or {}
        try:
            pid = self.host.pid(hello.get("ts"))
            open_now = self.host.open_handles(pid)
        except LibraryError as e:
            raise LoadError(str(e)) from None
        old = self.identify(group, entries, open_now, lib)

        stats = {"probes": 0, "moves": [], "scanned": 0, "pid": pid}
        try:
            selected = False
            for steps in self.sidebar_steps:
                self._setup_view(steps)
                if self._select(pid, target, lib, index, stats):
                    selected = True
                    break
            if not selected:
                raise LoadError("could not select the track in Mixxx's library: the view did not behave "
                                "like 'Tracks' sorted by location (was the library clicked during the "
                                "walk?). Nothing was loaded into the deck.", walk=stats)
            result = self._load_selected(deck, group, target, lib, pid, stats)
        except LibraryError as e:
            raise LoadError(str(e), walk=stats) from None
        finally:
            try:
                self._eject_preview()
            except Exception:  # noqa: BLE001 - never hide the walk's own result or error
                pass

        # playposition reaches the bridge at most every 100 ms (the script throttles it)
        self._sleep(PLAYPOSITION_SETTLE_S)
        after = {k: e["value"] for k, e in self.ops._state([group])["state"].get(group, {}).items()}
        t = lib[target]
        stats["elapsed_s"] = round(self._now() - started, 3)
        new = {"path": target, "artist": t.artist, "title": t.title, "duration": after.get("duration"),
               "library_duration": t.duration, "file_bpm": after.get("file_bpm"), "bpm": after.get("bpm"),
               "playposition": after.get("playposition")}
        old_path = None if old is None else old.get("path")
        note = (GUI_NOTE + " After loading, Mixxx places the deck at the main cue / first sound, so "
                "playposition is not 0. file_bpm is 0 until Mixxx has analysed the track.")
        if result == "selection_probe":
            note += (" Verification was the weaker kind: Mixxx's new handle on the file was not "
                     "visible (fd number reused), so the evidence is the probe of the selected row "
                     "right before the load, the matching duration, and that no other library file "
                     "of that duration was opened.")
        return {"ok": True, "deck": deck, "group": group, "old": old, "new": new,
                "changes": [{"group": group, "key": "track", "old": old_path, "new": target}],
                "verified_by": result, "note": note, "walk": stats}

    def _load_selected(self, deck: int, group: str, target: str, lib: dict[str, Track], pid: int,
                       stats: dict) -> str:
        """Step 4: load the (verified) selected row into the deck and confirm it."""
        if self.ops._value(group, "play") == 1.0:
            raise LoadError(f"deck {deck} started playing during the walk; not loading", walk=stats)
        before = self.host.open_handles(pid)
        t0 = self._now() - 1e-6
        self._send(group, "LoadSelectedTrack", 1)
        if not self._wait_loaded(group, t0, self.deck_timeout):
            raise LoadError(f"deck {deck} did not report a loaded track within {self.deck_timeout:g} s "
                            f"(Mixxx refuses to load into a playing deck)", walk=stats)
        want = lib[target].duration
        if want > 0:
            _, duration = self.ops._wait(group, "duration", want, tolerance=DURATION_TOLERANCE,
                                         timeout=self.preview_timeout)
            if duration is None or abs(duration - want) > DURATION_TOLERANCE:
                raise LoadError(f"deck {deck} loaded something, but its duration {duration} s does not "
                                f"match {target} ({want} s in the library)", walk=stats)

        def could_be_the_decks(p: str) -> bool:
            # the deck reports the target's duration, so a file of another length is not its file
            return want <= 0 or lib[p].duration <= 0 or abs(lib[p].duration - want) <= DURATION_TOLERANCE

        new: set = set()
        other_seen = False
        for i in range(self.open_polls):
            now = self.host.open_handles(pid)
            new = {p for p in new_paths(before, now) if p in lib}
            if target in new:
                break
            if any(could_be_the_decks(p) for p in new):
                if other_seen:
                    break
                other_seen = True  # one more poll: the target's handle may just be late
            if i + 1 < self.open_polls:
                self._sleep(self.poll_s)
        rivals = sorted(p for p in new - {target} if could_be_the_decks(p))
        if target in new and not rivals:
            return "new_handle"
        if target in new:
            raise LoadError(f"deck {deck} loaded a track of the right duration, but Mixxx also opened "
                            f"{rivals} at the same moment, so which one the deck holds is unclear. "
                            f"Check the deck or load again.", walk=stats)
        if rivals:
            raise LoadError(f"deck {deck} opened {rivals}, not {target}: the library selection moved "
                            f"between the last probe and the load (a click in the library?). Deck "
                            f"{deck} now holds that track; load again.", walk=stats)
        if target not in now.values():
            raise LoadError(f"deck {deck} loaded something, but Mixxx does not have {target} open",
                            walk=stats)
        # No library file of that duration got a new handle (the deck's fd number was reused for
        # the same file), the duration matches, and the probe just before showed the target as
        # the selected row with no move in between.
        return "selection_probe"
