// Stand-ins for the objects Mixxx 2.5.6 installs into the controller script
// engine (`engine` = ControllerScriptInterfaceLegacy, `midi` = MidiControllerJSProxy).
//
// Behaviour copied from Mixxx where the script depends on it:
//  - makeConnection(group, key, cb) returns a connection object, or undefined
//    for an unknown control. Callbacks are QUEUED (Qt::QueuedConnection in
//    ControlObjectScript::addScriptConnection) and also fire for the script's
//    own setValue; __drain() delivers them, like the controller thread's event
//    loop does after the handler returned.
//  - beginTimer(ms, fn, oneShot) -> id (minimum 20 ms), stopTimer(id).
//    __advance(ms) moves a fake clock and runs due timers.
//  - midi.sendSysexMsg(list, length) / midi.sendShortMsg(status, b1, b2) are
//    recorded; sendShortMsg data bytes > 127 are recorded as dropped (Mixxx/ALSA
//    drop them silently, documentation/arc42/08-concepts.md).
var __fx = {
    values: {},        // "group|key" -> number
    unknown: {},       // "group|key" -> true: makeConnection returns undefined
    throwOnGet: {},    // "group|key" -> true: getValue throws
    throwOnSet: false,
    sets: [],          // [group, key, value] in order
    frames: [],        // SysEx byte arrays
    shortMsgs: [],     // [status, b1, b2]
    droppedShort: 0,
    connections: [],   // {group, key, cb, connected}
    queue: [],         // pending callbacks [conn, value]
    timers: {},        // id -> {id, ms, fn, oneShot, due}
    timerLog: [],      // every beginTimer call {id, ms, oneShot}
    stopped: [],
    nextTimer: 1,
    now: 0,
};

function __id(group, key) { return group + "|" + key; }

var engine = {
    getValue: function(group, key) {
        if (__fx.throwOnGet[__id(group, key)]) {
            throw new Error("getValue failed for " + group + " " + key);
        }
        var v = __fx.values[__id(group, key)];
        return v === undefined ? 0 : v;
    },
    setValue: function(group, key, value) {
        if (__fx.throwOnSet) {
            throw new Error("setValue failed");
        }
        __fx.sets.push([group, key, value]);
        __fixture_change(group, key, value);
    },
    makeConnection: function(group, key, cb) {
        if (__fx.unknown[__id(group, key)]) {
            return undefined;
        }
        if (typeof cb !== "function") {
            throw new Error("makeConnection: callback not callable");
        }
        var conn = {group: group, key: key, cb: cb, connected: true};
        __fx.connections.push(conn);
        return {
            disconnect: function() { conn.connected = false; return true; },
            trigger: function() { __fx.queue.push([conn, engine.getValue(group, key)]); },
            isConnected: true,
        };
    },
    beginTimer: function(ms, fn, oneShot) {
        if (typeof fn !== "function") {
            throw new Error("beginTimer: callback not callable");
        }
        if (ms < 20) {
            ms = 20;
        }
        var id = __fx.nextTimer++;
        __fx.timers[id] = {id: id, ms: ms, fn: fn, oneShot: !!oneShot, due: __fx.now + ms};
        __fx.timerLog.push({id: id, ms: ms, oneShot: !!oneShot});
        return id;
    },
    stopTimer: function(id) {
        __fx.stopped.push(id);
        delete __fx.timers[id];
    },
};

var midi = {
    sendSysexMsg: function(list, length) {
        __fx.frames.push(Array.prototype.slice.call(list, 0));
    },
    sendShortMsg: function(status, b1, b2) {
        if (b1 > 127 || b2 > 127 || b1 < 0 || b2 < 0) {
            __fx.droppedShort++;
            return;
        }
        __fx.shortMsgs.push([status, b1, b2]);
    },
};

// A control changed in Mixxx (by the script or by Mixxx itself): store it and
// queue the callbacks of every live connection.
function __fixture_change(group, key, value) {
    var id = __id(group, key);
    var old = __fx.values[id];
    __fx.values[id] = value;
    for (var i = 0; i < __fx.connections.length; i++) {
        var c = __fx.connections[i];
        if (c.connected && c.group === group && c.key === key) {
            __fx.queue.push([c, value]);
        }
    }
    return old;
}

function __drain() {
    var n = 0;
    while (__fx.queue.length > 0 && n < 100000) {
        var item = __fx.queue.shift();
        if (item[0].connected) {
            item[0].cb(item[1], item[0].group, item[0].key);
        }
        n++;
    }
    return n;
}

function __advance(ms) {
    var end = __fx.now + ms;
    for (;;) {
        var next = null;
        for (var id in __fx.timers) {
            if (__fx.timers[id].due <= end && (next === null || __fx.timers[id].due < next.due)) {
                next = __fx.timers[id];
            }
        }
        if (next === null) {
            break;
        }
        __fx.now = next.due;
        if (next.oneShot) {
            delete __fx.timers[next.id];
        } else {
            next.due += next.ms;
        }
        next.fn();
        __drain();
    }
    __fx.now = end;
}

function __takeFrames() {
    var f = __fx.frames;
    __fx.frames = [];
    return f;
}

function __takeSets() {
    var s = __fx.sets;
    __fx.sets = [];
    return s;
}
