# 01, Introduction and Goals

## What mixxx-mcp-bridge is

An MCP server that lets Claude (or any MCP client) DJ in [Mixxx](https://mixxx.org) 2.5 on Linux:
load tracks, match tempos, crossfade over N bars, work loops, hotcues and effects, and read the
state back so that every change can be named (old -> new).

## Why it exists

The upstream [`cloudygetty-ai/mixxx-mcp`](https://github.com/cloudygetty-ai/mixxx-mcp) does not
work on Mixxx 2.5:

- **The write path is dead.** The mapping binds bare `<key>` names, the script declares
  `const MixxxMCP`, which Mixxx's script engine cannot see, and uses `setTimeout`, which does not
  exist there.
- **State read-back is impossible.** The script posts state with `XMLHttpRequest` to a local HTTP
  server, but Mixxx's controller engine is a plain `QJSEngine` without `XMLHttpRequest`.
- **CC numbers collide.** The hotcue CC formula `50 + (ch-1)*18 + (slot-3)*3` overlaps the deck 3
  CCs (50-51), the deck 4 CCs (60-71) and the master/crossfader CCs (80-84).
- **Tool bugs.** `exit_loop` sends 0.0, which never triggers; nudge and beatjump always act on deck
  1; fractional loop sizes are sent as 0. A second server instance crashes on the HTTP port.

This project keeps the tool surface and replaces the plumbing.

## Goals

1. **State read-back over MIDI.** The controller script subscribes to Mixxx controls and reports
   changes as SysEx; the bridge keeps a cache that the `get_*_state` tools read.
2. **No HTTP, no OSC.** The only shared resource between server instances is the MIDI port name.
3. **A collision-free CC map**, enforced by a test, with hotcues on their own MIDI channel.
4. **Correct tools**: per-deck nudge and beatjump, fractional loop sizes, a working `exit_loop`.
5. **Load a track by path** and **crossfade over N bars**, with verification.

## Non-Goals

- No Mixxx rebuild, no Mixxx plugins.
- No Windows support yet (see [Context and Scope](03-context.md)).
- No volume caps: values are validated only against Mixxx's own control ranges.

## Quality Goals

| Priority | Quality       | Scenario                                                                                                   |
|----------|---------------|------------------------------------------------------------------------------------------------------------|
| 1        | Confirmation  | Every change is read back from Mixxx's own feedback and reported as `old` -> `new` and `confirmed`.        |
| 2        | Liveness      | Tools never hang when the bridge or Mixxx is absent; they answer with the reason ("bridge not running", "Mixxx controller not connected"). |
| 3        | Transparency  | Tools say what they visibly change (`load_track` moves the library selection and says so).                 |
