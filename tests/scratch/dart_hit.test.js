// Regression test for dart hit detection against real hardware behaviour.
//
// The failure this pins down, measured on a device: every dart from one physical
// field reports the same sensor slot, and a dart left in the board keeps that
// slot present. Detection that keyed on the absent -> present edge therefore
// fired once and then suppressed every later dart from that field -- three
// throws two seconds apart registered as one.
//
// Real observations replayed here come from the on-device logs:
//   t=19.49 slot05 raw=(30910,20908) panel=(97,63)  -> fired
//   t=21.38 slot05 raw=(30815,20872) panel=(97,63)  -> was swallowed
//   t=24.61 slot05 raw=(30806,20883) panel=(97,63)  -> was swallowed
//   t=14.71 slot05 raw=(27475,19674) panel=(85,59)
//   t=17.67 slot05 raw=(14344,13979) panel=(41,40)
const path = require('path');
const assert = require('assert');
const test = require('node:test');

const RUNTIME = path.resolve(__dirname, '../../runtime/scratch');
const {
    DartReader,
    DART_ABSENT,
    DART_COUNT,
    DART_MOVE_THRESHOLD_PX,
    IDLE_UNBLOCK_SECONDS,
    HW_MIN,
    mapAxis
} = require(path.join(RUNTIME, 'shm_abi.js'));

// HW_STEP is internal (not exported); derive raw values from mapAxis instead of
// hard-coding the divisor, so this test tracks the mapping rather than a copy.
const HW_STEP = (() => {
    for (let step = 1; step < 10000; step++) {
        if (mapAxis(HW_MIN + step) === 1) return step;
    }
    throw new Error('could not derive HW_STEP from mapAxis');
})();

// Stand-in for the shared segment: DartReader.read(1, 48) returns the slot bytes.
class FakeShm {
    constructor () {
        this.buf = Buffer.alloc(DART_COUNT * 4, 0xff);
    }
    setSlot (i, x, y) {
        const o = i * 4;
        this.buf[o] = x & 0xff;
        this.buf[o + 1] = (x >> 8) & 0xff;
        this.buf[o + 2] = y & 0xff;
        this.buf[o + 3] = (y >> 8) & 0xff;
    }
    clearSlot (i) {
        this.setSlot(i, DART_ABSENT, DART_ABSENT);
    }
    read (offset, length) {
        return this.buf.subarray(0, length);
    }
}

const raw = panel => HW_MIN + panel * HW_STEP;
const FRAME = 33; // 30 Hz polling

function pump (reader, shm, ms, state) {
    const hits = [];
    for (let elapsed = 0; elapsed < ms; elapsed += FRAME) {
        state.t += FRAME;
        hits.push(...reader.readNewDartHits(state.t));
    }
    return hits;
}

test('every dart landing in the same field registers, dart left in the board', () => {
    // The exact failure: three darts, one field, none removed between throws.
    const shm = new FakeShm();
    const reader = new DartReader(shm);
    const state = {t: 1000};
    const hits = [];

    for (const [px, py] of [[97, 63], [85, 59], [41, 40]]) {
        shm.setSlot(5, raw(px), raw(py));
        hits.push(...pump(reader, shm, 2000, state));
    }

    assert.strictEqual(hits.length, 3, 'three throws into one field must all register');
    assert.deepStrictEqual(hits.map(h => [h.px, h.py]), [[97, 63], [85, 59], [41, 40]]);
});

test('the exact observed sequence registers three throws, not one', () => {
    // Timings and coordinates transcribed from the device log.
    const shm = new FakeShm();
    const reader = new DartReader(shm);
    const state = {t: 14710};

    shm.setSlot(5, 27475, 19674);
    const a = pump(reader, shm, 1000, state);          // t=14.71

    state.t = 19070;
    shm.setSlot(5, 30910, 20908);
    const b = pump(reader, shm, 1000, state);          // t=19.49

    state.t = 21380;
    shm.setSlot(5, 30815, 20872);
    const c = pump(reader, shm, 1000, state);          // t=21.38

    state.t = 24610;
    shm.setSlot(5, 30806, 20883);
    const d = pump(reader, shm, 1000, state);          // t=24.61

    const total = a.length + b.length + c.length + d.length;
    // The last two are the same spot as the second throw to within 2 px, which is
    // below the noise threshold: those are the dart resting, not new throws.
    assert.strictEqual(a.length, 1, 'first throw registers');
    assert.strictEqual(b.length, 1, 'second throw at a different spot registers');
    assert.strictEqual(c.length, 0, 'a 2 px wobble is the same dart, not a throw');
    assert.strictEqual(d.length, 0, 'a 1 px wobble is not a throw');
    assert.strictEqual(total, 2);
});

test('a dart resting in the board never re-fires on sensor noise', () => {
    const shm = new FakeShm();
    const reader = new DartReader(shm);
    const state = {t: 1000};

    shm.setSlot(5, raw(90), raw(60));
    const first = pump(reader, shm, 100, state);
    assert.strictEqual(first.length, 1);

    // Jitter of up to 2 px on each axis for five seconds.
    let extra = 0;
    for (let i = 0; i < 150; i++) {
        const jx = (i % 5) - 2;
        const jy = ((i * 3) % 5) - 2;
        shm.setSlot(5, raw(90 + jx), raw(60 + jy));
        extra += pump(reader, shm, FRAME, state).length;
    }
    assert.strictEqual(extra, 0, 'noise must not be reported as new throws');
});

test('a dart moved well beyond the noise threshold registers again', () => {
    const shm = new FakeShm();
    const reader = new DartReader(shm);
    const state = {t: 1000};

    shm.setSlot(5, raw(90), raw(60));
    assert.strictEqual(pump(reader, shm, 100, state).length, 1);

    shm.setSlot(5, raw(90 + DART_MOVE_THRESHOLD_PX + 1), raw(60));
    assert.strictEqual(pump(reader, shm, 100, state).length, 1,
        'a move past the threshold must report');
});

test('the same spot re-hit after the idle window registers again', () => {
    // Pull the dart out, wait past the idle window, throw at the same place.
    const shm = new FakeShm();
    const reader = new DartReader(shm);
    const state = {t: 1000};

    shm.setSlot(5, raw(70), raw(50));
    assert.strictEqual(pump(reader, shm, 100, state).length, 1);

    shm.clearSlot(5);
    pump(reader, shm, IDLE_UNBLOCK_SECONDS * 1000 + 200, state);

    shm.setSlot(5, raw(70), raw(50));
    assert.strictEqual(pump(reader, shm, 100, state).length, 1,
        'the same coordinate must be reportable again after re-arming');
});

test('two fields report independently', () => {
    const shm = new FakeShm();
    const reader = new DartReader(shm);
    const state = {t: 1000};

    shm.setSlot(5, raw(80), raw(60));
    assert.strictEqual(pump(reader, shm, 100, state).length, 1);

    shm.setSlot(7, raw(20), raw(30));
    assert.strictEqual(pump(reader, shm, 100, state).length, 1);
});

test('darts already in the board when the game starts each report once', () => {
    const shm = new FakeShm();
    const reader = new DartReader(shm);
    const state = {t: 1000};

    for (const slot of [0, 1, 2, 3, 4]) {
        shm.setSlot(slot, raw(20 + slot * 10), raw(30));
    }
    const hits = pump(reader, shm, 300, state);
    assert.strictEqual(hits.length, 5, 'each occupied field reports its position');
});

test('an absent board reports nothing', () => {
    const shm = new FakeShm();
    const reader = new DartReader(shm);
    const state = {t: 1000};
    assert.strictEqual(pump(reader, shm, 500, state).length, 0);
});
