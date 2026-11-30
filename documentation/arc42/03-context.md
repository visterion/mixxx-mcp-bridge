# 03, Context and Scope

## Business Context

```text
MCP client <--stdio--> main.py <--Unix socket--> bridge <--ALSA seq "mixxx-mcp"--> Mixxx controller script
(Claude, ...)         (server)   (JSON lines)    (user service)  (CC out, SysEx in)  (mixxx-mcp.js + .midi.xml)
```

- **MCP client** (Claude Code or any other) starts `main.py` over stdio, one process per session.
- **`main.py` / `src/server.py`** is a thin FastMCP client. It never opens MIDI ports.
- **The bridge** (`python -m src.bridge`, systemd user unit `mixxx-mcp-bridge.service`) owns the two
  virtual ALSA sequencer ports and the state cache.
- **Mixxx** loads the controller mapping `mixxx-mcp.midi.xml` and script `mixxx-mcp.js` and pairs
  the two ports into one controller.

## Technical Context

External interfaces:

| Interface | Direction | Format |
|-----------|-----------|--------|
| MCP over stdio | client <-> `main.py` | MCP tools, JSON-RPC; nothing else on stdout |
| Bridge socket | `main.py` <-> bridge | Unix stream socket, JSON lines, mode `0600`; `$MIXXX_MCP_BRIDGE_SOCKET`, else `$XDG_RUNTIME_DIR/mixxx-mcp-bridge.sock`, else `/run/user/<uid>/mixxx-mcp-bridge.sock` |
| Commands | bridge -> Mixxx | MIDI Control Change on the virtual OUT port `mixxx-mcp` |
| State | Mixxx -> bridge | SysEx `F0 7D <ascii> F7` on the virtual IN port `mixxx-mcp` |
| Library database | `main.py` -> Mixxx profile | read-only SQLite (`<settings path>/mixxxdb.sqlite`), for `load_track` |
| `/proc/<mixxx pid>` | `main.py` -> Mixxx process | open files and memory maps, for `load_track` verification |

Environment: `MIXXX_MCP_MUSIC_ROOT` (default `~/Music`), `MIXXX_MCP_SETTINGS_PATH` (default
`~/.mixxx`), `MIXXX_MCP_BRIDGE_SOCKET`. Only the MCP server reads the music folder and the Mixxx
profile; the bridge does not.

## Scope boundary

In scope: Linux with the ALSA sequencer, Mixxx 2.5.x (tested on 2.5.6), the MCP server and the
bridge on the same host as Mixxx.

Out of scope today: Windows. It would need loopMIDI for the virtual ports, a transport other than a
Unix socket between server and bridge, and a way other than `/proc` to verify `load_track`.
