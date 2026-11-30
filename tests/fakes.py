"""Test doubles: a MIDI backend without ALSA and a simulated Mixxx controller."""

from __future__ import annotations

import json
import threading
from collections import Counter

from src import protocol
from src.controls import BRIDGE_GROUP, CCDecoder

DEFAULT_STATE = {
    **{f"[Channel{d}]": {
        "play": 0.0, "volume": 1.0, "pregain": 1.0, "bpm": 120.0, "file_bpm": 120.0,
        "rate_ratio": 1.0, "sync_enabled": 0.0, "loop_enabled": 0.0, "track_loaded": 1.0,
        "filterLow": 1.0, "filterMid": 1.0, "filterHigh": 1.0, "beatloop_size": 4.0, "beatjump_size": 4.0,
    } for d in range(1, 5)},
    "[Master]": {"crossfader": 0.0, "gain": 1.0},
}


class FakeMidiBackend:
    """Records what the bridge sends; inject() plays the role of Mixxx's output."""

    def __init__(self, on_send=None) -> None:
        self.sent: list[list[int]] = []
        self.port_name = None
        self._cb = None
        self.on_send = on_send
        self.closed = False

    def open(self, port_name, on_message) -> None:
        self.port_name = port_name
        self._cb = on_message

    def send(self, message) -> None:
        self.sent.append(list(message))
        if self.on_send:
            self.on_send(list(message))

    def close(self) -> None:
        self.closed = True

    def inject(self, message) -> None:
        self._cb(list(message))

    def inject_payload(self, payload: str) -> None:
        self.inject(protocol.encode_sysex(payload))


class FakeMixxx:
    """Simulates the controller script: decodes CCs, applies them, answers with SysEx.

    Triggers are recorded in `events`; a few have their Mixxx side effects
    (reloop_toggle toggles loop_enabled, beatloop_activate enables a loop).
    """

    def __init__(self, backend: FakeMidiBackend, state=None, echo=True) -> None:
        self.backend = backend
        self.decoder = CCDecoder()
        self.state = json.loads(json.dumps(state or DEFAULT_STATE))
        self.events: list[tuple] = []
        self.echo = echo
        self._lock = threading.Lock()
        backend.on_send = self.on_cc

    def boot(self) -> None:
        self.backend.inject_payload(protocol.format_hello())
        self.send_snapshot()

    def send_snapshot(self) -> None:
        recs = [protocol.format_state(g, k, v) for g, kv in self.state.items() for k, v in kv.items()]
        for i in range(0, len(recs), 20):
            self.backend.inject_payload(protocol.join_records(recs[i:i + 20]))

    def report(self, group, key, value) -> None:
        self.state.setdefault(group, {})[key] = value
        self.backend.inject_payload(protocol.format_state(group, key, value))

    def on_cc(self, msg) -> None:
        with self._lock:
            out = self.decoder.feed(*msg)
        if out is None:
            return
        self.events.append(out)
        self.handle(*out)

    def handle(self, kind, group, key, value) -> None:
        if not self.echo:
            return
        if kind == "set":
            self.report(group, key, value)
        elif group == BRIDGE_GROUP and key == "snapshot":
            self.send_snapshot()
        elif key == "reloop_toggle":
            self.report(group, "loop_enabled", 0.0 if self.state[group]["loop_enabled"] else 1.0)
        elif key == "beatloop_activate":
            self.report(group, "loop_enabled", 1.0)

    def sets(self, group=None, key=None):
        return [e for e in self.events if e[0] == "set" and (group is None or e[1] == group)
                and (key is None or e[2] == key)]

    def triggers(self):
        return [(e[1], e[2]) for e in self.events if e[0] == "trigger"]


class InProcessClient:
    """BridgeClient look-alike that calls Bridge.handle() directly (JSON round trip)."""

    def __init__(self, bridge) -> None:
        self.bridge = bridge
        self.requests: list[dict] = []

    def request(self, req: dict, timeout: float = 5.0) -> dict:
        req = json.loads(json.dumps(req))
        self.requests.append(req)
        return json.loads(json.dumps(self.bridge.handle(req)))


class DownClient:
    """A client whose bridge is not running."""

    def request(self, req: dict, timeout: float = 5.0) -> dict:
        from src.client import BridgeNotRunning
        raise BridgeNotRunning("/nonexistent/mixxx-mcp-bridge.sock")


# ── library walk doubles (load_track) ────────────────────────────────────────

PREVIEW = "[PreviewDeck1]"


class FakeLibraryMixxx(FakeMixxx):
    """FakeMixxx plus Mixxx 2.5.6's library view, preview deck and deck loading.

    Behaviour as found in experiments with Mixxx 2.5.6 (documentation/arc42/08-concepts.md):
    - sidebar item 0 is "Tracks" (the whole library); deeper items show a
      playlist (`playlist`, a subset). SelectPlaylist moves by one item per
      message and stops at the top.
    - clear_search empties the search filter; the view then shows all rows.
    - sort_column 11 + sort_order 0 sorts by sqlite_lower(location); writing
      sort_column flips sort_order first (slotSortColumnToggle quirk).
    - SelectTrackKnob moves the selection and wraps at both ends; with no
      selection, +n starts at row 0 and -n at the last row.
    - LoadSelectedTrack into a playing deck is refused silently.
    - eject on an empty deck reloads the last ejected track.
    open_files is what /proc would show: a Counter of open audio files.
    """

    def __init__(self, backend, tracks, state=None, sidebar=3, search="zz", playlist=None) -> None:
        st = json.loads(json.dumps(state or DEFAULT_STATE))
        for d in range(1, 5):
            st[f"[Channel{d}]"].update({"track_loaded": 0.0, "duration": 0.0, "file_bpm": 0.0})
        st[PREVIEW] = {"track_loaded": 0.0, "play": 0.0, "duration": 0.0}
        super().__init__(backend, st)
        self.tracks = list(tracks)
        self.sidebar = sidebar
        self.search = search
        self.sort = (3, 1)
        self.selected = None
        self.playlist = playlist if playlist is not None else [t.location for t in self.tracks[::2]]
        self.loaded: dict[str, object] = {}     # group -> Track
        self.ejected: list = []
        self.reloads_from_empty_eject = 0
        self.refuse_load = set()                 # groups that never load (simulates a refusal)
        self.handles: dict = {}                  # ("fd", n) -> path, what /proc/<pid>/fd shows
        self.group_handle: dict = {}             # group -> its reader's handle key
        self._fd = 100
        self.reuse_fd = False                    # next deck load reuses the closed fd number
        self.displaced: dict = {}                # path -> row it is shown at (dirty tracks)
        self.view_log: list[str] = []

    @property
    def open_files(self) -> Counter:
        return Counter(self.handles.values())

    def open_handle(self, path, key=None):
        if key is None:
            self._fd += 1
            key = ("fd", str(self._fd))
        self.handles[key] = path
        return key

    # what the track table shows
    def view(self):
        from src.library import sort_key
        rows = list(self.tracks)
        if self.sidebar != 0:
            rows = [t for t in rows if t.location in self.playlist]
        if self.search:
            rows = [t for t in rows if self.search in t.location]
        if self.sort == (11, 0):
            rows.sort(key=lambda t: sort_key(t.location))
        elif self.sort == (11, 1):
            rows.sort(key=lambda t: sort_key(t.location), reverse=True)
        else:
            rows.sort(key=lambda t: t.title)
        # tracks modified in memory are re-inserted elsewhere (basetrackcache.cpp)
        for path, row in self.displaced.items():
            t = next((t for t in rows if t.location == path), None)
            if t is not None:
                rows.remove(t)
                rows.insert(min(row, len(rows)), t)
        return rows

    def _load(self, group, track) -> None:
        # Replacing a track closes its handle and, like the kernel's lowest-free-fd rule,
        # the new file gets the same fd number (visible as new only if the path differs).
        reuse = None
        if group in self.group_handle:
            reuse = self.group_handle.pop(group)
            del self.handles[reuse]
        if group != PREVIEW and self.reuse_fd:
            # another handle on the same file closes and the deck gets that fd number
            reuse = next(k for k, p in self.handles.items() if p == track.location)
            del self.handles[reuse]
        self.loaded[group] = track
        self.group_handle[group] = self.open_handle(track.location, reuse)
        if group != PREVIEW:
            self.report(group, "file_bpm", track.bpm)
        self.report(group, "duration", track.duration)
        self.report(group, "track_loaded", 1.0)

    def handle(self, kind, group, key, value) -> None:
        if group not in ("[Playlist]", "[Library]") and key not in ("LoadSelectedTrack", "eject"):
            super().handle(kind, group, key, value)
            return
        rows = self.view()
        if key == "SelectPlaylist":
            self.sidebar = max(0, self.sidebar + int(value))
            self.selected = None
        elif key == "clear_search":
            self.search = ""
            self.selected = None
        elif key == "sort_column":
            self.sort = (int(value), 1 - self.sort[1])
            self.selected = None
        elif key == "sort_order":
            self.sort = (self.sort[0], int(value))
        elif key == "SelectTrackKnob":
            n = len(rows)
            delta = int(value)
            while delta and n:
                if self.selected is None:
                    self.selected = 0 if delta > 0 else n - 1
                else:
                    self.selected = (self.selected + (1 if delta > 0 else -1)) % n
                delta += -1 if delta > 0 else 1
        elif key == "LoadSelectedTrack":
            if self.selected is None or not rows or group in self.refuse_load:
                return
            if group != PREVIEW and self.state[group].get("play") == 1.0:
                return  # silently refused, like wtracktableview.cpp
            self._load(group, rows[self.selected])
        elif key == "eject":
            track = self.loaded.get(group)
            if track is None:
                if self.ejected:
                    self.reloads_from_empty_eject += 1
                    self._load(group, self.ejected[-1])
                return
            del self.handles[self.group_handle.pop(group)]
            del self.loaded[group]
            self.ejected.append(track)
            self.report(group, "track_loaded", 0.0)
        self.view_log.append(key)


class FakeHost:
    """MixxxHost look-alike backed by a FakeLibraryMixxx (no /proc, no DB)."""

    def __init__(self, mixxx: FakeLibraryMixxx, music_root: str, pid: int = 4242) -> None:
        self.mixxx = mixxx
        self.music_root = music_root
        self._pid = pid
        self.pid_error = None

    def confine(self, path):
        from src.library import confine
        return confine(path, self.music_root)

    def tracks(self):
        from src.library import sort_key
        return sorted(self.mixxx.tracks, key=lambda t: sort_key(t.location))

    def search_debounce_ms(self):
        return 0

    def pid(self, hello_ts=None):
        if self.pid_error:
            from src.library import LibraryError
            raise LibraryError(self.pid_error)
        return self._pid

    def open_handles(self, pid):
        return dict(self.mixxx.handles)
