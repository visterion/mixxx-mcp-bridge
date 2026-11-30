"""ops.py - tool logic of the thin MCP client. Talks only to the bridge socket.

Every public method returns a dict: {"ok": True, ...} or {"ok": False,
"error": "..."}. Writes read the current value from the bridge's state cache
first and confirm the new value from Mixxx's feedback, so results name the
change as old -> new.
"""

from __future__ import annotations

import math
import threading
import time
from fractions import Fraction
from typing import Callable, Optional, Union

from . import controls, protocol
from .client import BridgeClient, BridgeError
from .controls import BRIDGE_GROUP, BEAT_SIZES, encode, resolve_channel, route_for
from .library import MixxxHost
from .loader import LoadError, TrackLoader

RAMP_INTERVAL_S = 0.025   # one fader step every 25 ms
RAMP_MAX_STEP = 0.05      # at most 5 % of the control's range per step
MAX_RAMP_MS = 120_000
BPM_MATCH_LIMIT = 0.10    # crossfade refuses decks whose tempos differ by more (unless force)
MAX_CROSSFADE_BARS = 64
# Default crossfader side per deck when no orientation feedback arrived yet:
# Mixxx 2.5.6 puts odd decks left, even decks right (playermanager.cpp#L347).
ORIENTATION_SIDE = {0.0: -1.0, 1.0: 0.0, 2.0: 1.0}
MIXER_PROFILE = "[Mixer Profile]"  # xFaderReverse lives here (enginemixer.cpp#L181)


class ToolError(Exception):
    """A tool failure; `details` are merged into the error dict."""

    def __init__(self, message: str, **details) -> None:
        super().__init__(message)
        self.details = details


def _finite(name: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ToolError(f"{name} must be a finite number, got {value!r}")
    return float(value)


def _in_range(name: str, value, lo: float, hi: float) -> float:
    v = _finite(name, value)
    if not lo <= v <= hi:
        raise ToolError(f"{name} must be {lo:g}..{hi:g} (Mixxx's range), got {v:g}")
    return v


def _deck(deck) -> str:
    try:
        return resolve_channel(deck)
    except ValueError as e:
        raise ToolError(str(e)) from None


def _beats(value: Union[float, int, str]) -> float:
    try:
        b = float(Fraction(value)) if isinstance(value, str) else _finite("beats", value)
    except (ValueError, ZeroDivisionError):
        raise ToolError(f"beats must be a number or a fraction like '1/4', got {value!r}") from None
    controls_ok = any(abs(abs(b) - s) < 1e-9 for s in BEAT_SIZES)
    if not controls_ok:
        raise ToolError(f"unsupported beat size {value!r}; allowed: 1/32, 1/16, 1/8, 1/4, 1/2, 1, 2, 4, 8, 16, 32, 64")
    return b


def _tolerance(group: str, key: str) -> float:
    r = route_for(group, key)
    if r.lo is not None:
        return controls.resolution(group, key) / 2 + 1e-9
    return 1e-9


def tool(fn):
    """Turn ToolError/BridgeError into {"ok": False, "error": ...}."""
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError as e:
            return {"ok": False, "error": str(e), **e.details}
        except BridgeError as e:
            return {"ok": False, "error": str(e)}
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


class MixxxOps:
    def __init__(self, client=None, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time, confirm_timeout: float = 1.0,
                 host: Optional[MixxxHost] = None,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self.client = client if client is not None else BridgeClient()
        self._sleep = sleep
        self._clock = clock
        self._monotonic = monotonic
        self.confirm_timeout = confirm_timeout
        self._local = threading.local()
        self._host = host
        self._loader: Optional[TrackLoader] = None

    @property
    def loader(self) -> TrackLoader:
        """The library walk (created on first use: it reads the Mixxx profile and /proc)."""
        if self._loader is None:
            self._loader = TrackLoader(self, self._host if self._host is not None else MixxxHost())
        return self._loader

    # ── cancellation (set by the async MCP wrapper, per worker thread) ───
    def set_cancel_event(self, event: Optional[threading.Event]) -> None:
        self._local.cancel = event

    def _cancelled(self, cancel: Optional[threading.Event] = None) -> bool:
        ev = cancel if cancel is not None else getattr(self._local, "cancel", None)
        return ev is not None and ev.is_set()

    # ── bridge plumbing ──────────────────────────────────────────────────
    def _req(self, req: dict, timeout: Optional[float] = None) -> dict:
        resp = self.client.request(req) if timeout is None else self.client.request(req, timeout=timeout)
        if not resp.get("ok"):
            raise ToolError(resp.get("error", "bridge error"))
        return resp

    def _state(self, groups=None) -> dict:
        resp = self._req({"op": "get_state", "groups": groups})
        if not resp.get("connected"):
            raise ToolError(resp.get("disconnect_reason") or protocol.NOT_CONNECTED_MSG)
        return resp

    def _value(self, group: str, key: str) -> Optional[float]:
        entry = self._state([group])["state"].get(group, {}).get(key)
        return None if entry is None else entry["value"]

    def _send(self, messages) -> None:
        self._req({"op": "send_cc", "messages": [list(m) for m in messages]})

    def _confirm(self, group: str, key: str, expected: float) -> tuple[bool, Optional[float]]:
        return self._wait(group, key, expected, tolerance=_tolerance(group, key), timeout=self.confirm_timeout)

    def _wait(self, group: str, key: str, equals: Optional[float] = None, tolerance: float = 1e-9,
              after: Optional[float] = None, timeout: Optional[float] = None) -> tuple[bool, Optional[float]]:
        """Block (in the bridge) until group/key matches; returns (matched, latest value)."""
        timeout = self.confirm_timeout if timeout is None else timeout
        resp = self._req({"op": "wait_for", "group": group, "key": key, "equals": equals,
                          "tolerance": tolerance, "after": after, "timeout": timeout},
                         timeout=timeout + 5)
        return bool(resp.get("matched")), resp.get("value")

    def _result(self, group, key, old, requested, confirmed, new, **extra) -> dict:
        out = {"ok": True, "group": group, "key": key, "old": old, "new": new,
               "requested": requested, "confirmed": confirmed, **extra}
        if not confirmed:
            out["warning"] = (f"Mixxx did not confirm {group} {key} = {requested} within "
                              f"{self.confirm_timeout:g} s (last feedback: {new})")
        return out

    def set_value(self, group: str, key: str, value: float, **extra) -> dict:
        old = self._value(group, key)
        try:
            msgs = encode(group, key, value)
        except (KeyError, ValueError) as e:
            raise ToolError(str(e)) from None
        self._send(msgs)
        confirmed, new = self._confirm(group, key, value)
        return self._result(group, key, old, value, confirmed, new, **extra)

    def trigger(self, group: str, key: str, **extra) -> dict:
        self._state([group])  # connected check before sending
        self._send(encode(group, key, 1))
        return {"ok": True, "group": group, "key": key, "action": "trigger", **extra}

    def ramp(self, group: str, key: str, target: float, ramp_ms: float = 500,
             cancel: Optional[threading.Event] = None) -> dict:
        """Move a continuous control in small steps (never a jump).

        Stops between steps when the call is cancelled (`cancel`, or the event the
        async MCP wrapper installed for this thread). Failures and cancellation
        raise ToolError with the last value sent and the step index.
        """
        return self.ramp_many([(group, key, target)], ramp_ms, cancel)[0]

    def ramp_many(self, moves, ramp_ms: float = 500, cancel: Optional[threading.Event] = None) -> list[dict]:
        """Ramp several continuous controls together over the same ramp_ms.

        moves: [(group, key, target), ...]. Every step sends one value per moving
        control in a single bridge request, so the controls move in lockstep. Each
        control moves at most RAMP_MAX_STEP of its range per step; the step count is
        the largest any control needs. Steps are RAMP_INTERVAL_S or longer apart; the
        time spent sending a step is subtracted from the pause after it, so the ramp
        lasts about ramp_ms. Returns one result per move, in order.
        """
        ramp_ms = _in_range("ramp_ms", ramp_ms, 0, MAX_RAMP_MS)
        plan = []  # [group, key, old, target, delta]
        results: list[Optional[dict]] = []
        for group, key, target in moves:
            r = route_for(group, key)
            old = self._value(group, key)
            if old is None:
                raise ToolError(f"no feedback for {group} {key} yet; cannot ramp from an unknown value "
                                f"(try refresh_state)")
            delta = target - old
            if abs(delta) <= _tolerance(group, key):
                results.append(self._result(group, key, old, target, True, old, steps=0, ramp_ms=0))
                continue
            results.append(None)
            plan.append((len(results) - 1, group, key, old, target, delta, RAMP_MAX_STEP * (r.hi - r.lo)))
        if not plan:
            return results  # type: ignore[return-value]
        steps = max(1, math.ceil(ramp_ms / 1000 / RAMP_INTERVAL_S),
                    *(math.ceil(abs(p[5]) / p[6]) for p in plan))
        interval = max(RAMP_INTERVAL_S, ramp_ms / 1000 / (steps - 1)) if steps > 1 else 0.0
        last_sent: dict[int, Optional[float]] = {p[0]: None for p in plan}

        def details(step_done: int) -> dict:
            first = plan[0]
            out = {"group": first[1], "key": first[2], "old": first[3], "target": first[4],
                   "last_sent": last_sent[first[0]], "step": step_done, "steps": steps}
            if len(plan) > 1:
                out["moves"] = [{"group": p[1], "key": p[2], "old": p[3], "target": p[4],
                                 "last_sent": last_sent[p[0]]} for p in plan]
            return out

        names = ", ".join(f"{p[1]} {p[2]}" for p in plan)
        for i in range(1, steps + 1):
            if self._cancelled(cancel):
                raise ToolError(f"ramp of {names} cancelled at step {i - 1}/{steps}",
                                cancelled=True, **details(i - 1))
            t_step = self._monotonic()
            msgs, values = [], {}
            for idx, group, key, old, target, delta, _ in plan:
                values[idx] = target if i == steps else old + delta * i / steps
                msgs += encode(group, key, values[idx])
            try:
                self._send(msgs)
            except (ToolError, BridgeError) as e:
                raise ToolError(f"ramp of {names} failed at step {i}/{steps}: {e}", **details(i - 1)) from None
            last_sent.update(values)
            if i < steps:
                self._sleep(max(0.0, interval - (self._monotonic() - t_step)))
        for idx, group, key, old, target, _, _ in plan:
            confirmed, new = self._confirm(group, key, target)
            results[idx] = self._result(group, key, old, target, confirmed, new, steps=steps,
                                        ramp_ms=round(interval * (steps - 1) * 1000))
        return results  # type: ignore[return-value]

    # ── status / state ───────────────────────────────────────────────────
    @tool
    def bridge_status(self) -> dict:
        resp = self._req({"op": "ping"})
        now = self._clock()
        out = {"ok": True, "connected": resp["connected"], "port": resp.get("port"),
               "hello": resp.get("hello"),
               "last_feedback_age_s": None if resp.get("last_rx") is None else round(now - resp["last_rx"], 3)}
        hb = resp.get("heartbeat")
        out["heartbeat_age_s"] = None if not hb else round(now - hb["ts"], 3)
        if not resp["connected"]:
            reason = resp.get("disconnect_reason") or protocol.NOT_CONNECTED_MSG
            out["note"] = (reason + ". Mixxx opens controllers only at start-up: "
                           "start Mixxx after the bridge and enable the mixxx-mcp controller.")
        return out

    @tool
    def get_deck_state(self, deck: int) -> dict:
        group = _deck(deck)
        resp = self._state([group])
        entries = resp["state"].get(group, {})
        now = self._clock()
        newest = max((e["ts"] for e in entries.values()), default=None)
        return {"ok": True, "deck": deck, "group": group,
                "state": {k: e["value"] for k, e in sorted(entries.items())},
                "age_s": None if newest is None else round(now - newest, 3)}

    @tool
    def get_mixer_state(self) -> dict:
        resp = self._state(["[Master]"])
        return {"ok": True, "master": {k: e["value"] for k, e in resp["state"].get("[Master]", {}).items()}}

    @tool
    def get_all_state(self) -> dict:
        resp = self._state()
        return {"ok": True, "state": {g: {k: e["value"] for k, e in kv.items()} for g, kv in resp["state"].items()}}

    @tool
    def refresh_state(self) -> dict:
        return self.trigger(BRIDGE_GROUP, "snapshot")

    # ── transport ────────────────────────────────────────────────────────
    @tool
    def play(self, deck: int) -> dict:
        return self.set_value(_deck(deck), "play", 1.0, deck=deck)

    @tool
    def stop(self, deck: int) -> dict:
        return self.set_value(_deck(deck), "play", 0.0, deck=deck)

    @tool
    def cue(self, deck: int) -> dict:
        return self.trigger(_deck(deck), "cue_default", deck=deck)

    @tool
    def sync(self, deck: int, enabled: Optional[bool] = None) -> dict:
        group = _deck(deck)
        if enabled is None:
            enabled = not bool(self._value(group, "sync_enabled"))
        return self.set_value(group, "sync_enabled", 1.0 if enabled else 0.0, deck=deck)

    # ── mixer ────────────────────────────────────────────────────────────
    @tool
    def set_volume(self, deck: int, value: float, ramp_ms: float = 500) -> dict:
        group = _deck(deck)
        return self.ramp(group, "volume", _in_range("value", value, 0.0, 1.0), ramp_ms)

    @tool
    def set_crossfader(self, value: float, ramp_ms: float = 500) -> dict:
        return self.ramp("[Master]", "crossfader", _in_range("value", value, -1.0, 1.0), ramp_ms)

    @tool
    def set_pregain(self, deck: int, value: float) -> dict:
        group = _deck(deck)
        return self.set_value(group, "pregain", _in_range("value", value, 0.0, controls.PREGAIN_MAX), deck=deck)

    @tool
    def set_master_gain(self, value: float) -> dict:
        return self.set_value("[Master]", "gain", _in_range("value", value, 0.0, controls.MASTER_GAIN_MAX))

    @tool
    def set_eq(self, deck: int, low: Optional[float] = None, mid: Optional[float] = None,
               high: Optional[float] = None) -> dict:
        group = _deck(deck)
        bands = {k: v for k, v in (("filterLow", low), ("filterMid", mid), ("filterHigh", high)) if v is not None}
        if not bands:
            raise ToolError("pass at least one of low, mid, high")
        checked = {k: _in_range(k, v, 0.0, controls.EQ_MAX) for k, v in bands.items()}
        results = {k: self.set_value(group, k, v) for k, v in checked.items()}
        return {"ok": True, "deck": deck,
                "bands": {k: {"old": r["old"], "new": r["new"], "confirmed": r["confirmed"]} for k, r in results.items()}}

    # ── tempo ────────────────────────────────────────────────────────────
    @tool
    def set_tempo(self, deck: int, bpm: Optional[float] = None, rate_ratio: Optional[float] = None) -> dict:
        group = _deck(deck)
        if (bpm is None) == (rate_ratio is None):
            raise ToolError("pass exactly one of bpm or rate_ratio")
        if bpm is not None:
            hi = route_for(group, "bpm").hi
            return self.set_value(group, "bpm", _in_range("bpm", bpm, 1.0, hi), deck=deck)
        return self.set_value(group, "rate_ratio", _in_range("rate_ratio", rate_ratio, 0.5, 1.5), deck=deck)

    @tool
    def nudge_tempo(self, deck: int, direction: str, size: str = "small") -> dict:
        group = _deck(deck)
        if direction not in ("up", "down"):
            raise ToolError("direction must be 'up' or 'down'")
        if size not in ("small", "large"):
            raise ToolError("size must be 'small' or 'large'")
        key = f"rate_perm_{direction}_small" if size == "small" else f"rate_perm_{direction}"
        return self.trigger(group, key, deck=deck)

    # ── loops ────────────────────────────────────────────────────────────
    @tool
    def set_loop(self, deck: int, beats: Union[float, str]) -> dict:
        group = _deck(deck)
        size = _beats(beats)
        if size <= 0:
            raise ToolError("loop size must be positive")
        looping = self._value(group, "loop_enabled")
        if looping is None:
            # Unknown state: beatloop_activate is a TOGGLE, so guessing could switch an
            # active loop off. Ask the controller for a snapshot and wait briefly.
            self._send(encode(BRIDGE_GROUP, "snapshot", 1))
            resp = self._req({"op": "wait_for", "group": group, "key": "loop_enabled",
                              "timeout": self.confirm_timeout}, timeout=self.confirm_timeout + 5)
            looping = resp.get("value") if resp.get("matched") else None
        if looping is None:
            raise ToolError(f"loop state of deck {deck} unknown (no loop_enabled feedback); try refresh_state")
        looping = bool(looping)
        self._send(encode(group, "beatloop_size", size))
        if not looping:
            # beatloop_activate toggles (loopingcontrol.cpp slotBeatLoopToggle), so only
            # press it when no loop is active; setting beatloop_size resizes an active loop.
            self._send(encode(group, "beatloop_activate", 1))
        on, _ = self._confirm(group, "loop_enabled", 1.0)
        size_ok, got = self._confirm(group, "beatloop_size", size)
        out = {"ok": True, "deck": deck, "beats": size, "beatloop_size": got,
               "loop_enabled": 1.0 if on else 0.0, "resized_active_loop": looping, "confirmed": on and size_ok}
        if not out["confirmed"]:
            out["warning"] = "Mixxx did not confirm the loop (is a track loaded and analysed?)"
        return out

    @tool
    def exit_loop(self, deck: int) -> dict:
        group = _deck(deck)
        if self._value(group, "loop_enabled") == 0.0:  # only a KNOWN 0 skips; unknown still sends
            return {"ok": True, "deck": deck, "old": 0.0, "new": 0.0, "note": "no loop active; nothing sent"}
        # loop_enabled = 0 disables without ever re-enabling (reloop_toggle would toggle).
        return self.set_value(group, "loop_enabled", 0.0, deck=deck)

    @tool
    def halve_loop(self, deck: int) -> dict:
        return self.trigger(_deck(deck), "loop_halve", deck=deck)

    @tool
    def double_loop(self, deck: int) -> dict:
        return self.trigger(_deck(deck), "loop_double", deck=deck)

    @tool
    def beatjump(self, deck: int, beats: Union[float, str]) -> dict:
        group = _deck(deck)
        b = _beats(beats) if beats not in (0, "0") else 0.0
        if b == 0:
            raise ToolError("beats must not be 0")
        self._state([group])
        # [ChannelN] beatjump jumps by its signed value on every write (even a repeated
        # one) and leaves beatjump_size, which the user sees in the GUI, untouched.
        self._send(encode(group, "beatjump", b))
        return {"ok": True, "deck": deck, "beats": b}

    # ── track loading / transitions ──────────────────────────────────────
    @tool
    def load_track(self, deck: int, path: str) -> dict:
        group = _deck(deck)
        try:
            return self.loader.load(deck, group, path)
        except LoadError as e:
            raise ToolError(str(e), **e.details) from None

    @staticmethod
    def _sync_mode(sync) -> str:
        if sync is True or sync is None:
            return "lock"
        if sync is False:
            return "off"
        if isinstance(sync, str) and sync.lower() in ("lock", "tempo", "off"):
            return sync.lower()
        raise ToolError(f"sync must be true/false or 'lock', 'tempo', 'off', got {sync!r}")

    @staticmethod
    def _side(deck: int, entries: dict) -> tuple[float, bool]:
        """Crossfader side of a deck (-1 left, 0 center, 1 right) and whether it was reported."""
        o = entries.get("orientation")
        if o in ORIENTATION_SIDE:
            return ORIENTATION_SIDE[o], True
        return (-1.0 if deck % 2 == 1 else 1.0), False

    @tool
    def crossfade(self, from_deck: int, to_deck: int, bars: int = 16, sync=True,
                  start_to_deck: bool = True, fade_volumes: bool = False, force: bool = False) -> dict:
        gf, gt = _deck(from_deck), _deck(to_deck)
        if gf == gt:
            raise ToolError("from_deck and to_deck must differ")
        if isinstance(bars, bool) or not isinstance(bars, int) or not 1 <= bars <= MAX_CROSSFADE_BARS:
            raise ToolError(f"bars must be a whole number 1..{MAX_CROSSFADE_BARS}, got {bars!r}")
        mode = self._sync_mode(sync)
        state = self._state([gf, gt, "[Master]", MIXER_PROFILE])["state"]
        f = {k: e["value"] for k, e in state.get(gf, {}).items()}
        t = {k: e["value"] for k, e in state.get(gt, {}).items()}
        xfader = state.get("[Master]", {}).get("crossfader", {}).get("value")

        if f.get("play") != 1.0:
            raise ToolError(f"deck {from_deck} is not playing; a crossfade starts from a playing deck")
        if t.get("track_loaded") != 1.0:
            raise ToolError(f"deck {to_deck} has no track loaded (use load_track first)")
        from_bpm = f.get("bpm") or 0.0
        if from_bpm <= 0:
            raise ToolError(f"BPM of deck {from_deck} is unknown (track not analysed yet?)")
        to_file_bpm = t.get("file_bpm") or 0.0
        to_bpm = t.get("bpm") or 0.0
        ref = to_file_bpm if mode != "off" else to_bpm
        if ref <= 0:
            raise ToolError(f"BPM of deck {to_deck} is unknown (track not analysed yet?)")
        diff = abs(ref / from_bpm - 1)
        if diff > BPM_MATCH_LIMIT + 1e-9 and not force:
            raise ToolError(f"tempos differ by {diff * 100:.1f} % (deck {from_deck} {from_bpm:.2f} BPM, "
                            f"deck {to_deck} {ref:.2f} BPM{' original' if mode != 'off' else ''}); more "
                            f"than {BPM_MATCH_LIMIT * 100:.0f} % sounds bad when matched. Pass force=true "
                            f"to crossfade anyway.", from_bpm=from_bpm, to_bpm=ref)

        side_from, known_from = self._side(from_deck, f)
        side_to, known_to = self._side(to_deck, t)
        # Preferences > Mixer "reverse crossfader": -1 then plays the right side
        reverse = state.get(MIXER_PROFILE, {}).get("xFaderReverse", {}).get("value")
        if reverse == 1.0:
            side_from, side_to = -side_from, -side_to
        use_xfader = side_from != 0.0 and side_to != 0.0 and side_from != side_to
        if not use_xfader and not fade_volumes:
            raise ToolError(f"deck {from_deck} and deck {to_deck} are not on opposite crossfader sides "
                            f"(sides {side_from:g} and {side_to:g}); the crossfader cannot move between "
                            f"them. Pass fade_volumes=true to crossfade with the channel faders only.")
        if use_xfader and xfader is None:
            raise ToolError("no feedback for [Master] crossfader yet (try refresh_state)")
        if mode == "tempo" and not 0.5 <= from_bpm / to_file_bpm <= 1.5:
            raise ToolError(f"matching {to_file_bpm:.2f} to {from_bpm:.2f} BPM needs rate_ratio "
                            f"{from_bpm / to_file_bpm:.3f}, outside 0.5..1.5")
        duration_s = bars * 4 * 60.0 / from_bpm
        if duration_s * 1000 > MAX_RAMP_MS:
            raise ToolError(f"{bars} bars at {from_bpm:.2f} BPM take {duration_s:.1f} s, longer than the "
                            f"{MAX_RAMP_MS / 1000:g} s limit; use fewer bars")

        changes: list[dict] = []
        warnings: list[str] = []

        def record(r: dict) -> None:
            changes.append({"group": r["group"], "key": r["key"], "old": r["old"], "new": r["new"],
                            "confirmed": r["confirmed"]})
            if not r["confirmed"]:
                warnings.append(r["warning"])

        try:
            # 1. tempo
            if mode == "lock":
                if t.get("sync_enabled") != 1.0:
                    record(self.set_value(gt, "sync_enabled", 1.0))
            elif mode == "tempo":
                record(self.set_value(gt, "rate_ratio", from_bpm / to_file_bpm))
            bpm_matched, to_bpm_now = (True, to_bpm)
            if mode != "off":
                bpm_matched, to_bpm_now = self._wait(gt, "bpm", from_bpm, tolerance=0.05,
                                                     timeout=self.confirm_timeout)
                if t.get("bpm") != to_bpm_now:
                    changes.append({"group": gt, "key": "bpm", "old": t.get("bpm"), "new": to_bpm_now,
                                    "confirmed": bpm_matched})
                if mode == "lock":
                    # sync moves the to-deck's tempo slider; it stays there after the fade
                    ratio_now = self._value(gt, "rate_ratio")
                    if ratio_now is not None and ratio_now != t.get("rate_ratio"):
                        changes.append({"group": gt, "key": "rate_ratio", "old": t.get("rate_ratio"),
                                        "new": ratio_now, "confirmed": True})
                if not bpm_matched:
                    warnings.append(f"deck {to_deck} reports {to_bpm_now} BPM, not deck {from_deck}'s "
                                    f"{from_bpm:.2f} (sync mode {mode})")
            # 2. start
            started = False
            if start_to_deck and t.get("play") != 1.0:
                r = self.set_value(gt, "play", 1.0)
                record(r)
                if not r["confirmed"]:
                    raise ToolError(f"deck {to_deck} did not start playing; crossfader left untouched")
                started = True
            # 3. fade
            moves = []
            if use_xfader:
                moves.append(("[Master]", "crossfader", side_to))
            if fade_volumes:
                moves += [(gt, "volume", 1.0), (gf, "volume", 0.0)]
            t_fade = self._monotonic()
            ramped = self.ramp_many(moves, duration_s * 1000)
            elapsed = self._monotonic() - t_fade
            for r in ramped:
                record(r)
        except ToolError as e:
            e.details.setdefault("changes", changes)
            raise
        out = {"ok": True, "from_deck": from_deck, "to_deck": to_deck, "sync": mode,
               "changes": changes,
               "timing": {"bars": bars, "beats": bars * 4, "bpm": from_bpm, "duration_s": round(duration_s, 3),
                          "elapsed_s": round(elapsed, 3), "steps": max(r["steps"] for r in ramped),
                          "ramp_ms": max(r["ramp_ms"] for r in ramped)},
               "started_to_deck": started,
               "crossfader": {"used": use_xfader, "from_side": side_from, "to_side": side_to,
                              "reversed": None if reverse is None else reverse == 1.0,
                              "orientation_reported": known_from and known_to}}
        if use_xfader and xfader is not None and abs(xfader - side_from) > 1e-3:
            warnings.append(f"the crossfader started at {xfader:g}, not on deck {from_deck}'s side "
                            f"{side_from:g}, so deck {to_deck} was partly audible from the start")
        if warnings:
            out["warnings"] = warnings
        return out

    # ── hotcues ──────────────────────────────────────────────────────────
    def _hotcue(self, deck: int, slot: int, action: str) -> dict:
        group = _deck(deck)
        if not isinstance(slot, int) or not 1 <= slot <= controls.HOTCUE_SLOTS:
            raise ToolError(f"slot must be 1-{controls.HOTCUE_SLOTS}")
        return self.trigger(group, f"hotcue_{slot}_{action}", deck=deck, slot=slot)

    @tool
    def set_hotcue(self, deck: int, slot: int) -> dict:
        return self._hotcue(deck, slot, "set")

    @tool
    def goto_hotcue(self, deck: int, slot: int) -> dict:
        return self._hotcue(deck, slot, "goto")

    @tool
    def clear_hotcue(self, deck: int, slot: int) -> dict:
        return self._hotcue(deck, slot, "clear")

    # ── effects / raw ────────────────────────────────────────────────────
    @tool
    def toggle_effect(self, unit: int, effect: int, enabled: bool) -> dict:
        if unit not in (1, 2, 3, 4) or effect not in (1, 2, 3):
            raise ToolError("unit must be 1-4 and effect 1-3")
        return self.set_value(f"[EffectRack1_EffectUnit{unit}_Effect{effect}]", "enabled", 1.0 if enabled else 0.0)

    @tool
    def set_effect_mix(self, unit: int, value: float) -> dict:
        if unit not in (1, 2, 3, 4):
            raise ToolError("unit must be 1-4")
        return self.set_value(f"[EffectRack1_EffectUnit{unit}]", "mix", _in_range("value", value, 0.0, 1.0))

    @tool
    def send_control(self, group: str, key: str, value: float) -> dict:
        if not controls.is_mapped(group, key):
            raise ToolError(f"{group} {key} is not in the CC map (see 'python -m src.controls')")
        r = route_for(group, key)
        if r.encoding == "trigger":
            return self.trigger(group, key) if value else {"ok": True, "group": group, "key": key, "note": "0 ignored"}
        if r.lo is not None:
            _in_range("value", value, r.lo, r.hi)
        else:
            _finite("value", value)
        if r.encoding == "binary":
            value = 1.0 if value else 0.0  # what Mixxx will report back
        if r.encoding in ("rel", "raw", "sbeats"):
            # Relative / one-shot values: feedback may not equal the sent value.
            try:
                self._state([group])
                self._send(encode(group, key, value))
            except ValueError as e:
                raise ToolError(str(e)) from None
            return {"ok": True, "group": group, "key": key, "value": value}
        return self.set_value(group, key, value)
