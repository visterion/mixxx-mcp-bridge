/**
 * mixxx-mcp.js - Mixxx 2.5.6 controller script for the mixxx-mcp bridge.
 *
 * Commands (bridge -> Mixxx): MIDI CC, decoded here exactly like
 *   src/controls.py CCDecoder. The routing table below mirrors
 *   src/controls.py; tests/test_js_map_matches_python.py runs this file in a
 *   QJSEngine (the same libQt6Qml Mixxx uses) and compares every route.
 * State (Mixxx -> bridge): SysEx text frames F0 7D <printable ASCII> F7
 *   (src/protocol.py). Records separated by ";":
 *     H|mixxx-mcp|1        first thing init() sends (bridge resets its cache)
 *     S|<group>|<key>|<v>  a control value, String(v), finite numbers only
 *     K|<seq>              heartbeat every 2 s (bridge: disconnected after 6 s)
 *     B                    sent by shutdown()
 *   Payloads are at most 1024 bytes; bigger batches are split.
 *
 * Mixxx's controller QJSEngine has no setTimeout and no XMLHttpRequest; timers
 * use engine.beginTimer. The prefix object must be a `var`: Mixxx finds it via
 * globalObject().property("MixxxMCP"), which a top-level const is not.
 *
 * Triggers: the bridge sends only the press (127). The script presses (1) and
 * releases (0) at once. For cue_default this is a zero-length tap: Mixxx's
 * cueCDJ() acts on the press (playing -> stop and jump to cue; paused away from
 * the cue -> set cue; paused at the cue -> preview while held) and the release
 * ends a preview, so a tap never plays audio. A longer hold would audibly
 * preview from the cue point (cuecontrol.cpp CueControl::cueCDJ).
 *
 * Feedback: engine.makeConnection callbacks are queued by Mixxx and also fire
 * for changes made by this script (ControlObjectScript connects to
 * ControlDoublePrivate::valueChanged), so every write is confirmed. Values are
 * sent at once, except playposition, which fires ~47 times per second while
 * playing: it is coalesced and sent at most every 100 ms.
 */

var MixxxMCP = {}; // eslint-disable-line no-var

(function(M) {
    "use strict";

    // ── constants (must equal src/controls.py and src/protocol.py) ───────────
    var U14_MAX_CODE = 16382;
    var BEAT_SIZES = [0.03125, 0.0625, 0.125, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 64.0];
    var SBEATS_NEGATIVE = 64;
    var PREGAIN_MAX = 3.9810717055349722;       // 10 ** (12 / 20), Python repr
    var MASTER_GAIN_MAX = 5.011872336272722;    // 10 ** (14 / 20), Python repr
    var EQ_MAX = 4.0;
    var DECK_STATUS = [0xB0, 0xB1, 0xB2, 0xB3];
    var GLOBAL_STATUS = 0xB4;
    var HOTCUE_STATUS = 0xB5;
    var HOTCUE_SLOTS = 8;
    var HOTCUE_ACTIONS = ["set", "goto", "clear"];
    var BRIDGE_GROUP = "[mixxx-mcp]";

    var SYSEX_START = 0xF0;
    var SYSEX_END = 0xF7;
    var MANUFACTURER_ID = 0x7D;
    var MAX_PAYLOAD = 1024;
    var CONTROLLER_NAME = "mixxx-mcp";
    var PROTOCOL_VERSION = 1;
    var HEARTBEAT_MS = 2000;
    var THROTTLE_MS = 100;

    // ── CC routing table ─────────────────────────────────────────────────────
    // Per-deck layout: [cc, key, encoding, lo, hi]; u14 occupies cc and cc + 1.
    var DECK_LAYOUT = [
        [0, "play", "binary"],
        [1, "cue_default", "trigger"],
        [2, "sync_enabled", "binary"],
        [3, "loop_enabled", "binary"],
        [4, "beatloop_activate", "trigger"],
        [5, "reloop_toggle", "trigger"],
        [6, "loop_halve", "trigger"],
        [7, "loop_double", "trigger"],
        [8, "beatloop_size", "beats"],
        [9, "beatjump_size", "beats"],
        [10, "beatjump_forward", "trigger"],
        [11, "beatjump_backward", "trigger"],
        [12, "rate_perm_up_small", "trigger"],
        [13, "rate_perm_down_small", "trigger"],
        [14, "rate_perm_up", "trigger"],
        [15, "rate_perm_down", "trigger"],
        [16, "LoadSelectedTrack", "trigger"],
        [17, "eject", "trigger"],
        [18, "beatjump", "sbeats"],
        [36, "beats_translate_curpos", "trigger"],
        [20, "volume", "u14", 0.0, 1.0],
        [22, "pregain", "u14", 0.0, PREGAIN_MAX],
        [24, "bpm", "u14", 0.0, 327.64],
        [26, "rate_ratio", "u14", 0.5, 1.5],
        [28, "filterLow", "u14", 0.0, EQ_MAX],
        [30, "filterMid", "u14", 0.0, EQ_MAX],
        [32, "filterHigh", "u14", 0.0, EQ_MAX],
    ];

    // Global layout on GLOBAL_STATUS: [cc, group, key, encoding, lo, hi].
    var GLOBAL_LAYOUT = [
        [0, "[Master]", "crossfader", "u14", -1.0, 1.0],
        [2, "[Master]", "gain", "u14", 0.0, MASTER_GAIN_MAX],
        [40, "[Playlist]", "SelectPlaylist", "rel"],
        [41, "[Playlist]", "SelectTrackKnob", "rel"],
        [42, "[Library]", "clear_search", "trigger"],
        [43, "[Library]", "sort_column", "raw"],
        [44, "[Library]", "sort_order", "raw"],
        [50, "[PreviewDeck1]", "LoadSelectedTrack", "trigger"],
        [51, "[PreviewDeck1]", "eject", "trigger"],
        [52, "[PreviewDeck1]", "play", "binary"],
        [120, BRIDGE_GROUP, "snapshot", "trigger"],
    ];
    (function() {
        for (var u = 1; u <= 4; u++) {
            GLOBAL_LAYOUT.push([10 + 2 * (u - 1), "[EffectRack1_EffectUnit" + u + "]", "mix", "u14", 0.0, 1.0]);
            for (var e = 1; e <= 3; e++) {
                GLOBAL_LAYOUT.push([20 + 3 * (u - 1) + (e - 1),
                    "[EffectRack1_EffectUnit" + u + "_Effect" + e + "]", "enabled", "binary"]);
            }
        }
    })();

    var ROUTES = {}; // (status << 8 | cc) -> {status, cc, group, key, encoding, lo, hi}

    function addRoute(status, cc, group, key, encoding, lo, hi) {
        var k = (status << 8) | cc;
        if (ROUTES[k] !== undefined) {
            throw new Error("mixxx-mcp: duplicate route " + status + "/" + cc);
        }
        ROUTES[k] = {status: status, cc: cc, group: group, key: key, encoding: encoding,
            lo: lo === undefined ? null : lo, hi: hi === undefined ? null : hi};
    }

    function expand(status, cc, group, key, encoding, lo, hi) {
        if (encoding === "u14") {
            addRoute(status, cc, group, key, "u14_msb", lo, hi);
            addRoute(status, cc + 1, group, key, "u14_lsb", lo, hi);
        } else {
            addRoute(status, cc, group, key, encoding, lo, hi);
        }
    }

    (function buildRoutes() {
        var d, i, row, slot, a;
        for (d = 1; d <= 4; d++) {
            for (i = 0; i < DECK_LAYOUT.length; i++) {
                row = DECK_LAYOUT[i];
                expand(DECK_STATUS[d - 1], row[0], "[Channel" + d + "]", row[1], row[2], row[3], row[4]);
            }
        }
        for (i = 0; i < GLOBAL_LAYOUT.length; i++) {
            row = GLOBAL_LAYOUT[i];
            expand(GLOBAL_STATUS, row[0], row[1], row[2], row[3], row[4], row[5]);
        }
        for (d = 1; d <= 4; d++) {
            for (slot = 1; slot <= HOTCUE_SLOTS; slot++) {
                for (a = 0; a < HOTCUE_ACTIONS.length; a++) {
                    addRoute(HOTCUE_STATUS, (d - 1) * 24 + (slot - 1) * 3 + a, "[Channel" + d + "]",
                        "hotcue_" + slot + "_" + HOTCUE_ACTIONS[a], "trigger");
                }
            }
        }
    })();

    // ── controls reported back to the bridge ─────────────────────────────────
    var DECK_WATCH = [
        "play", "volume", "pregain", "bpm", "rate_ratio", "sync_enabled", "loop_enabled",
        "beatloop_size", "beatjump_size", "filterLow", "filterMid", "filterHigh",
        "track_loaded", "duration", "playposition", "file_bpm", "orientation",
    ];
    var THROTTLED = {playposition: true};

    var WATCH = []; // [group, key]
    (function buildWatch() {
        var d, i, s, u, e;
        for (d = 1; d <= 4; d++) {
            for (i = 0; i < DECK_WATCH.length; i++) {
                WATCH.push(["[Channel" + d + "]", DECK_WATCH[i]]);
            }
            for (s = 1; s <= HOTCUE_SLOTS; s++) {
                WATCH.push(["[Channel" + d + "]", "hotcue_" + s + "_status"]);
            }
        }
        WATCH.push(["[Master]", "crossfader"]);
        WATCH.push(["[Master]", "gain"]);
        for (u = 1; u <= 4; u++) {
            WATCH.push(["[EffectRack1_EffectUnit" + u + "]", "mix"]);
            for (e = 1; e <= 3; e++) {
                WATCH.push(["[EffectRack1_EffectUnit" + u + "_Effect" + e + "]", "enabled"]);
            }
        }
        WATCH.push(["[PreviewDeck1]", "track_loaded"]);
        WATCH.push(["[PreviewDeck1]", "play"]);
        WATCH.push(["[PreviewDeck1]", "duration"]);
        WATCH.push(["[Mixer Profile]", "xFaderReverse"]); // crossfade: which end is which deck
    })();

    // ── runtime state ────────────────────────────────────────────────────────
    var msb = {};          // (status << 8 | cc of the MSB) -> last MSB value
    var connections = [];
    var active = [];       // [group, key] of every control with a live connection
    var timers = [];
    var pending = {};      // "group|key" -> latest throttled value not yet sent
    var lastSent = {};     // "group|key" -> last throttled value sent
    var heartbeatSeq = 0;
    var running = false;

    function log(msg) {
        try {
            console.log("[mixxx-mcp] " + msg);
        } catch (e) { /* no console: nothing to do */ }
    }

    // ── SysEx out ────────────────────────────────────────────────────────────
    function printable(text) {
        for (var i = 0; i < text.length; i++) {
            var c = text.charCodeAt(i);
            if (c < 0x20 || c > 0x7E) {
                return false;
            }
        }
        return true;
    }

    function sendFrame(payload) {
        var bytes = [SYSEX_START, MANUFACTURER_ID];
        for (var i = 0; i < payload.length; i++) {
            bytes.push(payload.charCodeAt(i) & 0x7F);
        }
        bytes.push(SYSEX_END);
        midi.sendSysexMsg(bytes, bytes.length);
    }

    // Send records, packed into as few frames of <= MAX_PAYLOAD bytes as possible.
    function sendRecords(records) {
        var payload = "";
        for (var i = 0; i < records.length; i++) {
            var rec = records[i];
            if (!rec || rec.length > MAX_PAYLOAD || !printable(rec)) {
                continue;
            }
            if (payload.length > 0 && payload.length + 1 + rec.length > MAX_PAYLOAD) {
                sendFrame(payload);
                payload = "";
            }
            payload = payload.length > 0 ? payload + ";" + rec : rec;
        }
        if (payload.length > 0) {
            sendFrame(payload);
        }
    }

    function stateRecord(group, key, value) {
        if (typeof value === "boolean") {
            value = value ? 1 : 0;
        }
        if (typeof value !== "number" || !isFinite(value)) {
            return null; // NaN, Infinity, undefined: never sent
        }
        return "S|" + group + "|" + key + "|" + String(value);
    }

    // ── feedback ─────────────────────────────────────────────────────────────
    function onChange(value, group, key) {
        try {
            if (THROTTLED[key]) {
                pending[group + "|" + key] = value;
                return;
            }
            var rec = stateRecord(group, key, value);
            if (rec !== null) {
                sendRecords([rec]);
            }
        } catch (e) {
            log("feedback " + group + " " + key + " failed: " + e);
        }
    }

    function flushThrottled() {
        try {
            var records = [];
            for (var id in pending) {
                if (!Object.prototype.hasOwnProperty.call(pending, id)) {
                    continue;
                }
                var value = pending[id];
                if (lastSent[id] !== value) {
                    var sep = id.lastIndexOf("|");
                    var rec = stateRecord(id.substring(0, sep), id.substring(sep + 1), value);
                    if (rec !== null) {
                        records.push(rec);
                        lastSent[id] = value;
                    }
                }
            }
            pending = {};
            if (records.length > 0) {
                sendRecords(records);
            }
        } catch (e) {
            log("flush failed: " + e);
        }
    }

    function heartbeat() {
        try {
            heartbeatSeq = heartbeatSeq >= 999999999 ? 1 : heartbeatSeq + 1;
            sendRecords(["K|" + heartbeatSeq]);
        } catch (e) {
            log("heartbeat failed: " + e);
        }
    }

    // Every connected control, read now (controls Mixxx does not know are left
    // out). Also resets the throttle bookkeeping so the next flush only sends
    // what changed after the snapshot.
    function sendSnapshot() {
        var records = [];
        for (var i = 0; i < active.length; i++) {
            var group = active[i][0];
            var key = active[i][1];
            try {
                var value = engine.getValue(group, key);
                var rec = stateRecord(group, key, value);
                if (rec !== null) {
                    records.push(rec);
                    if (THROTTLED[key]) {
                        lastSent[group + "|" + key] = value;
                        delete pending[group + "|" + key];
                    }
                }
            } catch (e) {
                log("snapshot " + group + " " + key + " failed: " + e);
            }
        }
        sendRecords(records);
        return records.length;
    }

    // ── command decoding (mirror of src.controls.CCDecoder) ──────────────────
    // Returns ["set", group, key, value], ["trigger", group, key, 1] or null.
    function decode(status, cc, value) {
        var r = ROUTES[(status << 8) | cc];
        if (r === undefined) {
            return null;
        }
        switch (r.encoding) {
        case "binary":
            return ["set", r.group, r.key, value >= 64 ? 1.0 : 0.0];
        case "trigger":
            return value > 0 ? ["trigger", r.group, r.key, 1.0] : null;
        case "u14_msb":
            msb[(status << 8) | cc] = value;
            return null;
        case "u14_lsb": {
            var m = msb[(status << 8) | (cc - 1)];
            if (m === undefined) {
                return null;
            }
            var code = Math.min((m << 7) | value, U14_MAX_CODE);
            return ["set", r.group, r.key, r.lo + code * (r.hi - r.lo) / U14_MAX_CODE];
        }
        case "beats":
            return value < BEAT_SIZES.length ? ["set", r.group, r.key, BEAT_SIZES[value]] : null;
        case "sbeats": {
            var idx = value & ~SBEATS_NEGATIVE;
            if (idx >= BEAT_SIZES.length) {
                return null;
            }
            var size = BEAT_SIZES[idx];
            return ["set", r.group, r.key, (value & SBEATS_NEGATIVE) ? -size : size];
        }
        case "raw":
            return ["set", r.group, r.key, value];
        case "rel":
            return ["set", r.group, r.key, value - 64];
        default:
            return null;
        }
    }

    function apply(action) {
        var group = action[1];
        var key = action[2];
        if (action[0] === "set") {
            engine.setValue(group, key, action[3]);
            return;
        }
        if (group === BRIDGE_GROUP) {
            if (key === "snapshot") {
                sendSnapshot();
            }
            return;
        }
        // Push button: press and release at once (see the header on cue_default).
        engine.setValue(group, key, 1);
        engine.setValue(group, key, 0);
    }

    // ── Mixxx entry points ───────────────────────────────────────────────────
    M.incomingCC = function(channel, control, value, status, group) {
        try {
            var action = decode(status & 0xFF, control & 0x7F, value & 0x7F);
            if (action !== null) {
                apply(action);
            }
        } catch (e) {
            log("CC " + status + "/" + control + "=" + value + " failed: " + e);
        }
    };

    M.init = function(id, debugging) {
        running = true;
        var made = 0;
        for (var i = 0; i < WATCH.length; i++) {
            try {
                var conn = engine.makeConnection(WATCH[i][0], WATCH[i][1], onChange);
                if (conn) {
                    connections.push(conn);
                    active.push(WATCH[i]);
                    made++;
                }
            } catch (e) {
                log("cannot watch " + WATCH[i][0] + " " + WATCH[i][1] + ": " + e);
            }
        }
        try {
            sendRecords(["H|" + CONTROLLER_NAME + "|" + PROTOCOL_VERSION]);
        } catch (e) {
            log("hello failed: " + e);
        }
        var n = 0;
        try {
            n = sendSnapshot();
        } catch (e) {
            log("snapshot failed: " + e);
        }
        try {
            timers.push(engine.beginTimer(THROTTLE_MS, flushThrottled, false));
            timers.push(engine.beginTimer(HEARTBEAT_MS, heartbeat, false));
        } catch (e) {
            log("cannot start timers: " + e);
        }
        log("init: " + made + "/" + WATCH.length + " controls watched, " + n + " values sent");
    };

    M.shutdown = function() {
        running = false;
        for (var i = 0; i < timers.length; i++) {
            try {
                engine.stopTimer(timers[i]);
            } catch (e) { /* timer already gone */ }
        }
        timers = [];
        for (var j = 0; j < connections.length; j++) {
            try {
                connections[j].disconnect();
            } catch (e) { /* connection already gone */ }
        }
        connections = [];
        active = [];
        try {
            sendRecords(["B"]);
        } catch (e) {
            log("bye failed: " + e);
        }
        log("shutdown");
    };

    // For tests and debugging only (not used by Mixxx).
    M._internals = {
        routes: function() {
            var out = [];
            for (var k in ROUTES) {
                if (Object.prototype.hasOwnProperty.call(ROUTES, k)) {
                    out.push(ROUTES[k]);
                }
            }
            return out;
        },
        watch: function() { return WATCH.slice(); },
        active: function() { return active.slice(); },
        running: function() { return running; },
    };
})(MixxxMCP);
