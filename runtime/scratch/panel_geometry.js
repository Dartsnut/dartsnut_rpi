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

// Stage pixels (GL is bottom-up RGBA) -> RGB888, placed in the letterbox band.
//
// Pure geometry, deliberately kept here rather than in the runner: this module
// has no native dependencies, so the flip and the sampling can be tested without
// a GL context.
function blitStageIntoPanel (stagePixels, stageWidth, stageHeight, out) {
    const g = computeGeometry();
    const width = Math.min(g.width, PANEL.width);
    const height = Math.min(g.height, PANEL.height);
    // Map the *last* output index onto the last source index. Scaling by
    // stageHeight/height instead leaves the residue constant, so the final rows
    // of the stage are never sampled and content shifts by a few rows: at
    // 480x360 -> 96 rows that silently dropped GL rows 357-359.
    const xStep = width > 1 ? (stageWidth - 1) / (width - 1) : 0;
    const yStep = height > 1 ? (stageHeight - 1) / (height - 1) : 0;
    for (let y = 0; y < height; y++) {
        // GL rows are bottom-up; panel rows are top-down.
        const srcRow = Math.floor(stageHeight - 1 - y * yStep) * stageWidth * 4;
        const dstRow = ((g.oy + y) * PANEL.width + g.ox) * 3;
        for (let x = 0; x < width; x++) {
            const src = srcRow + Math.floor(x * xStep) * 4;
            const dst = dstRow + x * 3;
            out[dst] = stagePixels[src];
            out[dst + 1] = stagePixels[src + 1];
            out[dst + 2] = stagePixels[src + 2];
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
