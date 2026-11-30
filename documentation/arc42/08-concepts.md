# 08, Crosscutting Concepts

The evidence below was gathered against Mixxx 2.5.6 (tag `2.5.6`, a distro/PPA binary on Linux)
by reading the source and by experiments with a headless Mixxx on Xvfb. Source references use
`https://github.com/mixxxdj/mixxx/blob/2.5.6/<path>`.

## Why a long-lived bridge

Mixxx 2.5.6 enumerates and opens MIDI controllers once, at start-up
(`ControllerManager::setUpDevices()` is called once from `main.cpp`). There is no hot-plug.
Experiments showed:

- When Mixxx starts before the server, the controller is never opened; only a Mixxx restart
  connects.
- When the server restarts while Mixxx runs, the subscription from the server's OUT port to
  Mixxx's input is lost and commands stop arriving. Mixxx's own output is sent directly to the ALSA
  address it captured at start-up, so feedback reaches a restarted server only if ALSA happens to
  hand out the same client id again, which is not reliable.
- If two port pairs named `mixxx-mcp` exist when Mixxx starts, it opens two controllers with the
  same mapping (two script engines); both servers can drive Mixxx.

MCP stdio servers start and stop with every client session, so a server cannot own the ports. The
bridge does, for the lifetime of the desktop session; servers are thin clients of its Unix socket.
Only the bridge creates ports, so two MCP sessions never create two controllers, and a second bridge
refuses to start (lock file, answering socket, or an existing ALSA port with the same name; exit
code 3).

**Start order: bridge -> Mixxx -> MCP client**, and Mixxx must be restarted after every bridge
restart.

**Pairing.** `PortMidiEnumerator::queryDevices()` pairs an input with an output of the same name
(`src/controllers/midi/portmidienumerator.cpp`), so both bridge ports are named exactly
`mixxx-mcp`. `open()` opens the output before the script's `init()` runs, so `init()` can already
send.

## State channel: SysEx text

State goes from the controller script to the bridge as SysEx frames `F0 7D <payload> F7`. `0x7D` is
the MIDI manufacturer ID for non-commercial and educational use, so the frames cannot be mistaken
for a vendor's. The payload is printable ASCII, at most 1024 bytes (4000-byte frames arrived intact
in the experiments; 1024 is a conservative cap). Frames that are longer, contain other bytes or use
another manufacturer ID are dropped whole. A payload holds records separated by `;`; a malformed
record is skipped and the others still apply.

| Record | Meaning |
|--------|---------|
| `S\|<group>\|<key>\|<value>` | state update; the value is a JS number as `String(v)` prints it, full double precision; NaN and Infinity are dropped |
| `H\|<controller>\|<version>` | hello, sent by `init()`; the bridge clears its cache and the script then sends a full snapshot |
| `K\|<seq>` | keepalive, every 2 s |
| `B` | bye, sent by `shutdown()` |

SysEx instead of CC for state because 7-bit CCs cannot carry a BPM or a duration, and because
feedback then needs no CC map and cannot collide with command CCs. Two Mixxx facts shaped it:

- **Data bytes above 127 are lost silently.** `midi.sendShortMsg(0xB0, 5, 200)` is logged by Mixxx
  but never arrives. Anything sent as a short message must be clamped to 0..127.
- **Incoming SysEx** reaches a script only if the mapping has a control with status `0xF0` and
  `midino 0xFF`. Commands never travel as SysEx here, so the mapping has no such control.

The script is a QJSEngine script: use `var`, not `const`; there is no `setTimeout` and no
`XMLHttpRequest` (Mixxx installs only the console extension). Timers use `engine.beginTimer`.
`playposition` fires about every 21 ms while playing, so the script coalesces it and sends it at
most every 100 ms; all other watched controls are sent at once.

## Command channel: CC encoding

Commands go from the bridge to Mixxx as MIDI Control Change only, from one table in
`src/controls.py`. The status byte is `0xB0 | channel`: `0xB0`-`0xB3` are decks 1-4 with an
identical layout, `0xB4` is global (master, effect units, library navigation, preview deck, bridge
helpers) and `0xB5` holds the hotcues of all decks, so they cannot collide with anything again. A
test enforces that no (status, CC) pair is used twice and that the script's map equals the Python
map.

| Encoding | Meaning |
|----------|---------|
| `binary` | 127 -> 1.0, 0 -> 0.0 (the script treats >= 64 as 1) |
| `trigger` | Python sends 127 once; the script performs a press and a release of the push button; 0 is ignored |
| `u14` | 14-bit linear value over two adjacent CCs (MSB first, then LSB; applied when the LSB arrives). `code = round((v - lo) / (hi - lo) * 16382)`, so `lo`, `hi` and the midpoint are exact; resolution is `(hi - lo) / 16382` (0.02 BPM, 6.1e-5 on `rate_ratio`) |
| `beats` | index into the sizes 1/32 ... 64 |
| `sbeats` | signed beat count: the index plus 64 for a negative count; used for `[ChannelN] beatjump`, which jumps by its signed value on every write, even a repeated one |
| `raw` / `rel` | the CC value itself (e.g. `sort_column`), or a signed delta (CC value - 64) |

The ranges are Mixxx's own, no more: `volume` 0..1, `pregain` 0..10^(12/20) (linear, 2.0 is +6 dB),
`[Master] gain` 0..10^(14/20), EQ 0..4, `crossfader` -1..1. Tempo is written through `bpm` or
`rate_ratio`, never `rate`: `rate_dir` defaults to -1, so a positive `rate` slows the track down.

## Connection state: hello, heartbeat, staleness

The controller counts as connected only after a hello received since this bridge process started,
and while records keep arriving. A bye disconnects, and so does silence for more than 6 s (the
heartbeat interval is 2 s), which covers Mixxx killed without `shutdown()`, frozen, or the
controller disabled. A new record after a timeout reconnects. The staleness check uses a monotonic
clock, so wall-clock jumps cannot connect or disconnect the controller.

The hello is required because of the ALSA behaviour above: after a bridge restart under a running
Mixxx, feedback can still arrive when ALSA reuses the client id, but commands no longer reach Mixxx.
Only a hello proves that Mixxx started, and subscribed, after the bridge. Until then `send_cc` is
refused with the reason, and `bridge_status` shows it.

## Load by path: library walk with a `/proc` oracle

No script API or control loads a track by path (all `[Library]` and `[Playlist]` controls were
checked, and there is no search-text control). Command-line file arguments work only at start-up.
Identifying a track by its duration was rejected on data: in a test library of about 90 tracks
only about a quarter of the durations were unique, because alternative versions of a track
(stems, MP3 and WAV pairs) share lengths.

What works without window focus: `[Playlist] SelectPlaylist`, `[Playlist] SelectTrackKnob` (a
relative row delta that wraps), `[Library] clear_search`, `[Library] sort_column`,
`[ChannelN] LoadSelectedTrack` and `[PreviewDeck1] LoadSelectedTrack`. `[Library] MoveVertical`
needs a focused Mixxx window and is not used.

The selected row cannot be read from a script, so the Mixxx process is the oracle: after
`[PreviewDeck1] LoadSelectedTrack`, the selected file shows up in `/proc/<pid>/fd` (libsndfile keeps
WAVs open) or in `/proc/<pid>/maps` (the MP3 decoder memory-maps the file and closes the fd). Both
are checked, and per handle (fd number or address range), because a file already open in another
deck, or Mixxx's analyzer closing its own handle at the same moment, would hide a plain count.

1. Read the Mixxx library database read-only (retry on `SQLITE_BUSY`) and sort the locations like
   Mixxx does: sort column 11 (`NativeLocation`) orders by SQLite `lower(track_locations.location)`,
   which folds ASCII only, compared on UTF-8 bytes. A walk that loaded every row of that test library matched this order exactly; an
   ICU collation did not. Sort ids 25 and 26 are not mapped in the library model and leave the view
   unsorted.
2. Bring the view to a known state: `SelectPlaylist -1` a few times (the sidebar's top item is
   *Tracks*), `clear_search`, wait for the search box's debounce, `sort_column 11`, `sort_order 0`,
   and `SelectTrackKnob +1, -1` so that some row is selected.
3. Probe: load the selected row into the preview deck and see which file got a new handle; that
   names the row. If nothing new shows up the file is already open elsewhere: step one row and
   probe again.
4. `SelectTrackKnob = target - current`, probe until the preview shows the target (a few retries,
   then fail with "the view did not behave like Tracks sorted by location").
5. `[ChannelN] LoadSelectedTrack`, then confirm: `track_loaded`, the library duration within 0.05 s,
   and a new handle on the target file. `verified_by` is `new_handle`, or the weaker
   `selection_probe` when an fd number was reused.
6. Eject the preview deck once at the end, only while it holds a track: eject on an empty deck
   reloads the last ejected track, and a second eject within 500 ms reloads the second-last one.

Limits: the server must be on the same host as Mixxx and able to read `/proc/<pid>` and the
database; only tracks that are in the library (not hidden, not missing) can be loaded, and new files
need a rescan; loading into a playing deck is refused silently by Mixxx, so the tool refuses it
first; a deck seeks to the main cue after loading, so the position afterwards is not 0; paths that
differ only in ASCII case tie in the sort, and are refused; a click in the library during the
walk can break it, which steps 4 and 5 detect.

**Which Mixxx process.** ALSA names no PID behind a controller port (PortMidi clients are just
`Client-NNN`), so the process is the one named `mixxx` that holds `<settings path>/mixxxdb.sqlite`
open (`$MIXXX_MCP_SETTINGS_PATH`, default `~/.mixxx`). A process that started after the controller's
hello cannot be the controller's Mixxx and is rejected, and every step is verified through that
process' files, so a wrong process fails loudly instead of loading the wrong track.

**Library root.** There is no settings key for it; root folders live in the database table
`directories`. With an empty table Mixxx opens a modal dialog at start-up, which a headless run
cannot answer, so the e2e test seeds a fresh profile's database with that one table and row. New
files appear after *Library -> Rescan*, or at start-up with `[Library] RescanOnStartup 1`.

## Crossfade timing

`crossfade` runs only when `from_deck` plays, `to_deck` has a track, both BPMs are known and within
10 % (unless forced), and the decks sit on opposite crossfader sides (the `orientation` control,
mirrored when `[Mixer Profile] xFaderReverse` is on). The fade lasts `bars x 4 x 60 / bpm` seconds at
the playing deck's BPM, at most 120 s. It runs in steps of at most 5 % of the control's range every
25 ms or longer, and the time spent sending a step is subtracted from the pause after it, so the
measured time stays within a small tolerance of the computed one; both are returned. With
`fade_volumes`, the incoming fader rises and the outgoing one falls in lockstep, in one bridge
request per step. Cancelling the call stops the ramp before its next step. Sync lock leaves the
incoming deck's `rate_ratio` changed afterwards, and the result says so.

## No volume caps by design

Values are validated only against Mixxx's own control ranges. Fader and crossfader moves ramp
because that is musical, not as a safety measure. The person at the controls keeps their own
volume control, so the tools add no caps of their own.

## Error handling

Every failure to talk to the bridge (not running, permission denied, reset, garbled answer, timeout)
surfaces as a `BridgeError` that the tools turn into `{"ok": false, "error": ...}`; nothing
hangs. Writes that Mixxx does not confirm are returned with `confirmed: false` and a warning rather
than treated as success.
