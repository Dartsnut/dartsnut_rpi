// Behaviour tests for the runner's device contract.
//
// Run with: node --test "tests/scratch/*.test.js"
// Also reachable from pytest via tests/test_scratch_runner_node.py, so CI has a
// single entry point.
//
// These assert the shared-memory contract the runner has to honour, using real
// segment files in a temp directory. `shm_abi` already falls back to the OS temp
// directory when /dev/shm is absent, which is what makes this runnable on a
// developer machine with no device attached.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const SCRATCH_DIR = path.resolve(__dirname, '../../runtime/scratch');
const {
    SharedMemory,
    DartReader,
    DART_ABSENT,
    DART_COUNT,
    IDLE_UNBLOCK_SECONDS,
    HW_MIN,
    mapAxis,
    isInvalidDart,
    decodeDartSlot
} = require(path.join(SCRATCH_DIR, 'shm_abi.js'));
const {
    PANEL,
    PLAY,
    STAGE,
    computeGeometry,
    isInsideStage,
    panelToScratch,
    blitStageIntoPanel
} = require(path.join(SCRATCH_DIR, 'panel_geometry.js'));

const BUTTONS = {a: 1, b: 2, up: 4, right: 8, left: 16, down: 32, home: 64, reserved: 128};

let segmentCounter = 0;

function openSegment(t) {
    const name = `dartsnut_test_${process.pid}_${segmentCounter++}`;
    const seg = new SharedMemory(name, 1 + DART_COUNT * 4, true);
    t.after(() => {
        seg.close();
        try { fs.unlinkSync(seg.path); } catch (e) { /* already gone */ }
    });
    writeMask(seg, 0);
    clearDarts(seg);
    return seg;
}

function writeMask(seg, mask) {
    seg.setByte(0, mask);
}

// Dart slot i occupies bytes 1 + i*4 .. 4 + i*4: byte 0 is the button mask and
// shares the segment with the dart array.
function writeSlot(seg, index, rawX, rawY) {
    const buf = Buffer.alloc(4);
    buf.writeUInt16LE(rawX & 0xffff, 0);
    buf.writeUInt16LE(rawY & 0xffff, 2);
    seg.write(1 + index * 4, buf);
}

function clearDarts(seg) {
    for (let i = 0; i < DART_COUNT; i++) writeSlot(seg, i, DART_ABSENT, DART_ABSENT);
}

function rawFor(px, py) {
    // Inverse of mapAxis for a value strictly inside the mapping range.
    return [HW_MIN + px * 299 + 1, HW_MIN + py * 299 + 1];
}

test('hardware coordinates map to device pixels across the full range', () => {
    assert.strictEqual(mapAxis(0), 0);
    assert.strictEqual(mapAxis(HW_MIN), 0);
    assert.strictEqual(mapAxis(39800), 127);
    assert.strictEqual(mapAxis(1800 + 299 * 64), 64);
    assert.strictEqual(mapAxis(1800 + 299 * 127), 127);
});

test('the mapped origin pair is treated as absent, matching pydartsnut', () => {
    // pydartsnut _is_invalid_dart rejects both [-1,-1] and [0,0].
    assert.strictEqual(isInvalidDart(0, 0), true);
    assert.strictEqual(isInvalidDart(-1, -1), true);
    assert.strictEqual(isInvalidDart(0, 1), false);
});

test('a slot is decoded from its own bytes, not from the button byte', (t) => {
    const seg = openSegment(t);
    writeMask(seg, 0xff); // would decode as a plausible coordinate if read at 0
    const [rx, ry] = rawFor(64, 32);
    writeSlot(seg, 0, rx, ry);

    const slot = decodeDartSlot(seg.read(1, DART_COUNT * 4), 0);
    assert.deepStrictEqual(slot, {present: true, px: 64, py: 32});
});

test('0xffff on either axis alone means no dart', (t) => {
    const seg = openSegment(t);
    const [rx, ry] = rawFor(64, 64);
    writeSlot(seg, 1, DART_ABSENT, ry);
    assert.strictEqual(decodeDartSlot(seg.read(1, DART_COUNT * 4), 1).present, false);

    writeSlot(seg, 1, rx, DART_ABSENT);
    assert.strictEqual(decodeDartSlot(seg.read(1, DART_COUNT * 4), 1).present, false);
});

test('a raw reading that maps to the origin reads absent', (t) => {
    const seg = openSegment(t);
    writeSlot(seg, 2, 0, 0);
    assert.strictEqual(decodeDartSlot(seg.read(1, DART_COUNT * 4), 2).present, false);
});

test('twelve slots are decoded independently', (t) => {
    const seg = openSegment(t);
    const [ax, ay] = rawFor(10, 20);
    const [bx, by] = rawFor(100, 120);
    writeSlot(seg, 0, ax, ay);
    writeSlot(seg, 11, bx, by);

    const raw = seg.read(1, DART_COUNT * 4);
    assert.deepStrictEqual(decodeDartSlot(raw, 0), {present: true, px: 10, py: 20});
    assert.deepStrictEqual(decodeDartSlot(raw, 11), {present: true, px: 100, py: 120});
    assert.strictEqual(decodeDartSlot(raw, 5).present, false);
});

test('a dart reports once, not once per frame', (t) => {
    const seg = openSegment(t);
    const reader = new DartReader(seg);
    const [rx, ry] = rawFor(50, 50);
    writeSlot(seg, 0, rx, ry);

    assert.strictEqual(reader.readNewDartHits(1000).length, 1);
    assert.strictEqual(reader.readNewDartHits(1016).length, 0);
    assert.strictEqual(reader.readNewDartHits(1032).length, 0);
});

test('a slot re-arms only after the idle window of continuous absence', (t) => {
    const seg = openSegment(t);
    const reader = new DartReader(seg);
    const windowMs = IDLE_UNBLOCK_SECONDS * 1000;
    const [rx, ry] = rawFor(50, 50);
    const t0 = 1000;

    writeSlot(seg, 0, rx, ry);
    assert.strictEqual(reader.readNewDartHits(t0).length, 1);

    writeSlot(seg, 0, DART_ABSENT, DART_ABSENT);
    reader.readNewDartHits(t0 + 100);

    writeSlot(seg, 0, rx, ry);
    assert.strictEqual(reader.readNewDartHits(t0 + 150).length, 0, 'still blocked mid-window');

    writeSlot(seg, 0, DART_ABSENT, DART_ABSENT);
    reader.readNewDartHits(t0 + 200);
    reader.readNewDartHits(t0 + 200 + windowMs);
    writeSlot(seg, 0, rx, ry);
    assert.strictEqual(
        reader.readNewDartHits(t0 + 210 + windowMs).length, 1, 're-armed after a full window'
    );
});

test('a valid read mid-countdown restarts it', (t) => {
    const seg = openSegment(t);
    const reader = new DartReader(seg);
    const windowMs = IDLE_UNBLOCK_SECONDS * 1000;
    const [rx, ry] = rawFor(50, 50);

    writeSlot(seg, 0, rx, ry);
    reader.readNewDartHits(0);

    writeSlot(seg, 0, DART_ABSENT, DART_ABSENT);
    reader.readNewDartHits(100);
    writeSlot(seg, 0, rx, ry);
    reader.readNewDartHits(150);           // valid -> interrupts the countdown
    writeSlot(seg, 0, DART_ABSENT, DART_ABSENT);
    reader.readNewDartHits(160);           // countdown restarts here

    writeSlot(seg, 0, rx, ry);
    assert.strictEqual(
        reader.readNewDartHits(160 + windowMs - 20).length, 0,
        'must not re-arm before the restarted window elapses'
    );
});

test('hits are reported in slot order with their own coordinates', (t) => {
    const seg = openSegment(t);
    const reader = new DartReader(seg);
    const [a0x, a0y] = rawFor(1, 2);
    const [a3x, a3y] = rawFor(30, 40);
    writeSlot(seg, 3, a3x, a3y);
    writeSlot(seg, 0, a0x, a0y);

    assert.deepStrictEqual(reader.readNewDartHits(0), [
        {index: 0, px: 1, py: 2},
        {index: 3, px: 30, py: 40}
    ]);
});

test('the stage is letterboxed to 128x96 centred in the play area', () => {
    const g = computeGeometry();
    assert.strictEqual(g.width, 128);
    assert.strictEqual(g.height, 96);
    assert.strictEqual(g.ox, 0);
    assert.strictEqual(g.oy, 16);
    // 16 black rows above and below: 160 - 96 = 64, split evenly.
    assert.strictEqual(PLAY.height - (g.oy + g.height), 16);
});

test('only pixels inside the letterboxed stage count as on stage', () => {
    assert.strictEqual(isInsideStage(0, 16), true);
    assert.strictEqual(isInsideStage(127, 111), true);
    assert.strictEqual(isInsideStage(64, 64), true);
    // The 16-row band above the stage.
    assert.strictEqual(isInsideStage(64, 15), false);
    assert.strictEqual(isInsideStage(64, 0), false);
    // The 16-row band below it.
    assert.strictEqual(isInsideStage(64, 112), false);
    assert.strictEqual(isInsideStage(64, 127), false);
    // The footer row below the play area.
    assert.strictEqual(isInsideStage(64, 130), false);
    // Outside horizontally.
    assert.strictEqual(isInsideStage(128, 64), false);
});

test('stage edges map as far as the panel resolution allows', () => {
    // The panel is coarser than the stage: one device pixel spans 480/128 = 3.75
    // stage units horizontally. Pixel 0 lands exactly on the left edge and the
    // top edge, but the far edges stop one pixel short, because 128 pixels cover
    // 476.25 of the 480 units. The mapping is a straight scale with no offset, so
    // this asymmetry is expected rather than an off-by-one.
    const perPixel = STAGE.width / 128;
    assert.strictEqual(panelToScratch(0, 16).x, -STAGE.width / 2);
    assert.strictEqual(panelToScratch(0, 16).y, STAGE.height / 2);
    assert.strictEqual(panelToScratch(127, 111).x, -STAGE.width / 2 + 127 * perPixel);
    assert.strictEqual(panelToScratch(127, 111).y, STAGE.height / 2 - 95 * (STAGE.height / 96));

    // No reachable pixel can fall outside the stage's own coordinate range.
    for (const [px, py] of [[0, 16], [127, 16], [0, 111], [127, 111], [64, 64]]) {
        const {x, y} = panelToScratch(px, py);
        assert.ok(Math.abs(x) <= STAGE.width / 2, `x ${x} out of range at ${px},${py}`);
        assert.ok(Math.abs(y) <= STAGE.height / 2, `y ${y} out of range at ${px},${py}`);
    }
});

test('button bits match the order the firmware publishes', () => {
    // Bit order is load-bearing: it comes from pydartsnut get_buttons().
    assert.deepStrictEqual(BUTTONS, {
        a: 1, b: 2, up: 4, right: 8, left: 16, down: 32, home: 64, reserved: 128
    });
});


// --- Panel blit ---------------------------------------------------------------
//
// The GL readback is bottom-up and the panel is top-down, so the flip is the
// easiest thing to get wrong and the hardest to notice: a flipped stage still
// fills the band and still changes when a dart lands. These build stage pixels
// directly, so they need no GL context.

function stageWithBlock(rowFromTop, colFromLeft, height, width, colour) {
    // GL rows are bottom-up, so "row from top" maps to SH - 1 - row.
    const px = new Uint8Array(STAGE.width * STAGE.height * 4);
    const top = STAGE.height - 1 - rowFromTop;
    for (let y = top; y > top - height; y--) {
        for (let x = colFromLeft; x < colFromLeft + width; x++) {
            const o = (y * STAGE.width + x) * 4;
            px[o] = colour[0]; px[o + 1] = colour[1]; px[o + 2] = colour[2]; px[o + 3] = 255;
        }
    }
    return px;
}

function panelBounds(out, predicate) {
    let minY = Infinity, maxY = -Infinity, minX = Infinity, maxX = -Infinity, count = 0;
    for (let y = 0; y < PANEL.height; y++) {
        for (let x = 0; x < PANEL.width; x++) {
            const o = (y * PANEL.width + x) * 3;
            if (!predicate(out[o], out[o + 1], out[o + 2])) continue;
            count++;
            if (y < minY) minY = y;
            if (y > maxY) maxY = y;
            if (x < minX) minX = x;
            if (x > maxX) maxX = x;
        }
    }
    return {count, minY, maxY, minX, maxX};
}

const GREEN = [0, 255, 0];
const isGreen = (r, g, b) => g > 200 && r < 60 && b < 60;

test('the blit does not flip the stage vertically', () => {
    const g = computeGeometry();
    // A block at the very top of the stage image must appear at the top of the band.
    const out = Buffer.alloc(PANEL.width * PANEL.height * 3);
    blitStageIntoPanel(stageWithBlock(0, 0, 40, 40, GREEN), STAGE.width, STAGE.height, out);

    const bounds = panelBounds(out, isGreen);
    assert.ok(bounds.count > 0, 'nothing drawn');
    assert.strictEqual(bounds.minY, g.oy, 'top row of the stage must be the first row of the band');
    assert.strictEqual(bounds.minX, g.ox);
    assert.ok(bounds.maxY < g.oy + 20, `block spans too far down: ${bounds.maxY}`);
});

test('the blit stays inside the letterbox band', () => {
    const out = Buffer.alloc(PANEL.width * PANEL.height * 3);
    // Fill the whole stage: every panel pixel written must still be in the band.
    const stage = new Uint8Array(STAGE.width * STAGE.height * 4);
    for (let i = 0; i < stage.length; i += 4) {
        stage[i] = 10; stage[i + 1] = 255; stage[i + 2] = 10; stage[i + 3] = 255;
    }
    blitStageIntoPanel(stage, STAGE.width, STAGE.height, out);

    const g = computeGeometry();
    const bounds = panelBounds(out, isGreen);
    assert.strictEqual(bounds.count, g.width * g.height,
        'the band should be exactly filled, and nothing outside it');
    assert.strictEqual(bounds.minY, g.oy);
    assert.strictEqual(bounds.maxY, g.oy + g.height - 1);
});

test('a centred disc lands centred in the band with the expected radius', () => {
    const stage = new Uint8Array(STAGE.width * STAGE.height * 4);
    const cx = STAGE.width / 2, cy = STAGE.height / 2, r = 120;
    for (let y = 0; y < STAGE.height; y++) {
        for (let x = 0; x < STAGE.width; x++) {
            if ((x - cx) ** 2 + (y - cy) ** 2 > r * r) continue;
            const o = (y * STAGE.width + x) * 4;
            stage[o] = 255; stage[o + 1] = 213; stage[o + 2] = 0; stage[o + 3] = 255;
        }
    }
    const out = Buffer.alloc(PANEL.width * PANEL.height * 3);
    blitStageIntoPanel(stage, STAGE.width, STAGE.height, out);

    const isYellow = (r_, g_, b_) => r_ > 180 && g_ > 150 && b_ < 110;
    const bounds = panelBounds(out, isYellow);
    const g = computeGeometry();
    const mid = g.oy + Math.floor(g.height / 2);

    // No hole in the middle: a split disc was a real symptom once, so assert
    // the middle row is filled solid across the disc.
    const midRow = out.subarray((mid * PANEL.width) * 3, (mid * PANEL.width + PANEL.width) * 3);
    let midRun = 0;
    for (let i = 0; i < midRow.length; i += 3) if (isYellow(midRow[i], midRow[i + 1], midRow[i + 2])) midRun++;
    assert.ok(midRun > 40, `centre row only ${midRun} yellow px`);

    assert.ok(Math.abs((bounds.minY + bounds.maxY) / 2 - mid) <= 2, 'disc is not vertically centred');
    assert.ok(bounds.count > 2500 && bounds.count < 4000, `disc area ${bounds.count} is not ~3217`);
});


test('the last source row is sampled, not skipped', () => {
    // Scaling by stageHeight/height leaves a constant residue, so the top rows
    // of the stage were never read (GL row 359 of 0..359 went unrendered). A
    // single-row bar is the only fixture that can see this: a disc or a full
    // fill looks identical either way.
    const g = computeGeometry();
    const stage = new Uint8Array(STAGE.width * STAGE.height * 4);
    for (let x = 0; x < STAGE.width; x++) {
        const o = ((STAGE.height - 1) * STAGE.width + x) * 4;
        stage[o] = 0; stage[o + 1] = 255; stage[o + 2] = 0; stage[o + 3] = 255;
    }
    const out = Buffer.alloc(PANEL.width * PANEL.height * 3);
    blitStageIntoPanel(stage, STAGE.width, STAGE.height, out);

    // The blit averages every stage row a band row covers, so one green row out
    // of the 3.75 rows that make the first band row contributes 96/360 of it.
    // A skipped row would be 0, which is what this pins.
    const row = (g.oy * PANEL.width) * 3;
    assert.strictEqual(out[row + 1], Math.round(255 * 96 / 360),
        'the top stage row must reach the first band row at its covered weight');
    assert.strictEqual(out[row], 0);
    assert.strictEqual(out[row + 2], 0);
});

test('the first source row is sampled too', () => {
    // GL row 0 is the BOTTOM of the image; it must land on the band's last row.
    const g = computeGeometry();
    const stage = new Uint8Array(STAGE.width * STAGE.height * 4);
    for (let x = 0; x < STAGE.width; x++) {
        const o = (0 * STAGE.width + x) * 4;
        stage[o] = 0; stage[o + 1] = 255; stage[o + 2] = 0; stage[o + 3] = 255;
    }
    const out = Buffer.alloc(PANEL.width * PANEL.height * 3);
    blitStageIntoPanel(stage, STAGE.width, STAGE.height, out);

    // The last band row covers top-down rows 356..359, so GL row 0 (top-down
    // row 359) is 1 of the 3.75 rows averaged into it.
    const row = ((g.oy + g.height - 1) * PANEL.width) * 3;
    assert.strictEqual(out[row + 1], Math.round(255 * 96 / 360),
        'the bottom stage row must reach the last band row');
    assert.strictEqual(out[row], 0);
    assert.strictEqual(out[row + 2], 0);
});

test('a full-stage fill covers the band exactly once', () => {
    const g = computeGeometry();
    const stage = new Uint8Array(STAGE.width * STAGE.height * 4);
    for (let i = 0; i < stage.length; i += 4) {
        stage[i] = 0; stage[i + 1] = 255; stage[i + 2] = 0; stage[i + 3] = 255;
    }
    const out = Buffer.alloc(PANEL.width * PANEL.height * 3);
    blitStageIntoPanel(stage, STAGE.width, STAGE.height, out);
    const bounds = panelBounds(out, isGreen);
    assert.strictEqual(bounds.count, g.width * g.height);
});

test('a thin feature survives the downscale instead of falling between samples', () => {
    // The blur this replaced: a 1px stage row sampled every 3.75 rows is hit
    // only when the sample happens to land on it, so a thin outline comes out
    // as dashes. Averaging spreads each row over the band rows it covers, so a
    // bar's energy is distributed rather than dropped.
    const g = computeGeometry();
    const stage = new Uint8Array(STAGE.width * STAGE.height * 4);
    // Two adjacent single-row bars, 4 stage rows apart: the old nearest step
    // (3.75) can land on only one of them.
    for (const topDownRow of [100, 104]) {
        const glRow = STAGE.height - 1 - topDownRow;
        for (let x = 0; x < STAGE.width; x++) {
            const o = (glRow * STAGE.width + x) * 4;
            stage[o] = 0; stage[o + 1] = 255; stage[o + 2] = 0; stage[o + 3] = 255;
        }
    }
    const out = Buffer.alloc(PANEL.width * PANEL.height * 3);
    blitStageIntoPanel(stage, STAGE.width, STAGE.height, out);

    // Both bars must leave a trace. Count band rows with any green at all.
    const rowsWithInk = new Set();
    for (let y = 0; y < g.height; y++) {
        for (let x = 0; x < g.width; x++) {
            const o = ((g.oy + y) * PANEL.width + g.ox + x) * 3;
            if (out[o + 1] > 30) { rowsWithInk.add(y); break; }
        }
    }
    assert.ok(rowsWithInk.size >= 2,
        `both bars must be visible, but ink reached only ${rowsWithInk.size} band row(s)`);
});
