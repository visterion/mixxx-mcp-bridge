"""controls.py - the single CC map for commands Python -> Mixxx.

This table is the only source of truth for which MIDI Control Change
message drives which Mixxx control. The controller script
(`mixxx-mcp.js`) must route exactly these (status, cc) pairs; a
test compares the two maps. State flows the other way as SysEx text (see
`src/protocol.py`) and needs no CC map.

Layout (status byte = 0xB0 | MIDI channel):

  0xB0..0xB3  deck controls for [Channel1]..[Channel4]; identical CC layout
              per deck, so every deck has its own nudge/beatjump/loop CCs.
  0xB4        global: [Master], effect units, library navigation,
              [PreviewDeck1], bridge helpers.
  0xB5        hotcues of all four decks (own channel, so they can never
              collide with the deck or master CCs again).

Encodings (`CCRoute.encoding`):

  binary    value 127 -> 1.0, 0 -> 0.0 (the JS treats >= 64 as 1).
  trigger   Python sends 127 once; the JS performs a press (1) and a
            release (0) of the push button. A value of 0 is ignored.
  u14_msb / u14_lsb
            14-bit linear value split over two adjacent CCs. Python always
            sends the MSB first, then the LSB; the receiver applies the value
            when the LSB arrives, using the last MSB seen on the MSB CC.
            code = round((v - lo) / (hi - lo) * 16382), clamped to 0..16382
            value = lo + code * (hi - lo) / 16382  (evaluate in this order)
            16382 instead of 16383 makes lo, hi and the midpoint exact
            (volume 0.5/1.0, crossfader 0.0, rate_ratio 1.0). A code of 16383
            is treated as 16382. Resolution is (hi - lo) / 16382.
  beats     value = index into BEAT_SIZES (1/32 .. 64 beats).
  sbeats    signed beat count: value = index into BEAT_SIZES, plus 64 for a
            negative count (0..11 -> +size, 64..75 -> -size). Used for
            [ChannelN] beatjump, which jumps by its (signed) value on every
            write, even when the value repeats (loopingcontrol.cpp, ControlObject
            "beatjump" with bIgnoreNops=false, slotBeatJump).
  raw       value = the CC value itself (0..127), e.g. sort_column 11.
  rel       signed delta: value = CC value - 64 (-64..+63).

The u14 ranges are Mixxx 2.5.6's own control ranges. No volume caps by design:
values are validated only against Mixxx's own control ranges; fader and
crossfader moves ramp because that is musical:
  volume 0..1 (enginemixer.cpp, -20..0 dB taper, linear value),
  pregain 0..10^(12/20) (enginepregain.cpp, -12..+12 dB, linear value),
  [Master] gain 0..10^(14/20) (enginemixer.cpp#L110, -14..+14 dB),
  filterLow/Mid/High 0..4 (aliases of the default Bessel4 EQ parameters,
  effects/backends/builtin/equalizer_util.h), crossfader -1..1.
"""

from __future__ import annotations

import json
import sys
from typing import NamedTuple, Optional

DECK_STATUS = {1: 0xB0, 2: 0xB1, 3: 0xB2, 4: 0xB3}
GLOBAL_STATUS = 0xB4
HOTCUE_STATUS = 0xB5

U14_MAX_CODE = 16382

# Mixxx accepts beatloop_size / beatjump_size from 1/32 up to 512 beats
# (loopingcontrol.cpp s_dBeatSizes); the tools expose 1/32 .. 64.
PREGAIN_MAX = 10 ** (12 / 20)  # +12 dB, ControlAudioTaperPot(-12, 12)
MASTER_GAIN_MAX = 10 ** (14 / 20)  # +14 dB, ControlAudioTaperPot(-14, 14)
EQ_MAX = 4.0

BEAT_SIZES = (0.03125, 0.0625, 0.125, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 64.0)

SBEATS_NEGATIVE = 64  # sign flag of the "sbeats" encoding

HOTCUE_SLOTS = 8
HOTCUE_ACTIONS = ("set", "goto", "clear")

# Bridge helper "control": not a Mixxx control. The JS answers a trigger on it
# by re-sending its full state snapshot as SysEx.
BRIDGE_GROUP = "[mixxx-mcp]"


class CCRoute(NamedTuple):
    status: int
    cc: int
    group: str
    key: str
    encoding: str
    lo: Optional[float] = None
    hi: Optional[float] = None


# Per-deck layout: (cc, key, encoding, lo, hi). u14 entries occupy cc and cc+1.
_DECK_LAYOUT = [
    (0, "play", "binary", None, None),
    (1, "cue_default", "trigger", None, None),
    (2, "sync_enabled", "binary", None, None),
    (3, "loop_enabled", "binary", None, None),  # 0 = exit loop, never re-enables
    (4, "beatloop_activate", "trigger", None, None),
    (5, "reloop_toggle", "trigger", None, None),
    (6, "loop_halve", "trigger", None, None),
    (7, "loop_double", "trigger", None, None),
    (8, "beatloop_size", "beats", None, None),
    (9, "beatjump_size", "beats", None, None),
    (10, "beatjump_forward", "trigger", None, None),
    (11, "beatjump_backward", "trigger", None, None),
    (12, "rate_perm_up_small", "trigger", None, None),
    (13, "rate_perm_down_small", "trigger", None, None),
    (14, "rate_perm_up", "trigger", None, None),
    (15, "rate_perm_down", "trigger", None, None),
    (16, "LoadSelectedTrack", "trigger", None, None),
    (17, "eject", "trigger", None, None),
    (18, "beatjump", "sbeats", None, None),  # signed jump; leaves beatjump_size alone
    (36, "beats_translate_curpos", "trigger", None, None),  # set beatgrid beat at current position
    (20, "volume", "u14", 0.0, 1.0),
    (22, "pregain", "u14", 0.0, PREGAIN_MAX),
    (24, "bpm", "u14", 0.0, 327.64),  # 0.02 BPM steps
    (26, "rate_ratio", "u14", 0.5, 1.5),
    (28, "filterLow", "u14", 0.0, EQ_MAX),
    (30, "filterMid", "u14", 0.0, EQ_MAX),
    (32, "filterHigh", "u14", 0.0, EQ_MAX),
]

# Global layout on GLOBAL_STATUS: (cc, group, key, encoding, lo, hi).
_GLOBAL_LAYOUT = [
    (0, "[Master]", "crossfader", "u14", -1.0, 1.0),
    (2, "[Master]", "gain", "u14", 0.0, MASTER_GAIN_MAX),
    *[(10 + 2 * (u - 1), f"[EffectRack1_EffectUnit{u}]", "mix", "u14", 0.0, 1.0) for u in range(1, 5)],
    *[
        (20 + 3 * (u - 1) + (e - 1), f"[EffectRack1_EffectUnit{u}_Effect{e}]", "enabled", "binary", None, None)
        for u in range(1, 5)
        for e in range(1, 4)
    ],
    (40, "[Playlist]", "SelectPlaylist", "rel", None, None),
    (41, "[Playlist]", "SelectTrackKnob", "rel", None, None),
    (42, "[Library]", "clear_search", "trigger", None, None),
    (43, "[Library]", "sort_column", "raw", None, None),
    (44, "[Library]", "sort_order", "raw", None, None),
    (50, "[PreviewDeck1]", "LoadSelectedTrack", "trigger", None, None),
    (51, "[PreviewDeck1]", "eject", "trigger", None, None),
    (52, "[PreviewDeck1]", "play", "binary", None, None),
    (120, BRIDGE_GROUP, "snapshot", "trigger", None, None),
]


def hotcue_cc(deck: int, slot: int, action: str) -> int:
    return (deck - 1) * 24 + (slot - 1) * 3 + HOTCUE_ACTIONS.index(action)


def _expand(status, cc, group, key, encoding, lo, hi):
    if encoding == "u14":
        return [
            CCRoute(status, cc, group, key, "u14_msb", lo, hi),
            CCRoute(status, cc + 1, group, key, "u14_lsb", lo, hi),
        ]
    return [CCRoute(status, cc, group, key, encoding, lo, hi)]


def _build() -> list[CCRoute]:
    rows: list[CCRoute] = []
    for deck, status in DECK_STATUS.items():
        for cc, key, enc, lo, hi in _DECK_LAYOUT:
            rows += _expand(status, cc, f"[Channel{deck}]", key, enc, lo, hi)
    for cc, group, key, enc, lo, hi in _GLOBAL_LAYOUT:
        rows += _expand(GLOBAL_STATUS, cc, group, key, enc, lo, hi)
    for deck in DECK_STATUS:
        for slot in range(1, HOTCUE_SLOTS + 1):
            for action in HOTCUE_ACTIONS:
                rows.append(CCRoute(HOTCUE_STATUS, hotcue_cc(deck, slot, action),
                                    f"[Channel{deck}]", f"hotcue_{slot}_{action}", "trigger"))
    return rows


_ROUTES: tuple[CCRoute, ...] = tuple(_build())
_BY_CONTROL: dict[tuple[str, str], CCRoute] = {}
for _r in _ROUTES:
    if _r.encoding != "u14_lsb":
        _BY_CONTROL[(_r.group, _r.key)] = _r
_BY_PAIR: dict[tuple[int, int], CCRoute] = {(r.status, r.cc): r for r in _ROUTES}


def cc_map() -> list[CCRoute]:
    """The full CC map as rows (status, cc, group, key, encoding, lo, hi).

    This is the interface the JS-parity test (tests/test_js_map_matches_python.py) compares against.
    """
    return list(_ROUTES)


def cc_map_json() -> dict:
    return {
        "routes": [r._asdict() for r in _ROUTES],
        "beat_sizes": list(BEAT_SIZES),
        "u14_max_code": U14_MAX_CODE,
        "sbeats_negative": SBEATS_NEGATIVE,
    }


def route_for(group: str, key: str) -> CCRoute:
    """Primary route of a control (the MSB row for u14). KeyError if unmapped."""
    return _BY_CONTROL[(group, key)]


def is_mapped(group: str, key: str) -> bool:
    return (group, key) in _BY_CONTROL


def resolution(group: str, key: str) -> float:
    r = route_for(group, key)
    if r.lo is None:
        raise ValueError(f"{group} {key} is not a continuous control")
    return (r.hi - r.lo) / U14_MAX_CODE


def beat_size_index(beats: float) -> int:
    for i, size in enumerate(BEAT_SIZES):
        if abs(size - beats) < 1e-9:
            return i
    raise ValueError(
        f"unsupported beat size {beats}; allowed: 1/32, 1/16, 1/8, 1/4, 1/2, 1, 2, 4, 8, 16, 32, 64"
    )


def encode(group: str, key: str, value: float) -> list[tuple[int, int, int]]:
    """Encode one control write as the list of CC messages to send, in order."""
    r = route_for(group, key)
    if r.encoding == "binary":
        return [(r.status, r.cc, 127 if value else 0)]
    if r.encoding == "trigger":
        return [(r.status, r.cc, 127)]
    if r.encoding == "u14_msb":
        frac = (float(value) - r.lo) / (r.hi - r.lo)
        code = max(0, min(U14_MAX_CODE, round(frac * U14_MAX_CODE)))
        return [(r.status, r.cc, code >> 7), (r.status, r.cc + 1, code & 0x7F)]
    if r.encoding == "beats":
        return [(r.status, r.cc, beat_size_index(value))]
    if r.encoding == "sbeats":
        if value == 0:
            raise ValueError(f"{group} {key}: beat count must not be 0")
        return [(r.status, r.cc, beat_size_index(abs(value)) + (SBEATS_NEGATIVE if value < 0 else 0))]
    if r.encoding == "raw":
        v = int(value)
        if v != value or not 0 <= v <= 127:
            raise ValueError(f"{group} {key}: raw value must be an integer 0..127, got {value}")
        return [(r.status, r.cc, v)]
    if r.encoding == "rel":
        v = int(value)
        if v != value or not -64 <= v <= 63:
            raise ValueError(f"{group} {key}: relative value must be an integer -64..63, got {value}")
        return [(r.status, r.cc, v + 64)]
    raise AssertionError(f"unhandled encoding {r.encoding}")


class CCDecoder:
    """Reference decoder: what the controller script must do with each CC.

    feed() returns ("set", group, key, value), ("trigger", group, key, 1.0)
    or None (unknown CC, LSB without MSB, MSB waiting for its LSB, trigger
    release, out-of-range beat index). The controller script must behave the same way.
    """

    def __init__(self) -> None:
        self._msb: dict[tuple[int, int], int] = {}

    def feed(self, status: int, cc: int, value: int):
        r = _BY_PAIR.get((status, cc))
        if r is None:
            return None
        enc = r.encoding
        if enc == "binary":
            return ("set", r.group, r.key, 1.0 if value >= 64 else 0.0)
        if enc == "trigger":
            return ("trigger", r.group, r.key, 1.0) if value > 0 else None
        if enc == "u14_msb":
            self._msb[(status, cc)] = value
            return None
        if enc == "u14_lsb":
            msb = self._msb.get((status, cc - 1))
            if msb is None:
                return None
            code = min((msb << 7) | value, U14_MAX_CODE)
            return ("set", r.group, r.key, r.lo + code * (r.hi - r.lo) / U14_MAX_CODE)
        if enc == "beats":
            if value >= len(BEAT_SIZES):
                return None
            return ("set", r.group, r.key, BEAT_SIZES[value])
        if enc == "sbeats":
            idx = value & ~SBEATS_NEGATIVE
            if idx >= len(BEAT_SIZES):
                return None
            size = BEAT_SIZES[idx]
            return ("set", r.group, r.key, -size if value & SBEATS_NEGATIVE else size)
        if enc == "raw":
            return ("set", r.group, r.key, float(value))
        if enc == "rel":
            return ("set", r.group, r.key, float(value - 64))
        return None


def resolve_channel(deck: int) -> str:
    if deck not in DECK_STATUS:
        raise ValueError(f"deck must be 1-4, got {deck}")
    return f"[Channel{deck}]"


if __name__ == "__main__":
    if "--json" in sys.argv[1:]:
        json.dump(cc_map_json(), sys.stdout, indent=1)
        sys.stdout.write("\n")
    else:
        for row in _ROUTES:
            print(f"0x{row.status:02X} {row.cc:3d} {row.group} {row.key} {row.encoding}"
                  + (f" {row.lo}..{row.hi}" if row.lo is not None else ""))
