"""state.py - thread-safe cache of the Mixxx state reported by the controller script.

Fed by the bridge from decoded SysEx records (src/protocol.py). Every value
keeps the time it arrived, so callers can tell fresh feedback from old.

Connection state: the controller counts as connected only after a hello
received by THIS cache (i.e. since this bridge process started) and while
records keep arriving: a bye disconnects, and so does silence for more than
`stale_after` seconds (protocol.HEARTBEAT_TIMEOUT; the controller script sends
a heartbeat every protocol.HEARTBEAT_INTERVAL seconds). A new record after a
timeout reconnects.

Why the hello is required: Mixxx 2.5.6 subscribes its controller input to the
bridge's OUT port only at Mixxx start-up (documentation/arc42/08-concepts.md). After a
bridge restart under a running Mixxx, feedback (heartbeats, state) can still
arrive when ALSA reuses the old client id, but commands no longer reach
Mixxx. Only a hello proves that Mixxx started (and subscribed) after us.

Timestamps of values and of last_rx are Unix time (`clock`, for wait_for's
`after`); the staleness check uses a monotonic clock, so wall-clock jumps
cannot connect or disconnect the controller.
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Iterable, Optional

from . import protocol
from .protocol import Bye, Heartbeat, Hello, Record, StateUpdate


class StateCache:
    def __init__(self, clock: Callable[[], float] = time.time,
                 stale_after: float = protocol.HEARTBEAT_TIMEOUT,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._monotonic = monotonic
        self._last_rx_mono: Optional[float] = None
        self.stale_after = stale_after
        self._heartbeat: Optional[dict] = None
        self._bye = False
        self._cond = threading.Condition()
        self._values: dict[str, dict[str, tuple[float, float]]] = {}
        self._last_rx: Optional[float] = None
        self._connected = False
        self._hello: Optional[dict] = None

    # ── writes ───────────────────────────────────────────────────────────
    def apply(self, records: Iterable[Record], ts: Optional[float] = None) -> int:
        """Apply decoded records in order. Returns the number of state updates."""
        records = list(records)
        if not records:
            return 0
        now = self._clock() if ts is None else ts
        n = 0
        with self._cond:
            for rec in records:
                if isinstance(rec, Hello):
                    # New controller session (Mixxx (re)started): forget old state.
                    self._values.clear()
                    self._hello = {"controller": rec.controller, "version": rec.version, "ts": now}
                    self._connected = True
                    self._bye = False
                elif isinstance(rec, Bye):
                    self._connected = False
                    self._bye = True
                elif isinstance(rec, Heartbeat):
                    self._heartbeat = {"seq": rec.seq, "ts": now}
                    self._connected = True
                    self._bye = False
                elif isinstance(rec, StateUpdate):
                    self._values.setdefault(rec.group, {})[rec.key] = (rec.value, now)
                    self._connected = True
                    self._bye = False
                    n += 1
            self._last_rx = now
            self._last_rx_mono = self._monotonic()
            self._cond.notify_all()
        return n

    # ── reads ────────────────────────────────────────────────────────────
    def _stale_age(self) -> Optional[float]:
        """Seconds since the last record if that exceeds stale_after, else None."""
        if self._last_rx_mono is None:
            return None
        age = self._monotonic() - self._last_rx_mono
        return age if age > self.stale_after else None

    def _reason(self) -> Optional[str]:
        if not self._connected:
            return protocol.BYE_MSG if self._bye else protocol.NOT_CONNECTED_MSG
        if self._hello is None:
            return protocol.NO_HELLO_MSG
        age = self._stale_age()
        return None if age is None else protocol.stale_msg(age)

    @property
    def connected(self) -> bool:
        with self._cond:
            return self._reason() is None

    def disconnect_reason(self) -> Optional[str]:
        """None while connected, else why not (never connected, feedback without
        hello since bridge start, bye, heartbeat timeout)."""
        with self._cond:
            return self._reason()

    @property
    def heartbeat(self) -> Optional[dict]:
        with self._cond:
            return dict(self._heartbeat) if self._heartbeat else None

    @property
    def last_rx(self) -> Optional[float]:
        with self._cond:
            return self._last_rx

    @property
    def hello(self) -> Optional[dict]:
        with self._cond:
            return dict(self._hello) if self._hello else None

    def get(self, group: str, key: str) -> Optional[tuple[float, float]]:
        with self._cond:
            return self._values.get(group, {}).get(key)

    def snapshot(self, groups: Optional[Iterable[str]] = None) -> dict:
        with self._cond:
            wanted = self._values.keys() if groups is None else [g for g in groups if g in self._values]
            return {g: {k: {"value": v, "ts": t} for k, (v, t) in self._values[g].items()} for g in wanted}

    def wait_for(self, group: str, key: str, equals: Optional[float] = None, tolerance: float = 0.0,
                 after: Optional[float] = None, timeout: float = 2.0) -> tuple[bool, Optional[float], Optional[float]]:
        """Block until (group, key) has a value matching the condition.

        Condition: a value exists, its timestamp is > after (if given) and it
        is within tolerance of equals (if given). Returns (matched, value, ts)
        with the latest value seen, matched or not.
        """
        deadline = time.monotonic() + timeout

        def check():
            entry = self._values.get(group, {}).get(key)
            if entry is None:
                return False, None, None
            value, ts = entry
            ok = (after is None or ts > after) and (equals is None or abs(value - equals) <= tolerance)
            return ok, value, ts

        with self._cond:
            while True:
                matched, value, ts = check()
                remaining = deadline - time.monotonic()
                if matched or remaining <= 0:
                    return matched, value, ts
                self._cond.wait(remaining)
