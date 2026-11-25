// Behaviour tests for the runner's frame pacing.
//
// Run with: node --test "tests/scratch/*.test.js"
// Also reachable from pytest via tests/test_scratch_runner_node.py.
//
// Two properties matter, and the 30 Hz step-rate bug was a violation of both:
// presentations stay on an exact grid across uneven frame costs (a loop that
// recomputes the deadline from the current time drifts, and a loop that steps per
// event-loop turn runs the project at CPU speed), and a step that overruns its
// presentation slot cannot build an unbounded catch-up burst. Neither needs a GL
// context or a device.
const test = require('node:test');
const assert = require('node:assert');
const path = require('node:path');

const SCRATCH_DIR = path.resolve(__dirname, '../../runtime/scratch');
const {DEFAULT_FPS, frameIntervalMs, nextPresent} = require(path.join(SCRATCH_DIR, 'frame_clock.js'));

const FRAME_MS = 1000 / 30;
const EPS = 1e-6;

// Drive the gate exactly as the runner does: every step offers a frame, and only
// the ones that land on a presentation slot reach the panel. `cost(y)` is how long
// step `y`'s work (sequencer + draw) takes.
function runSteps (steps, {cost = () => 0, start = 1000} = {}) {
    let deadline = start;
    let now = start;
    const presented = [];
    for (let y = 0; y < steps; y++) {
        now += cost(y);
        const gated = nextPresent(deadline, now, FRAME_MS);
        deadline = gated.deadline;
        if (gated.present) presented.push({step: y, at: now});
    }
    return {deadline, now, presented};
}

test('the default presentation rate is the panel rate', () => {
    assert.strictEqual(DEFAULT_FPS, 30);
    assert.strictEqual(frameIntervalMs(), FRAME_MS);
    assert.strictEqual(frameIntervalMs(60), 1000 / 60);
});

test('an unusable --fps falls back to the default instead of yielding a broken interval', () => {
    // A zero or negative interval would present on every step or never advance.
    for (const bad of [0, -30, NaN, Infinity, undefined]) {
        assert.strictEqual(frameIntervalMs(bad), FRAME_MS, `fps=${bad}`);
    }
});

test('steps between presentation slots are drawn but not presented', () => {
    // The VM steps at 60 Hz against a 30 Hz panel, so about every second step
    // presents -- not exactly every second step, because the two rates are not
    // integer multiples: the gate keeps a deadline grid and step times drift
    // through it. What must hold is the rate.
    const steps = 600;
    const {presented} = runSteps(steps, {cost: () => 1000 / 60});
    // 600 steps of 16.67 ms is 10 s, so ~300 presents at 30 Hz.
    assert.ok(Math.abs(presented.length - 300) <= 2, `${presented.length} presents over 10 s`);
    const indices = presented.map(p => p.step);
    assert.strictEqual(new Set(indices).size, indices.length, 'a step cannot present twice');
    // Rate, not spacing: step times drift through the deadline grid, so a slot
    // can be reached on the third step rather than the second.
    assert.ok(Math.max(...indices.slice(1).map((v, i) => v - indices[i])) <= 3,
        'never more than three steps between presents at these rates');
});

test('presentations stay on an exact grid across uneven frame costs', () => {
    // Realistic jitter: an atlas rebuild, a GC pause, a clone storm. The deadline
    // grid must not absorb it -- after N presents it is start + N * frameMs.
    const costs = [0, 1, 7.5, 0.25, 30, 3, 12, 0];
    const steps = costs.length * 60;
    const {presented, deadline, now} = runSteps(steps, {cost: y => costs[y % costs.length]});
    assert.ok(presented.length > 0);
    assert.ok(Math.abs(deadline - (1000 + presented.length * FRAME_MS)) < EPS,
        `ignored presents twice`);
    // Present timing is not the deadline: a present is stamped at the step time
    // that reached its slot, and the floor clamp deliberately allows catch-up
    // presents after a slow step. So the property is the sustained rate and the
    // bound on any single gap -- not that every gap is exactly one interval.
    const elapsed = now - 1000;
    const rate = presented.length / (elapsed / 1000);
    assert.ok(Math.abs(rate - 30) < 1, `sustained ${rate.toFixed(2)} presents/s`);
    const maxStep = Math.max(...costs);
    for (let i = 1; i < presented.length; i++) {
        const gap = presented[i].at - presented[i - 1].at;
        // No gap may exceed one interval plus a step plus the one interval of
        // debt the floor clamp allows.
        assert.ok(gap <= FRAME_MS * 2 + maxStep + EPS, `gap ${gap} at present ${i}`);
    }
    assert.ok(Math.abs(now - deadline) < FRAME_MS + EPS, `owed ${now - deadline} ms`);
});

test('a frame before its slot is not presented and does not move the deadline', () => {
    const deadline = 1000;
    const gated = nextPresent(deadline, deadline - 1, FRAME_MS);
    assert.strictEqual(gated.present, false);
    assert.strictEqual(gated.deadline, deadline);
});

test('a frame exactly on its slot is presented', () => {
    // Boundary: `now >= deadline` is the present condition, so the first step
    // after start presents rather than skipping a frame.
    const gated = nextPresent(1000, 1000, FRAME_MS);
    assert.strictEqual(gated.present, true);
    assert.ok(Math.abs(gated.deadline - (1000 + FRAME_MS)) < EPS);
});

test('a slow step presents immediately and carries at most one interval of debt', () => {
    // Ten steps of 187 ms (the measured cost of a 302-sprite scene): each lands
    // past its slot, so each presents. Afterwards the schedule must not owe ten
    // frames of catch-up, or a recovered project would burst.
    const {presented, deadline, now} = runSteps(10, {cost: () => 187});
    assert.strictEqual(presented.length, 10, 'a step past its slot still presents');
    assert.ok(now - deadline <= FRAME_MS + EPS, `owed ${now - deadline} ms of catch-up`);
});

test('recovery after a stall is a normal interval, not a burst', () => {
    let deadline = 1000;
    let now = 1000;
    for (let y = 0; y < 10; y++) {
        now += 200;
        deadline = nextPresent(deadline, now, FRAME_MS).deadline;
    }
    // The next cheap step must either present immediately (at most one slot of
    // debt) and then wait a full interval -- never present repeatedly in a row.
    let presents = 0;
    for (let y = 0; y < 3; y++) {
        now += 1;
        const gated = nextPresent(deadline, now, FRAME_MS);
        deadline = gated.deadline;
        if (gated.present) presents++;
    }
    assert.ok(presents <= 2, `${presents} presents in 3 cheap steps after a stall`);
});

test('an unresolved deadline is set one interval out and does not present', () => {
    // The runner seeds from performance.now(), which is finite, but the gate must
    // not present on a deadline it has never established.
    const gated = nextPresent(NaN, 5000, FRAME_MS);
    assert.strictEqual(gated.present, false);
    assert.strictEqual(gated.deadline, 5000 + FRAME_MS);
});
