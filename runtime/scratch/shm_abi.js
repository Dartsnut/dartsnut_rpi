// Dartsnut shared-memory layout, transcribed from pydartsnut 1.4.0.
//
// Display (name = "game_shm" for games, "dartsnut_sideload_<id>" for sideload):
//   shm[0]      1 = producer may write, 0 = fresh frame, 2 = consumer busy
//   shm[1..]    RGB888, PANEL.width * PANEL.height
//
// Input (always named "pdoshm", created by the matrix service, read-only here):
//   pdoshm[0]     button bitmask, see BUTTON_BITS order below
//   pdoshm[1..48] 12 darts, 4 bytes each: x_lo, x_hi, y_lo, y_hi (LE)
//   pdoshm[49]    brightness (written by the app, not read here)
//
// Two details worth stating because they are easy to get wrong:
//
// 1. The dart byte offsets start at 1, not 0. pydartsnut reads
//    x = buf[i*4+1] | buf[i*4+2]<<8, so slot i occupies bytes 1+i*4 .. 4+i*4.
//    Byte 0 is the button mask, sharing the segment with the dart array.
//
// 2. A raw coordinate of 0xffff on *either* axis means "no dart" -- the terms
//    are OR'd, not AND'd. pydartsnut maps hardware 1800..39800 to 0..127 with
//    floor((v - 1800) / 299), clamping below 1800 to 0 and above 39800 to 127.
//    That clamp makes a hardware reading of exactly 0 unreachable as a mapped
//    coordinate: it maps to 0. pydartsnut's InputHandler then treats the
//    *mapped* pair [0, 0] as invalid too (_is_invalid_dart). We reproduce that
//    behaviour exactly so Scratch games see the same dart semantics as Python
//    games rather than a subtly better set.
const fs = require('fs');
const os = require('os');

const DART_COUNT = 12;
const DART_ABSENT = 0xffff;
const HW_MIN = 1800;
const HW_MAX = 39800;
const HW_STEP = 299;

// pydartsnut InputHandler.IDLE_UNBLOCK_DURATION default, in seconds.
const IDLE_UNBLOCK_SECONDS = 0.2;

class SharedMemory {
    constructor (name, size, create = true) {
        this.path = `/dev/shm/${name}`;
        if (!fs.existsSync('/dev/shm')) this.path = `${os.tmpdir()}/${name}`;
        if (create) {
            const fd = fs.openSync(this.path, 'a+');
            const stat = fs.fstatSync(fd);
            if (stat.size < size) fs.ftruncateSync(fd, size);
            fs.closeSync(fd);
        }
        this.fd = fs.openSync(this.path, 'r+');
    }

    byteAt (offset) {
        const b = Buffer.alloc(1);
        fs.readSync(this.fd, b, 0, 1, offset);
        return b[0];
    }

    setByte (offset, value) {
        fs.writeSync(this.fd, Buffer.from([value & 0xff]), 0, 1, offset);
    }

    readByte (offset) {
        return this.byteAt(offset);
    }

    write (offset, buffer) {
        fs.writeSync(this.fd, buffer, 0, buffer.length, offset);
    }

    read (offset, length) {
        const b = Buffer.alloc(length);
        fs.readSync(this.fd, b, 0, length, offset);
        return b;
    }

    close () {
        try {
            fs.closeSync(this.fd);
        } catch (e) { /* already closed */ }
    }
}

function mapAxis (raw) {
    if (raw <= HW_MIN) return 0;
    if (raw >= HW_MAX) return 127;
    return Math.floor((raw - HW_MIN) / HW_STEP);
}

// Mirrors pydartsnut _is_invalid_dart: [-1, -1] or [0, 0] are both "absent".
function isInvalidDart (x, y) {
    return (x === -1 && y === -1) || (x === 0 && y === 0);
}

// Converts one raw 4-byte slot into {present, px, py} in device coordinates.
function decodeDartSlot (raw, index) {
    const rx = raw[index * 4] + (raw[index * 4 + 1] << 8);
    const ry = raw[index * 4 + 2] + (raw[index * 4 + 3] << 8);
    if ((rx === DART_ABSENT) || (ry === DART_ABSENT)) {
        return {present: false, px: 0, py: 0};
    }
    const px = mapAxis(rx);
    const py = mapAxis(ry);
    if (isInvalidDart(px, py)) return {present: false, px, py};
    return {present: true, px, py};
}

// Emits one hit per slot that transitions absent -> present, and blocks the slot
// until it has been absent for IDLE_UNBLOCK_SECONDS. Change detection is on the
// slot, not on the coordinates, so a dart re-registering in a new place without
// first reading absent is not reported twice.
class DartReader {
    constructor (shm, {idleUnblockSeconds = IDLE_UNBLOCK_SECONDS} = {}) {
        this.shm = shm;
        this.idleUnblockMs = idleUnblockSeconds * 1000;
        this.absentSince = new Array(DART_COUNT).fill(0);
        this.blocked = new Array(DART_COUNT).fill(false);
    }

    // Clears the block on any slot that has been continuously absent for the
    // idle window. This runs before the presence test, not inside the absent
    // branch: a dart thrown while the previous one is still blocked may never
    // produce a frame where the slot reads absent, and a check that only ran on
    // absent frames would leave that slot blocked forever.
    _rearm (index, present, now) {
        if (present) {
            this.absentSince[index] = 0;
            return;
        }
        if (!this.absentSince[index]) this.absentSince[index] = now;
        if (this.blocked[index] && now - this.absentSince[index] >= this.idleUnblockMs) {
            this.blocked[index] = false;
        }
    }

    readNewDartHits (now = Date.now()) {
        const hits = [];
        const raw = this.shm.read(1, DART_COUNT * 4);
        for (let i = 0; i < DART_COUNT; i++) {
            const slot = decodeDartSlot(raw, i);
            this._rearm(i, slot.present, now);
            if (!slot.present) continue;
            if (this.blocked[i]) continue;
            this.blocked[i] = true;
            hits.push({index: i, px: slot.px, py: slot.py});
        }
        return hits;
    }
}

module.exports = {
    SharedMemory,
    DartReader,
    DART_COUNT,
    DART_ABSENT,
    IDLE_UNBLOCK_SECONDS,
    HW_MIN,
    HW_MAX,
    mapAxis,
    isInvalidDart,
    decodeDartSlot
};
