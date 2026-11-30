# 05, Building Block View

Entry points: `main.py` (the MCP server over stdio) and `python -m src.bridge` (the bridge).

## Modules in `src/`

| Module | Responsibility |
|--------|----------------|
| `server.py` | The FastMCP tool surface. Each tool runs the blocking `ops` call in a worker thread so the event loop stays responsive, and sets a cancel event so a cancelled ramp stops before its next step. |
| `ops.py` | `MixxxOps`: the tool logic. Writes send CC through the bridge and confirm from feedback (`old` -> `new`); ramps move faders in small steps; `crossfade` composes tempo match, start and fade. |
| `client.py` | `BridgeClient`: one JSON-lines connection per request, so it survives bridge restarts. Every failure becomes a `BridgeError`, which tools turn into `{"ok": false, "error": ...}`. |
| `bridge.py` | The long-lived process: owns the virtual ALSA ports `mixxx-mcp` (via python-rtmidi), decodes SysEx into the state cache, serves the socket, takes a lock so only one bridge runs (exit code 3 otherwise). |
| `state.py` | Thread-safe cache of `(group, key) -> value + timestamp` plus the connection state (hello, heartbeat, bye, staleness). |
| `protocol.py` | Both wire formats: SysEx records (S/H/K/B) and the socket's JSON-lines requests, with validation. |
| `controls.py` | The single CC map for commands, the encodings, and a reference decoder used by the tests. |
| `controller_xml.py` | Renders `mixxx-mcp.midi.xml` from the CC map (Mixxx has no wildcard bindings). A test fails when the committed XML differs. |
| `library.py` | The Mixxx library model for `load_track`: path confinement to the music folder, the library sort order, Mixxx process discovery and the `/proc` open-file oracle. |
| `loader.py` | `TrackLoader`: the load-by-path walk with verification, serialized by a lock file next to the bridge socket. |

## Controller

`mixxx-mcp.js` (script) and `mixxx-mcp.midi.xml` (mapping) run inside Mixxx. The script decodes
every CC exactly like `src.controls.CCDecoder`, performs triggers as a press and release, subscribes
to the watched controls with `engine.makeConnection` and reports changes as SysEx, answers a
`refresh_state` CC with a full snapshot, and sends a hello on init, a heartbeat every 2 s and a bye
on shutdown.

## Tests

`tests/` mirrors the modules. `tests/fakes.py` provides a MIDI backend without ALSA and a simulated Mixxx controller (including a simulated library view);
`tests/test_js_map_matches_python.py` runs the controller script in a real `QJSEngine`
(`tests/js/`); `tests/e2e/` drives a real headless Mixxx.
