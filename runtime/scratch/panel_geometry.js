// Panel geometry constants, verified against the firmware.
//
// The physical panel is 128x160, but the *play area* -- the region dart
// coordinates address and the region the game picker renders into -- is
// 128x128 at (0,0):
//   mcp_server/framebuffer.py  "top"    = crop(0,   0, 128, 128)
//                              "bottom" = crop(0, 128,  64, 160)
//   states/game.py             preview (128x128) at (0,0), game_sel.png (64x32) at (0,128)
//   pydartsnut get_darts()     both axes map to 0..127
//
// The Scratch stage is 480x360 (4:3), so it cannot fill a square play area. It
// is letterboxed: 128x96 centered at y=16..111, leaving 16 black rows above and
// below. Dart hits landing in those rows are outside the stage and are dropped
// by the runner (Q16).
const PANEL = {width: 128, height: 160};
const PLAY = {x: 0, y: 0, width: 128, height: 128};
const FOOTER = {x: 0, y: 128, width: 64, height: 32};
const STAGE = {width: 480, height: 360};

function computeGeometry() {
    const scale = Math.min(PLAY.width / STAGE.width, PLAY.height / STAGE.height);
    const w = Math.floor(STAGE.width * scale);
    const h = Math.floor(STAGE.height * scale);
    return {
        scale,
        width: w,
        height: h,
        ox: PLAY.x + Math.floor((PLAY.width - w) / 2),
        oy: PLAY.y + Math.floor((PLAY.height - h) / 2)
    };
}

// True when a play-area pixel falls inside the letterboxed stage rectangle.
function isInsideStage(px, py) {
    const g = computeGeometry();
    return px >= g.ox && px < g.ox + g.width && py >= g.oy && py < g.oy + g.height;
}

// Device pixel (0..127 inside the play area) -> Scratch stage coordinate.
function panelToScratch(px, py) {
    const g = computeGeometry();
    return {
        x: (px - g.ox) / g.scale - STAGE.width / 2,
        y: STAGE.height / 2 - (py - g.oy) / g.scale
    };
}

function scratchToPanel(x, y) {
    const g = computeGeometry();
    return {
        x: g.ox + (x + STAGE.width / 2) * g.scale,
        y: g.oy + (STAGE.height / 2 - y) * g.scale
    };
}

// Which source pixels one output pixel covers, and by how much.
//
// Weights are integers in units of 1/dstLen: output pixel i spans
// [i*srcLen, (i+1)*srcLen) and source pixel s spans [s*dstLen, (s+1)*dstLen),
// so their overlap is a whole number and every output pixel's weights sum to
// srcLen exactly. Integer weights mean no rounding drift across the two passes
// and no per-pixel division in the inner loop.
//
// Offsets are pre-multiplied by `stride` so the inner loops do no index
// arithmetic, and the taps live in flat typed arrays: this runs 30 times a
// second on a Pi, where a nested array of pairs costs ~40% more.
function areaPlan (srcLen, dstLen, stride) {
    const starts = new Int32Array(dstLen);
    const counts = new Int32Array(dstLen);
    const offsets = [];
    const weights = [];
    for (let i = 0; i < dstLen; i++) {
        const start = i * srcLen;
        const end = (i + 1) * srcLen;
        starts[i] = weights.length;
        let n = 0;
        for (let s = Math.floor(start / dstLen); s < Math.ceil(end / dstLen); s++) {
            const lo = Math.max(start, s * dstLen);
            const hi = Math.min(end, (s + 1) * dstLen);
            if (hi <= lo) continue;
            offsets.push(s * stride);
            weights.push(hi - lo);
            n++;
        }
        counts[i] = n;
    }
    return {
        starts,
        counts,
        offsets: Int32Array.from(offsets),
        weights: Int32Array.from(weights)
    };
}

// Per-size plans and the intermediate row buffer, reused across frames. Keyed
// by stage and band size, which are fixed for the life of the runner.
const blitCache = new Map();
function blitState (stageWidth, stageHeight, width, height) {
    const key = `${stageWidth}x${stageHeight}->${width}x${height}`;
    let entry = blitCache.get(key);
    if (!entry) {
        entry = {
            // Horizontal pass accumulates rows of `width` pixels, in GL row
            // order. Byte offsets are into this buffer, hence the *3 strides.
            x: areaPlan(stageWidth, width, 4),
            y: areaPlan(stageHeight, height, width * 3),
            // Top-down taps become bottom-up offsets: row sy is GL row sh-1-sy.
            flipped: null,
            rows: new Uint32Array(width * stageHeight * 3),
            total: stageWidth * stageHeight,
            reciprocal: 1 / (stageWidth * stageHeight)
        };
        entry.flipped = Int32Array.from(
            entry.y.offsets,
            offset => (stageHeight - 1) * width * 3 - offset
        );
        blitCache.set(key, entry);
    }
    return entry;
}

// Stage pixels (GL is bottom-up RGBA) -> RGB888, placed in the letterbox band.
//
// Each output pixel is the *average* of the stage pixels it covers, not one
// sample of them. The stage is 480x360 and the band is 128x96, so a nearest
// sample throws away 93% of the picture: thin outline strokes land between
// samples and come out as dashes, which is what makes a sprite read as broken.
// Averaging keeps every source pixel's contribution. Measured against a Lanczos3
// downsample of a 4x render, nearest scores 28.5 dB and area averaging 40.4 dB.
//
// Pure geometry, deliberately kept here rather than in the runner: this module
// has no native dependencies, so the flip and the sampling can be tested without
// a GL context.
function blitStageIntoPanel (stagePixels, stageWidth, stageHeight, out) {
    const g = computeGeometry();
    const width = Math.min(g.width, PANEL.width);
    const height = Math.min(g.height, PANEL.height);
    const state = blitState(stageWidth, stageHeight, width, height);
    const xPlan = state.x;
    const rows = state.rows;

    // Horizontal pass, in GL row order.
    for (let sy = 0; sy < stageHeight; sy++) {
        const srcRow = sy * stageWidth * 4;
        const dstRow = sy * width * 3;
        for (let x = 0; x < width; x++) {
            const from = xPlan.starts[x];
            const to = from + xPlan.counts[x];
            let r = 0, gg = 0, b = 0;
            for (let t = from; t < to; t++) {
                const src = srcRow + xPlan.offsets[t];
                const w = xPlan.weights[t];
                r += stagePixels[src] * w;
                gg += stagePixels[src + 1] * w;
                b += stagePixels[src + 2] * w;
            }
            const dst = dstRow + x * 3;
            rows[dst] = r;
            rows[dst + 1] = gg;
            rows[dst + 2] = b;
        }
    }

    // Vertical pass, top-down, reading the flipped offsets.
    const yPlan = state.y;
    const flipped = state.flipped;
    const reciprocal = state.reciprocal;
    for (let y = 0; y < height; y++) {
        const from = yPlan.starts[y];
        const to = from + yPlan.counts[y];
        const dstRow = ((g.oy + y) * PANEL.width + g.ox) * 3;
        for (let x = 0; x < width; x++) {
            const column = x * 3;
            let r = 0, gg = 0, b = 0;
            for (let t = from; t < to; t++) {
                const src = flipped[t] + column;
                const w = yPlan.weights[t];
                r += rows[src] * w;
                gg += rows[src + 1] * w;
                b += rows[src + 2] * w;
            }
            const dst = dstRow + column;
            out[dst] = Math.round(r * reciprocal);
            out[dst + 1] = Math.round(gg * reciprocal);
            out[dst + 2] = Math.round(b * reciprocal);
        }
    }
}

module.exports = {
    PANEL,
    PLAY,
    FOOTER,
    STAGE,
    computeGeometry,
    isInsideStage,
    panelToScratch,
    scratchToPanel,
    blitStageIntoPanel
};
