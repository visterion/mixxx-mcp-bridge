"""server.py - thin FastMCP client of the mixxx-mcp bridge.

  MCP tool -> src.ops.MixxxOps -> Unix socket (JSON lines) -> bridge -> MIDI CC -> Mixxx
  Mixxx -> SysEx state -> bridge state cache -> get_state over the socket -> MCP tool

This process never opens MIDI ports (only the long-lived bridge does), so any
number of Claude sessions can run it at the same time. Nothing is printed on
stdout: in stdio mode stdout is the MCP channel; logs go to stderr.
"""

from __future__ import annotations

import logging
import sys
import threading
from typing import Callable, Optional, Union

import anyio
from mcp.server.fastmcp import FastMCP

from .ops import MixxxOps

logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(name)s %(levelname)s %(message)s")

ops = MixxxOps()

mcp = FastMCP(
    name="mixxx-mcp",
    instructions=(
        "Control and read Mixxx 2.5.x through the mixxx-mcp bridge. "
        "Every write reports old -> new from Mixxx's own feedback. Start order: bridge, then Mixxx, "
        "then this server; if tools say 'bridge not running' or 'Mixxx controller not connected', "
        "call bridge_status. Fader and crossfader moves are smooth ramps (ramp_ms). "
        "Tempo is set with set_tempo (bpm or rate_ratio), never via the rate slider. "
        "load_track loads a file from the music folder (MIXXX_MCP_MUSIC_ROOT, default ~/Music) through "
        "the library view (it moves the user's library selection); crossfade mixes from one deck to "
        "another over N bars."
    ),
)

async def _call(fn: Callable, *args) -> dict:
    """Run a blocking ops call in a worker thread so the MCP event loop stays responsive.

    mcp 1.30 FastMCP calls sync tools directly on the event loop
    (fastmcp/utilities/func_metadata.py), which would freeze pings and
    cancellation for the length of a ramp. On cancellation (MCP
    notifications/cancelled cancels the request scope) the cancel event is set,
    so a running ramp stops before its next step; the worker is abandoned and
    finishes on its own.
    """
    cancel = threading.Event()

    def run() -> dict:
        owner = getattr(fn, "__self__", None)
        if owner is not None and hasattr(owner, "set_cancel_event"):
            owner.set_cancel_event(cancel)
        try:
            return fn(*args)
        finally:
            if owner is not None and hasattr(owner, "set_cancel_event"):
                owner.set_cancel_event(None)

    try:
        return await anyio.to_thread.run_sync(run, abandon_on_cancel=True)
    except anyio.get_cancelled_exc_class():
        cancel.set()
        raise


W = {"readOnlyHint": False}
R = {"readOnlyHint": True, "idempotentHint": True}


# ── status / state ───────────────────────────────────────────────────────────

@mcp.tool(annotations=R)
async def bridge_status() -> dict:
    """Bridge and controller status: connected, age of the last feedback, port name."""
    return await _call(ops.bridge_status)


@mcp.tool(annotations=R)
async def get_deck_state(deck: int) -> dict:
    """All state Mixxx reported for a deck (play, bpm, rate_ratio, volume, loop, ...). deck: 1-4."""
    return await _call(ops.get_deck_state, deck)


@mcp.tool(annotations=R)
async def get_mixer_state() -> dict:
    """[Master] state: crossfader, gain."""
    return await _call(ops.get_mixer_state)


@mcp.tool(annotations=R)
async def get_all_state() -> dict:
    """Every group and key in the bridge's state cache."""
    return await _call(ops.get_all_state)


@mcp.tool(annotations=W)
async def refresh_state() -> dict:
    """Ask the controller script to re-send its full state snapshot."""
    return await _call(ops.refresh_state)


# ── transport ────────────────────────────────────────────────────────────────

@mcp.tool(annotations={**W, "idempotentHint": True})
async def play(deck: int) -> dict:
    """Start playback. deck: 1-4."""
    return await _call(ops.play, deck)


@mcp.tool(annotations={**W, "idempotentHint": True})
async def stop(deck: int) -> dict:
    """Pause playback. deck: 1-4."""
    return await _call(ops.stop, deck)


@mcp.tool(annotations=W)
async def cue(deck: int) -> dict:
    """Press and release CUE. deck: 1-4."""
    return await _call(ops.cue, deck)


@mcp.tool(annotations=W)
async def sync(deck: int, enabled: Optional[bool] = None) -> dict:
    """Set sync_enabled (true/false), or toggle it when enabled is omitted. deck: 1-4."""
    return await _call(ops.sync, deck, enabled)


# ── mixer ────────────────────────────────────────────────────────────────────

@mcp.tool(annotations={**W, "idempotentHint": True})
async def set_volume(deck: int, value: float, ramp_ms: float = 500) -> dict:
    """Move a channel fader smoothly to value (0.0-1.0) over ramp_ms (small steps, never a jump)."""
    return await _call(ops.set_volume, deck, value, ramp_ms)


@mcp.tool(annotations={**W, "idempotentHint": True})
async def set_crossfader(value: float, ramp_ms: float = 500) -> dict:
    """Move the crossfader smoothly to value (-1.0 = deck 1 side, 0 = center, 1.0 = deck 2 side)."""
    return await _call(ops.set_crossfader, value, ramp_ms)


@mcp.tool(annotations={**W, "idempotentHint": True})
async def set_pregain(deck: int, value: float) -> dict:
    """Set a deck's pregain (trim). Linear gain: 1.0 = 0 dB, 2.0 = +6 dB, max 3.98 = +12 dB."""
    return await _call(ops.set_pregain, deck, value)


@mcp.tool(annotations={**W, "idempotentHint": True})
async def set_master_gain(value: float) -> dict:
    """Set [Master] gain. Linear gain: 1.0 = 0 dB, max 5.01 = +14 dB."""
    return await _call(ops.set_master_gain, value)


@mcp.tool(annotations={**W, "idempotentHint": True})
async def set_eq(deck: int, low: Optional[float] = None, mid: Optional[float] = None,
           high: Optional[float] = None) -> dict:
    """Set EQ bands (0.0-4.0, 1.0 = neutral). Pass only the bands to change. deck: 1-4."""
    return await _call(ops.set_eq, deck, low, mid, high)


# ── tempo ────────────────────────────────────────────────────────────────────

@mcp.tool(annotations={**W, "idempotentHint": True})
async def set_tempo(deck: int, bpm: Optional[float] = None, rate_ratio: Optional[float] = None) -> dict:
    """Set tempo by target bpm (0.02 BPM steps) or rate_ratio (1.0 = original, 0.5-1.5). Pass one."""
    return await _call(ops.set_tempo, deck, bpm, rate_ratio)


@mcp.tool(annotations=W)
async def nudge_tempo(deck: int, direction: str, size: str = "small") -> dict:
    """Permanently nudge a deck's tempo. direction: 'up'/'down' (up = faster), size: 'small'/'large'."""
    return await _call(ops.nudge_tempo, deck, direction, size)


# ── loops / beatjump ─────────────────────────────────────────────────────────

@mcp.tool(annotations=W)
async def set_loop(deck: int, beats: Union[float, str]) -> dict:
    """Start a beat loop (or resize the active one). beats: 1/32, 1/16, 1/8, 1/4, 1/2, 1, 2, 4, 8, 16, 32, 64
    (numbers like 0.25 or strings like '1/4')."""
    return await _call(ops.set_loop, deck, beats)


@mcp.tool(annotations={**W, "idempotentHint": True})
async def exit_loop(deck: int) -> dict:
    """Turn the active loop off (does nothing when no loop is active). deck: 1-4."""
    return await _call(ops.exit_loop, deck)


@mcp.tool(annotations=W)
async def halve_loop(deck: int) -> dict:
    """Halve the loop length. deck: 1-4."""
    return await _call(ops.halve_loop, deck)


@mcp.tool(annotations=W)
async def double_loop(deck: int) -> dict:
    """Double the loop length. deck: 1-4."""
    return await _call(ops.double_loop, deck)


@mcp.tool(annotations=W)
async def beatjump(deck: int, beats: Union[float, str]) -> dict:
    """Jump by beats on one deck: positive = forward, negative = back. |beats| as for set_loop."""
    return await _call(ops.beatjump, deck, beats)


# ── track loading / transitions ──────────────────────────────────────────────

@mcp.tool(annotations=W)
async def load_track(deck: int, path: str) -> dict:
    """Load one file by path from the music folder (`MIXXX_MCP_MUSIC_ROOT`, default `~/Music`;
    absolute or relative to it; no search queries) into a deck (1-4). Refused while the deck plays.
    Works through Mixxx's library GUI: the sidebar jumps to 'Tracks', the search is cleared, the
    list is sorted by location and the selection moves (the user sees this); the preview deck is
    used to verify each step. Usually takes about 1 s, a few
    seconds when corrections are needed, up to about 10 s when the track is also loaded in
    another deck. Only tracks in Mixxx's library can be loaded
    (new files need a library rescan). Returns old -> new track."""
    return await _call(ops.load_track, deck, path)


@mcp.tool(annotations=W)
async def crossfade(from_deck: int, to_deck: int, bars: int = 16, sync: Union[bool, str] = True,
                    start_to_deck: bool = True, fade_volumes: bool = False, force: bool = False) -> dict:
    """Mix from a playing deck to a loaded deck over `bars` bars (4 beats each, at from_deck's BPM).
    sync: true/'lock' enables sync on to_deck, 'tempo' sets its rate_ratio to match, false/'off'
    leaves the tempo alone. start_to_deck starts to_deck right away. The crossfader then moves
    smoothly to to_deck's side (fade_volumes also brings to_deck's fader up to 1 and from_deck's down
    to 0). Refused when from_deck is not playing, to_deck has no track, or the tempos differ by more
    than 10 % (force=true overrides). Blocks for the whole fade, up to 120 s (16 bars at 112 BPM
    take about 34 s); cancelling stops the fade where it is. Honours Mixxx's reversed-crossfader
    setting. Returns old -> new for every control it touched and the timing used."""
    return await _call(ops.crossfade, from_deck, to_deck, bars, sync, start_to_deck, fade_volumes, force)


# ── hotcues ──────────────────────────────────────────────────────────────────

@mcp.tool(annotations=W)
async def set_hotcue(deck: int, slot: int) -> dict:
    """Set hotcue slot (1-8) at the current position. deck: 1-4."""
    return await _call(ops.set_hotcue, deck, slot)


@mcp.tool(annotations=W)
async def goto_hotcue(deck: int, slot: int) -> dict:
    """Jump to hotcue slot (1-8). deck: 1-4."""
    return await _call(ops.goto_hotcue, deck, slot)


@mcp.tool(annotations={**W, "destructiveHint": True})
async def clear_hotcue(deck: int, slot: int) -> dict:
    """Delete hotcue slot (1-8). deck: 1-4."""
    return await _call(ops.clear_hotcue, deck, slot)


# ── effects / raw ────────────────────────────────────────────────────────────

@mcp.tool(annotations={**W, "idempotentHint": True})
async def toggle_effect(unit: int, effect: int, enabled: bool) -> dict:
    """Enable/disable effect slot effect (1-3) of effect unit (1-4)."""
    return await _call(ops.toggle_effect, unit, effect, enabled)


@mcp.tool(annotations={**W, "idempotentHint": True})
async def set_effect_mix(unit: int, value: float) -> dict:
    """Set an effect unit's dry/wet mix (0.0-1.0). unit: 1-4."""
    return await _call(ops.set_effect_mix, unit, value)


@mcp.tool(annotations=W)
async def send_control(group: str, key: str, value: float) -> dict:
    """Send a value to any control in the CC map (list: python -m src.controls). Unmapped controls are refused."""
    return await _call(ops.send_control, group, key, value)
