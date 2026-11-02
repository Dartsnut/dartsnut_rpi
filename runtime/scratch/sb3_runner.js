// Scratch (sb3) runner for the Dartsnut panel shm ABI.
//
// Launch (both kinds):
//   node sb3_runner.js --project <dir> --shm <display-shm-name> [--data-store <dir>]
//                      [--fps 30] [--scratch-vars]
//
// Display shm is "game_shm" for a game (started by start_game_process) and
// "dartsnut_sideload_<id>" for a sideload session. Input is always "pdoshm",
// created by the matrix service; this process only reads it.
//
// Contract, transcribed from pydartsnut 1.4.0:
//   display  shm[0]      1 = producer may write, 0 = fresh frame, 2 = consumer busy
//            shm[1..]     RGB888, PANEL.width * PANEL.height
//   input    pdoshm[0]    button bitmask: a|b|up|right|left|down|home|reserved
//            pdoshm[1..48] 12 darts, 4 bytes each, LE
//
// Dart delivery mirrors pydartsnut's InputHandler: a slot contributes one hit on
// the absent -> present transition, and re-arms only after the slot has been
// absent for IDLE_UNBLOCK_SECONDS. Hits whose device pixel falls outside the
// letterboxed 128x96 stage are dropped entirely (they are not clamped to the
// nearest edge, and they do not fire the dart broadcast).
const fs = require('fs');
const path = require('path');
const createGL = require('gl');
const shim = require('./dom_shim');
const {
    PANEL,
    PLAY,
    STAGE,
    computeGeometry,
    isInsideStage,
    panelToScratch
} = require('./panel_geometry');
const {SharedMemory, DartReader, DART_COUNT} = require('./shm_abi');

// Bit order comes from pydartsnut get_buttons().
const BUTTON_BITS = [
    'btn_a', 'btn_b', 'btn_up', 'btn_right',
    'btn_left', 'btn_down', 'btn_home', 'btn_reserved'
];

// Scratch key names, matching what the editor's key hat reports.
const BUTTON_KEYS = {
    btn_a: ' ',
    btn_b: 'x',
    btn_up: 'ArrowUp',
    btn_down: 'ArrowDown',
    btn_left: 'ArrowLeft',
    btn_right: 'ArrowRight'
};

const DEFAULT_FPS = 30;
const DART_BROADCAST = 'dart';

// Stage variables the runner maintains so a project can read dart state without
// relying on extension blocks. Optional: a project that never declares them
// simply gets nothing set.
const DART_VARIABLES = ['dart_x', 'dart_y', 'dart_index'];

function parseArgs (argv) {
    const args = {
        project: null,
        shm: 'game_shm',
        dataStore: null,
        fps: DEFAULT_FPS,
        scratchVars: true
    };
    for (let i = 2; i < argv.length; i++) {
        const arg = argv[i];
        if (arg === '--project') args.project = argv[++i];
        else if (arg === '--shm') args.shm = argv[++i];
        else if (arg === '--data-store') args.dataStore = argv[++i];
        else if (arg === '--fps') args.fps = Number(argv[++i]) || DEFAULT_FPS;
        else if (arg === '--no-scratch-vars') args.scratchVars = false;
        else if (arg === '--params') {
            try {
                const params = JSON.parse(argv[++i]);
                if (params && typeof params === 'object') {
                    if (params.project) args.project = params.project;
                    if (params.fps) args.fps = Number(params.fps) || DEFAULT_FPS;
                }
            } catch (e) { /* ignore malformed params */ }
        }
    }
    return args;
}

// The install step guarantees exactly one .sb3 at the payload root, but the
// runner does not trust that: a hand-copied project may have zero or several.
function findProject (dir) {
    let entries;
    try {
        entries = fs.readdirSync(dir);
    } catch (e) {
        return {error: `cannot read project directory ${dir}: ${e.message}`};
    }
    // Skip AppleDouble files: a payload staged on macOS can legitimately carry
    // `._game.sb3` beside `game.sb3`, and the install-time validator ignores
    // those. Counting them here would refuse a project the installer accepted.
    const sb3 = entries
        .filter(f => f.toLowerCase().endsWith('.sb3') && !f.startsWith('._'))
        .sort();
    if (sb3.length === 1) {
        return {file: path.join(dir, sb3[0])};
    }
    if (sb3.length > 1) {
        return {error: `expected exactly one .sb3 in ${dir}, found ${sb3.length}: ${sb3.join(', ')}`};
    }
    return {error: `no .sb3 found in ${dir}`};
}

function bootVm (stageWidth = STAGE.width, stageHeight = STAGE.height) {
    shim.installDom();
    const gl = createGL(stageWidth, stageHeight, {
        alpha: false,
        stencil: true,
        antialias: false,
        preserveDrawingBuffer: true
    });
    if (!gl) {
        throw new Error('headless-gl could not create a WebGL context');
    }
    shim.publishWebGLConstructors(gl);

    const canvas = {
        width: stageWidth,
        height: stageHeight,
        clientWidth: stageWidth,
        clientHeight: stageHeight,
        style: {},
        getContext: type => (String(type).startsWith('webgl') ? gl : null),
        addEventListener () {},
        removeEventListener () {},
        getBoundingClientRect: () => ({left: 0, top: 0, width: stageWidth, height: stageHeight})
    };
    gl.canvas = canvas;

    const {ScratchRender} = require('@scratch/scratch-render');
    const VM = require('@scratch/scratch-vm');
    const {ScratchStorage} = require('@scratch/scratch-storage');

    const renderer = new ScratchRender(canvas);
    const vm = new VM();
    vm.attachStorage(new ScratchStorage());
    vm.attachRenderer(renderer);
    // Without this, projects with bitmap costumes reject on load.
    vm.attachV2BitmapAdapter({
        resize: image => image,
        convertDataURIToBinary: uri => new Uint8Array(Buffer.from(uri.split(',')[1], 'base64'))
    });
    return {gl, renderer, vm, stageWidth, stageHeight};
}

// Device input -> Scratch. The only two entry points into the VM.
function createInputBridge (vm, {scratchVars = true} = {}) {
    const held = new Set();
    const stage = () => vm.runtime.getTargetForStage();

    function setStageVariable (name, value) {
        if (!scratchVars) return;
        const target = stage();
        if (!target) return;
        const variable = target.lookupVariableByNameAndType(name, '');
        if (variable) variable.value = value;
    }

    return {
        // pdoshm[0] -> key hats and "key pressed?" reporters. Only buttons that
        // map to a Scratch key are forwarded; home/reserved have no equivalent.
        handleButtonMask (mask) {
            BUTTON_BITS.forEach((button, bit) => {
                const down = Boolean(mask & (1 << bit));
                const key = BUTTON_KEYS[button];
                if (!key) return;
                if (down && !held.has(button)) {
                    held.add(button);
                    vm.postIOData('keyboard', {key, isDown: true});
                    vm.runtime.startHats('event_whenkeypressed', {KEY_OPTION: key});
                } else if (!down && held.has(button)) {
                    held.delete(button);
                    vm.postIOData('keyboard', {key, isDown: false});
                }
            });
        },

        // A dart landing at device pixel (px, py) inside the play area.
        handleDart ({px, py, index}) {
            const {x, y} = panelToScratch(px, py);
            setStageVariable('dart_x', x);
            setStageVariable('dart_y', y);
            setStageVariable('dart_index', index);
            vm.runtime.startHats('event_whenbroadcastreceived', {BROADCAST_OPTION: DART_BROADCAST});
        },

        dartVariables: DART_VARIABLES
    };
}

function openShm ({displayName = 'game_shm', inputName = 'pdoshm'} = {}) {
    const display = new SharedMemory(displayName, 1 + PANEL.width * PANEL.height * 3, true);
    let input = null;
    let dartReader = null;
    try {
        input = new SharedMemory(inputName, 1 + DART_COUNT * 4, false);
        dartReader = new DartReader(input);
    } catch (e) {
        // No pdoshm (e.g. running on a dev machine): render, but deliver no input.
        console.error(`input shm ${inputName} unavailable: ${e.message}`);
    }
    return {
        display,
        input,
        readButtonMask: () => (input ? input.readByte(0) : 0),
        readNewDartHits: () => (dartReader ? dartReader.readNewDartHits() : [])
    };
}

// The stage render size. Rendering at the panel's own stage resolution (the
// 128x96 band a 4:3 stage occupies inside the 128x128 play area) instead of
// 480x360 cuts the per-frame cost on a Pi 4 from ~30 ms to ~2 ms: readPixels
// dominates at the larger size, and the extra pixels are thrown away by the
// downscale anyway. Cost is aliasing on sprite edges, which is invisible at
// this panel's pixel pitch.
const RENDER = {width: 128, height: 96};

// Stage pixels (GL is bottom-up, RGBA) -> RGB888, placed in the letterbox band.
function blitStageIntoPanel (stagePixels, out) {
    const geometry = computeGeometry();
    const width = Math.min(RENDER.width, geometry.width);
    const height = Math.min(RENDER.height, geometry.height);
    for (let y = 0; y < height; y++) {
        const src = (RENDER.height - 1 - y) * RENDER.width * 4;
        const dst = ((geometry.oy + y) * PANEL.width + geometry.ox) * 3;
        for (let x = 0; x < width; x++) {
            out[dst + x * 3] = stagePixels[src + x * 4];
            out[dst + x * 3 + 1] = stagePixels[src + x * 4 + 1];
            out[dst + x * 3 + 2] = stagePixels[src + x * 4 + 2];
        }
    }
}

// Kept for the 480x360 path and for callers that want a filtered downscale.
function createLetterboxer () {
    const {createCanvas} = require('canvas');
    const geometry = computeGeometry();
    const panel = createCanvas(PANEL.width, PANEL.height);
    const panelCtx = panel.getContext('2d');
    const stage = createCanvas(STAGE.width, STAGE.height);
    const stageCtx = stage.getContext('2d');
    const image = stageCtx.createImageData(STAGE.width, STAGE.height);

    return function letterboxIntoPanel (stagePixels, out) {
        panelCtx.fillStyle = '#000';
        panelCtx.fillRect(0, 0, PANEL.width, PANEL.height);
        for (let y = 0; y < STAGE.height; y++) {
            const src = (STAGE.height - 1 - y) * STAGE.width * 4;
            const dst = y * STAGE.width * 4;
            image.data.set(stagePixels.subarray(src, src + STAGE.width * 4), dst);
        }
        stageCtx.putImageData(image, 0, 0);
        panelCtx.drawImage(stage, 0, 0, STAGE.width, STAGE.height,
            geometry.ox, geometry.oy, geometry.width, geometry.height);

        // getImageData returns RGBA, whereas toBuffer('raw') would return BGRA.
        const pixels = panelCtx.getImageData(0, 0, PANEL.width, PANEL.height).data;
        for (let i = 0, j = 0; i < out.length; i += 3, j += 4) {
            out[i] = pixels[j];
            out[i + 1] = pixels[j + 1];
            out[i + 2] = pixels[j + 2];
        }
    };
}

async function main () {
    const args = parseArgs(process.argv);
    if (!args.project) {
        console.error('usage: node sb3_runner.js --project <dir> --shm <name>');
        process.exit(2);
    }
    const projectDir = path.resolve(args.project);
    const found = findProject(projectDir);
    if (found.error) {
        console.error(found.error);
        process.exit(2);
    }

    const {vm, renderer, gl, stageWidth, stageHeight} = bootVm(RENDER.width, RENDER.height);
    const device = openShm({displayName: args.shm});
    const input = createInputBridge(vm, {scratchVars: args.scratchVars});
    const letterboxIntoPanel = createLetterboxer();

    await vm.loadProject(fs.readFileSync(found.file));
    vm.greenFlag();

    // Drive the step loop here rather than letting runtime.start() free-run at a
    // fixed 30 Hz regardless of panel pacing. start() is still required: it is
    // the only thing that sets currentStepTime, which the sequencer uses as its
    // per-step work budget. Leave it null and no thread ever advances.
    vm.runtime.start();
    clearInterval(vm.runtime._steppingInterval);
    vm.runtime._steppingInterval = null;
    const frameMs = 1000 / args.fps;
    vm.runtime.currentStepTime = frameMs;

    const stagePixels = new Uint8Array(stageWidth * stageHeight * 4);
    const panelBytes = Buffer.alloc(PANEL.width * PANEL.height * 3);
    let running = true;
    for (const signal of ['SIGINT', 'SIGTERM']) {
        process.on(signal, () => { running = false; });
    }

    let nextFrame = Date.now();
    while (running) {
        vm.runtime._step();
        input.handleButtonMask(device.readButtonMask());
        for (const hit of device.readNewDartHits()) {
            // Off-stage hits (the 16-row letterbox bands) are dropped, not
            // clamped: see Q16. The panel play area is 128x128 but the 4:3
            // stage only fills 128x96 of it.
            if (!isInsideStage(hit.px, hit.py)) continue;
            input.handleDart(hit);
        }
        if (Date.now() >= nextFrame) {
            renderer.draw();
            gl.readPixels(0, 0, stageWidth, stageHeight, gl.RGBA, gl.UNSIGNED_BYTE, stagePixels);
            panelBytes.fill(0);
            blitStageIntoPanel(stagePixels, panelBytes);
            if (device.display.byteAt(0) !== 2) {
                device.display.write(1, panelBytes);
                device.display.setByte(0, 0);
            }
            nextFrame = Date.now() + frameMs;
        }
        await new Promise(resolve => setImmediate(resolve));
    }
    device.display.close();
    if (device.input) device.input.close();
}

if (require.main === module) {
    main().catch(err => {
        const detail = err && err.stack ? err.stack.split('\n').slice(0, 6).join('\n') : String(err);
        console.error('runner failed:', detail);
        process.exit(1);
    });
}

module.exports = {
    RENDER,
    blitStageIntoPanel,
    bootVm,
    createInputBridge,
    createLetterboxer,
    parseArgs,
    findProject,
    BUTTON_BITS,
    BUTTON_KEYS,
    DEFAULT_FPS,
    DART_BROADCAST,
    DART_VARIABLES,
    PLAY
};
