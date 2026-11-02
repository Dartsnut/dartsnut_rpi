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

module.exports = {
    PANEL,
    PLAY,
    FOOTER,
    STAGE,
    computeGeometry,
    isInsideStage,
    panelToScratch,
    scratchToPanel
};
