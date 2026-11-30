"""library.py - the Mixxx library model and the /proc oracle used by load_track.

Mixxx 2.5.6 has no control that loads a file by path, and no control that
reports which library row is selected (documentation/arc42/08-concepts.md). load_track
therefore needs two facts from the host, both read-only:

1. The library order. In the "Tracks" view sorted by `sort_column` 11
   (NativeLocation, ascending), Mixxx orders rows by SQLite
   `lower(track_locations.location)`. SQLite's lower() folds ASCII only, and the
   comparison is on UTF-8 bytes. A walk that loaded every row of a test library of
   about 90 tracks matched this order exactly; an ICU collation did not.
2. Which file the Mixxx process has open. After `[PreviewDeck1]
   LoadSelectedTrack` the selected file appears in `/proc/<pid>/fd` (libsndfile
   keeps WAVs open) or in `/proc/<pid>/maps` (MAD memory-maps MP3s). Both are
   checked, per handle (fd number / mapped address range): a file that is
   already open in another deck still shows up as a new handle, and Mixxx's
   analyzer closing its own handle on the same file at the same moment does not
   hide it (a plain count would; observed in the e2e walk over a test library).

Which Mixxx process: the one whose settings path is the configured one
(`$MIXXX_MCP_SETTINGS_PATH`, default `~/.mixxx`), recognised by holding that
profile's `mixxxdb.sqlite` open. The process name alone cannot tell your
desktop Mixxx (on `~/.mixxx`) from a test Mixxx (`--settings-path
/tmp/mixxx-test/...`), and ALSA's /proc/asound/seq/clients names no PIDs
(PortMidi clients are just "Client-NNN"), so the controller's ALSA peer cannot
be mapped to a PID. As a cross-check, a process that started after the bridge
received the controller's hello cannot be the controller's Mixxx and is
rejected; and the walk itself verifies every step through that process' files,
so a wrong process fails loudly instead of loading the wrong track.
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import NamedTuple, Optional

MUSIC_ROOT_ENV = "MIXXX_MCP_MUSIC_ROOT"
DEFAULT_MUSIC_ROOT = "~/Music"
SETTINGS_ENV = "MIXXX_MCP_SETTINGS_PATH"
DB_NAME = "mixxxdb.sqlite"
MIXXX_COMM = "mixxx"

# Audio formats Mixxx 2.5.6 reads that can sit in the music folder (subset of
# [Library] SupportedFileExtensions; video containers are left out on purpose).
AUDIO_EXTENSIONS = frozenset({
    "aac", "aif", "aiff", "caf", "flac", "m4a", "mp3", "mp4", "oga", "ogg", "opus", "wav", "wv",
})

DEFAULT_SEARCH_DEBOUNCE_MS = 300  # WSearchLineEdit::kDefaultDebouncingTimeoutMillis


class LibraryError(Exception):
    pass


class Track(NamedTuple):
    location: str
    duration: float
    bpm: float
    artist: str
    title: str


def default_settings_path() -> str:
    return os.environ.get(SETTINGS_ENV) or os.path.expanduser("~/.mixxx")


def default_music_root() -> str:
    """The music folder load_track is confined to: `$MIXXX_MCP_MUSIC_ROOT`, else `~/Music`.

    Read at call time, not at import, so a changed environment takes effect.
    """
    return os.path.expanduser(os.environ.get(MUSIC_ROOT_ENV) or DEFAULT_MUSIC_ROOT)


def sqlite_lower(s: str) -> str:
    """SQLite's built-in lower(): ASCII letters only."""
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in s)


def sort_key(location: str) -> bytes:
    return sqlite_lower(location).encode("utf-8", "surrogateescape")


def confine(path: str, root: Optional[str] = None) -> str:
    """Resolve `path` (absolute, or relative to root) and require it inside root.

    `root` defaults to the music folder (`default_music_root()`).

    Returns the real path of an existing audio file; raises LibraryError otherwise.
    Symlinks are resolved first, so a link that points out of the folder is refused.
    """
    if not isinstance(path, str) or not path.strip() or "\0" in path:
        raise LibraryError(f"path must be a non-empty string, got {path!r}")
    root_real = os.path.realpath(root or default_music_root())
    candidate = path if os.path.isabs(path) else os.path.join(root_real, path)
    real = os.path.realpath(candidate)
    if os.path.commonpath([real, root_real]) != root_real:
        raise LibraryError(f"{path!r} resolves to {real}, which is outside {root_real}; "
                           f"only files in the music folder ({MUSIC_ROOT_ENV}, default {DEFAULT_MUSIC_ROOT}) can be loaded")
    if not os.path.isfile(real):
        raise LibraryError(f"no such file: {real}")
    ext = os.path.splitext(real)[1].lower().lstrip(".")
    if ext not in AUDIO_EXTENSIONS:
        raise LibraryError(f"{real} is not an audio file Mixxx can load "
                           f"(extension {ext or '(none)'!r}; allowed: {', '.join(sorted(AUDIO_EXTENSIONS))})")
    return real


def read_library(db_path: str, attempts: int = 5, wait_s: float = 0.2) -> list[Track]:
    """The rows of Mixxx's "Tracks" view, in its sort_column 11 ascending order.

    Opens the DB read-only (Mixxx uses journal mode "delete", so a read can hit
    SQLITE_BUSY while Mixxx writes; it is retried).
    """
    if not os.path.isfile(db_path):
        raise LibraryError(f"Mixxx library database not found: {db_path}")
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    last: Optional[Exception] = None
    for _ in range(attempts):
        try:
            con = sqlite3.connect(uri, uri=True, timeout=2.0)
            try:
                rows = con.execute(
                    "SELECT t.location, l.duration, l.bpm, l.artist, l.title "
                    "FROM library l JOIN track_locations t ON l.location = t.id "
                    "WHERE l.mixxx_deleted = 0 AND t.fs_deleted = 0").fetchall()
            finally:
                con.close()
            tracks = [Track(r[0], float(r[1] or 0.0), float(r[2] or 0.0), r[3] or "", r[4] or "")
                      for r in rows if r[0]]
            return sorted(tracks, key=lambda t: sort_key(t.location))
        except sqlite3.OperationalError as e:
            last = e
            time.sleep(wait_s)
    raise LibraryError(f"cannot read the Mixxx library database {db_path}: {last}")


def case_twins(locations: list[str], target: str) -> list[str]:
    """Other locations that tie with target in the sort (differ only in ASCII case)."""
    key = sort_key(target)
    return [p for p in locations if p != target and sort_key(p) == key]


def search_debounce_ms(settings_path: str) -> int:
    """[Library] SearchDebouncingTimeoutMillis from mixxx.cfg (clear_search waits that long)."""
    try:
        text = Path(settings_path, "mixxx.cfg").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return DEFAULT_SEARCH_DEBOUNCE_MS
    section = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line
        elif section == "[Library]" and line.startswith("SearchDebouncingTimeoutMillis "):
            try:
                return max(0, int(line.split(None, 1)[1]))
            except ValueError:
                return DEFAULT_SEARCH_DEBOUNCE_MS
    return DEFAULT_SEARCH_DEBOUNCE_MS


# ── /proc ────────────────────────────────────────────────────────────────────

def _read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8", errors="surrogateescape") as f:
            return f.read()
    except OSError:
        return None


def mixxx_pids_with_db(db_path: str, proc: str = "/proc", denied: Optional[list] = None) -> list[int]:
    """PIDs of processes named mixxx that hold db_path open.

    PIDs of mixxx processes whose fd list could not be read (EACCES: another user,
    hidepid) are appended to `denied`, so the caller can name them.
    """
    want = os.path.realpath(db_path)
    out: list[int] = []
    try:
        entries = os.listdir(proc)
    except OSError:
        return out
    for name in entries:
        if not name.isdigit():
            continue
        comm = _read(f"{proc}/{name}/comm")
        if comm is None or comm.strip() != MIXXX_COMM:
            continue
        try:
            fds = os.listdir(f"{proc}/{name}/fd")
        except PermissionError:
            if denied is not None:
                denied.append(int(name))
            continue
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(f"{proc}/{name}/fd/{fd}") == want:
                    out.append(int(name))
                    break
            except OSError:
                continue
    return sorted(out)


def process_start_time(pid: int, proc: str = "/proc") -> Optional[float]:
    """Unix time the process started (from /proc/<pid>/stat and /proc/stat btime)."""
    stat = _read(f"{proc}/{pid}/stat")
    boot = _read(f"{proc}/stat")
    if stat is None or boot is None:
        return None
    try:
        fields = stat[stat.rindex(")") + 2:].split()
        ticks = int(fields[19])  # field 22 overall; fields[0] is field 3 (state)
        btime = next(int(line.split()[1]) for line in boot.splitlines() if line.startswith("btime "))
    except (ValueError, IndexError, StopIteration):
        return None
    return btime + ticks / os.sysconf("SC_CLK_TCK")


def open_handles(pid: int, root: Optional[str] = None, proc: str = "/proc") -> dict:
    """Every handle pid has on a file under root: {("fd", n) | ("map", range): path}.

    Handles, not just paths: a file that some thread closes while another opens it
    (Mixxx's analyzer and a deck reader) keeps its count, but the new handle has a
    new key. Only a handle that is closed and reopened under the same fd number or
    address for the same file stays invisible.
    """
    root_real = os.path.realpath(root or default_music_root()).rstrip("/") + "/"
    out: dict = {}
    try:
        fds = os.listdir(f"{proc}/{pid}/fd")
    except PermissionError:
        raise LibraryError(f"permission denied reading /proc/{pid}/fd (Mixxx's open files): run the "
                           f"MCP server as the user that runs Mixxx (or as root)") from None
    except OSError as e:
        raise LibraryError(f"cannot read the open files of Mixxx (pid {pid}): {e}") from None
    for fd in fds:
        try:
            p = os.readlink(f"{proc}/{pid}/fd/{fd}")
        except OSError:
            continue
        if p.startswith(root_real):
            out[("fd", fd)] = p
    maps = _read(f"{proc}/{pid}/maps")
    if maps is None:
        raise LibraryError(f"cannot read the memory maps of Mixxx (pid {pid})")
    for line in maps.splitlines():
        parts = line.split(None, 5)
        if len(parts) == 6:
            p = parts[5].strip()
            if p.endswith(" (deleted)"):
                continue
            if p.startswith(root_real):
                out[("map", parts[0])] = p
    return out


def new_paths(before: dict, after: dict) -> set:
    """Paths of handles in `after` that `before` did not have (same key, same path)."""
    return {p for k, p in after.items() if before.get(k) != p}


def open_audio(pid: int, root: Optional[str] = None, proc: str = "/proc") -> Counter:
    """How often each file under root is open (fd) or mapped (maps) by pid."""
    return Counter(open_handles(pid, root, proc).values())


class MixxxHost:
    """Read-only view of the Mixxx process and profile that load_track talks to."""

    def __init__(self, settings_path: Optional[str] = None, music_root: Optional[str] = None,
                 proc: str = "/proc") -> None:
        self.settings_path = os.path.expanduser(settings_path or default_settings_path())
        self._music_root = music_root
        self.proc = proc

    @property
    def music_root(self) -> str:
        """The configured music folder, else `default_music_root()` (looked up on every use)."""
        return self._music_root or default_music_root()

    @property
    def db_path(self) -> str:
        return os.path.join(self.settings_path, DB_NAME)

    def confine(self, path: str) -> str:
        return confine(path, self.music_root)

    def tracks(self) -> list[Track]:
        return read_library(self.db_path)

    def search_debounce_ms(self) -> int:
        return search_debounce_ms(self.settings_path)

    def pid(self, hello_ts: Optional[float] = None) -> int:
        denied: list = []
        pids = mixxx_pids_with_db(self.db_path, self.proc, denied)
        if not pids:
            hint = (f"; permission denied reading /proc/<pid>/fd of mixxx pid(s) {sorted(denied)} "
                    f"(run the MCP server as the user that runs Mixxx)" if denied else "")
            raise LibraryError(
                f"no running Mixxx uses the profile {self.settings_path} (no 'mixxx' process holds "
                f"{self.db_path} open){hint}; set {SETTINGS_ENV} to the --settings-path of the Mixxx "
                f"that runs the mixxx-mcp controller")
        if len(pids) > 1:
            raise LibraryError(f"several Mixxx processes use {self.db_path}: {pids}")
        pid = pids[0]
        if hello_ts is not None:
            started = process_start_time(pid, self.proc)
            if started is not None and started > hello_ts + 2.0:
                raise LibraryError(
                    f"Mixxx pid {pid} (profile {self.settings_path}) started after the controller's "
                    f"hello, so it is not the Mixxx the bridge talks to")
        return pid

    def open_handles(self, pid: int) -> dict:
        return open_handles(pid, self.music_root, self.proc)
