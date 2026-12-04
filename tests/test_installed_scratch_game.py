"""Installed Scratch games: picker to an acknowledged game frame."""

import hashlib
import json
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import tomllib
import zipfile
from multiprocessing import shared_memory
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image

import game_lifecycle as gl
from core import app_env
from core.app_env import app_venv_ready, ensure_app_venv, install_app_tarball
from core.app_metadata import write_app_metadata
from runtime.display_loop import DimWindowRuntime, run_main_loop
from runtime.sideload_session import SideloadError, SideloadSessionManager
from states.game import GameSelectState, InGameState

LEGACY_MANIFEST = '[project]\nname="dartsnut-sb3-game"\nversion="0.0.0"\ndependencies=[]\n'


def _project(path, **manifest):
    blocks = {
        "flag": {"topLevel": True, "opcode": "event_whenflagclicked", "next": "show"},
        "show": {"opcode": "looks_show", "next": "advisory"},
        "advisory": {"opcode": "custom_unsupported"},
        "b": {"topLevel": True, "opcode": "event_whenkeypressed", "next": "move",
              "fields": {"KEY_OPTION": ["b", None]}},
        "move": {"opcode": "motion_setx", "inputs": {"X": [1, [4, "120"]]}},
    }
    targets = [{"isStage": True, "name": "Stage"}, {
        "name": "Trace", "visible": False, "x": 0, "y": 0, "blocks": blocks,
        "costumes": [{"name": "red", "md5ext": "red.svg", "rotationCenterX": 15, "rotationCenterY": 15}],
    }]
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("project.json", json.dumps({"targets": targets, **manifest}))
        archive.writestr("red.svg", '<svg xmlns="http://www.w3.org/2000/svg" width="30" height="30" '
                         'viewBox="0 0 30 30"><rect width="30" height="30" fill="#ff0000"/></svg>')
    return path


def _picker(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = tmp_path / "saved"
    store.mkdir()
    (store / "score").write_text("117")
    monkeypatch.setattr(gl, "get_user_data_store_path", lambda _: str(store))
    monkeypatch.setattr(gl.assets, "create_loading_image", lambda: Image.new("RGB", (128, 160)))
    monkeypatch.setenv("DARTSNUT_NODE_BIN", str(tmp_path / "absent-node"))
    monkeypatch.setenv("DARTSNUT_SCRATCH_RUNTIME_DIR", str(tmp_path / "absent-runtime"))
    monkeypatch.delenv("DISPLAY", raising=False)

    def no_download(*_):
        pytest.fail("local game must not be downloaded again")

    monkeypatch.setattr(gl, "ensure_game_downloaded", no_download)
    frames = []
    ctx = SimpleNamespace(
        game=None, game_list=[{"id": "sb3game"}], game_index=0,
        display=SimpleNamespace(update_frame_buffer=frames.append), reload_conf=False,
        game_environment_ready=None, start_game=False, game_id=None,
        start_game_process=gl.start_game_process, term_game_process=gl.term_game_process,
        term_widget_processes=None, set_game_status=None, transition_to=lambda state: None,
    )
    return ctx, store, frames


def _legacy_install(tmp_path, uv=None, *, prefixed=True):
    app = tmp_path / "apps" / "sb3game"
    app.mkdir(parents=True)
    if uv:
        subprocess.run([uv, "venv", "--python", "3.11", str(app / ".venv")], check=True)
    else:
        (app / ".venv" / "bin").mkdir(parents=True)
        (app / ".venv" / "bin" / "python").symlink_to(sys.executable)
    (app / "main.py").write_text("raise AssertionError('old launcher ran')\n")
    (app / "pyproject.toml").write_text(LEGACY_MANIFEST)
    write_app_metadata("sb3game", {"id": "sb3game", "type": "game", "name": "Saved game", "version": "1.0"})
    stamp = hashlib.sha256(f"{LEGACY_MANIFEST}\n---\ngame\n---\n1.0".encode()).hexdigest()
    (app / ".venv" / ".dartsnut_stamp").write_text(("v2:" if prefixed else "") + stamp)
    assert app_venv_ready("sb3game")
    _project(app / "Old Game.SB3")
    return app


def _archive(tmp_path, projects):
    payload = tmp_path / "payload"
    payload.mkdir()
    for name, manifest in projects.items():
        _project(payload / name, **manifest)
    for name, content in {
        "main.py": "raise AssertionError('uploader launcher ran')\n",
        "pydartsnut_scratch.py": "raise AssertionError('uploader module ran')\n",
        "pyproject.toml": '[project]\nname="untrusted"\ndependencies=["untrusted"]\n',
        "uv.toml": 'index-url = "https://example.invalid/"\n',
        "uv.lock": "invalid lock\n",
        ".venv/untrusted": "not a firmware environment\n",
    }.items():
        file = payload / name
        file.parent.mkdir(exist_ok=True)
        file.write_text(content)
    path = tmp_path / "upload.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        archive.add(payload, arcname="upload")
    return str(path)


def _download_game(tmp_path):
    archive = _archive(tmp_path, {"Installed Game.SB3": {}})
    app = Path(install_app_tarball(archive, "sb3game"))
    write_app_metadata("sb3game", {"id": "sb3game", "type": "game", "name": "Downloaded", "version": "2.0"})
    assert ensure_app_venv("sb3game", defer_scratch=True)
    assert not app_venv_ready("sb3game")
    return app


def _wait_for(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        assert time.monotonic() < deadline, "expected game state did not become visible"
        time.sleep(0.005)


def _map_child_shared_memory(python, aliases):
    site_packages = subprocess.check_output(
        [python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True,
    ).strip()
    # Keep real shared-memory I/O while isolating the SDK's fixed device names.
    (Path(site_packages) / "test_shm.pth").write_text(
        "import multiprocessing.shared_memory as shm; attach = shm.SharedMemory; "
        f"shm.SharedMemory = lambda name, *args, _attach=attach, **kwargs: "
        f"_attach({aliases!r}.get(name, name), *args, **kwargs)\n"
    )


@pytest.mark.parametrize("rolled_back_launcher_only", [False, True])
def test_picker_migrates_an_old_environment_before_launch(tmp_path, monkeypatch, rolled_back_launcher_only):
    ctx, store, _ = _picker(tmp_path, monkeypatch)
    app = _legacy_install(tmp_path, prefixed=False)
    manifest_path = app / "pyproject.toml"
    if rolled_back_launcher_only:
        managed_manifest = app_env.DEFAULTS_DIR / "scratch_pyproject.toml"
        manifest_path.write_bytes(managed_manifest.read_bytes())
        manifest = manifest_path.read_text()
        stamp = hashlib.sha256(f"{manifest}\n---\ngame\n---\n1.0".encode()).hexdigest()
        (app / ".venv" / ".dartsnut_stamp").write_text(f"v2:{stamp}")
    original_manifest = manifest_path.read_bytes()
    project = app / "Old Game.SB3"
    original_project = project.read_bytes()
    sidecar = app / ".dartsnut_backend.json"
    original_sidecar = sidecar.read_bytes()
    resets = {}
    monkeypatch.setattr(gl, "reset_app_environment_async", lambda app_id, **kwargs: resets.update({app_id: kwargs}) or True)

    GameSelectState().handle_input(ctx, {"btn_a": True})

    assert (app / "main.py").read_text() == "raise AssertionError('old launcher ran')\n"
    assert manifest_path.read_bytes() == original_manifest
    assert not app_venv_ready("sb3game")
    assert ctx.game is None
    assert project.read_bytes() == original_project
    assert sidecar.read_bytes() == original_sidecar
    assert (store / "score").read_text() == "117"
    ctx.game = {"game_id": "chess"}
    resets["sb3game"]["on_done"](True)
    assert ctx.game_environment_ready is None
    assert ctx.game["game_id"] == "chess"


@pytest.mark.parametrize("projects, message", [
    ({"a.sb3": {}, "b.sb3": {}}, "exactly one"),
    ({"a.sb3": {"targets": []}}, "no targets"),
    ({"a.sb3": {"targets": [{"name": "Sprite"}]}}, "no stage target"),
    ({"a.sb3": {"extensionURLs": {"remote": "https://example.invalid/ext.js"}}}, "custom extension"),
])
def test_invalid_download_keeps_working_install(tmp_path, monkeypatch, projects, message):
    monkeypatch.chdir(tmp_path)
    installed = tmp_path / "apps" / "sb3game"
    installed.mkdir(parents=True)
    original = _project(installed / "good.sb3").read_bytes()

    with pytest.raises(ValueError, match=message):
        install_app_tarball(_archive(tmp_path, projects), "sb3game")

    assert (installed / "good.sb3").read_bytes() == original


def test_cold_offline_setup_is_observable_and_does_not_redownload(tmp_path, monkeypatch):
    ctx, store, frames = _picker(tmp_path, monkeypatch)
    app = _download_game(tmp_path)
    project = app / "Installed Game.SB3"
    original = project.read_bytes()
    entered, finish = threading.Event(), threading.Event()
    statuses, notices = [], []
    ctx.set_game_status = lambda *status: statuses.append(status)
    monkeypatch.setattr(gl, "show_snackbar", lambda message, **kwargs: notices.append(message))
    monkeypatch.setattr(app_env, "FAST_BACKOFF_SECONDS", ())

    def offline(command, **_):
        assert command[-2:] == ["--python", ">=3.12"]
        entered.set()
        assert finish.wait(3)
        raise subprocess.CalledProcessError(1, command, stderr="offline")

    monkeypatch.setattr(app_env.subprocess, "run", offline)
    GameSelectState().handle_input(ctx, {"btn_a": True})
    try:
        assert entered.wait(1)
        assert len(frames) == 1 and ctx.game is None
    finally:
        finish.set()
    _wait_for(lambda: ("sb3game", "error") in statuses)
    assert notices[-1] == gl.FAILED_TO_RESET_ENVIRONMENT_MESSAGE
    assert ctx.game_environment_ready is None
    assert not app_env.app_venv_setup_failed("sb3game")
    assert project.read_bytes() == original
    assert (store / "score").read_text() == "117"


@pytest.mark.parametrize("installed", ["new", "legacy-node", "engine-0.4.0"])
def test_picker_launches_the_engine_to_a_frame_offline(tmp_path, monkeypatch, installed, scratch_wheel):
    ctx, store, frames = _picker(tmp_path, monkeypatch)
    uv = shutil.which("uv")
    assert uv
    monkeypatch.setenv("DARTSNUT_UV_BIN", uv)
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("DARTSNUT_CONTROLLER_MODE", "off")
    monkeypatch.setattr(app_env, "FAST_BACKOFF_SECONDS", ())
    monkeypatch.setattr(gl, "subprocess_launch_kwargs", lambda: {"start_new_session": True})
    app = _download_game(tmp_path) if installed == "new" else _legacy_install(tmp_path, uv)
    if installed == "engine-0.4.0":
        (app / "main.py").write_bytes((app_env.DEFAULTS_DIR / "scratch_main.py").read_bytes())
        manifest = (app_env.DEFAULTS_DIR / "scratch_pyproject.toml").read_text()
        manifest = manifest.replace("pydartsnut-scratch==0.4.1", "pydartsnut-scratch==0.4.0")
        (app / "pyproject.toml").write_text(manifest)
        stamp = hashlib.sha256(f"{manifest}\n---\ngame\n---\n1.0".encode()).hexdigest()
        (app / ".venv" / ".dartsnut_stamp").write_text(f"v2:{stamp}")
    project = next(app.glob("*.SB3"))
    original = project.read_bytes()
    sidecar = (app / ".dartsnut_backend.json").read_bytes()
    inputs = shared_memory.SharedMemory(create=True, size=64)
    display = shared_memory.SharedMemory(create=True, size=1 + 128 * 160 * 3)

    def game_shm(name, *, create=False, size=0):
        assert name == "game_shm"
        if not create:
            raise FileNotFoundError(name)
        assert size == len(display.buf[:size]) == 1 + 128 * 160 * 3
        return display

    monkeypatch.setattr(gl, "shared_memory", SimpleNamespace(SharedMemory=game_shm))

    def visible(pixel):
        assert ctx.game is not None, "picker did not enter the game"
        assert ctx.game["process"].poll() is None, "Scratch engine exited without a frame"
        InGameState().update(ctx)
        return frames and frames[-1].getpixel(pixel) == (255, 0, 0)

    try:
        inputs.buf[1:49] = b"\xff" * 48
        if installed == "new":
            statuses = []
            ctx.set_game_status = lambda *status: statuses.append(status)
            monkeypatch.setenv("UV_NO_INDEX", "1")
            monkeypatch.setenv("UV_FIND_LINKS", str(tmp_path))
            GameSelectState().handle_input(ctx, {"btn_a": True})
            _wait_for(lambda: ("sb3game", "error") in statuses)
            monkeypatch.delenv("UV_NO_INDEX")
        monkeypatch.setenv("UV_FIND_LINKS", str(scratch_wheel))
        GameSelectState().handle_input(ctx, {"btn_a": True})
        _wait_for(lambda: ctx.game_environment_ready == "sb3game")
        assert tomllib.loads((app / "pyproject.toml").read_text())["project"]["dependencies"] == [
            "pydartsnut-scratch==0.4.1"
        ]
        _map_child_shared_memory(app / ".venv" / "bin" / "python", {
            "game_shm": display.name, "pdoshm": inputs.name,
        })
        monkeypatch.setenv("DARTSNUT_UV_BIN", str(tmp_path / "absent-uv"))
        # Consume the reset result on the display thread, without another picker input.
        class OneFrame:
            ticks = iter((True, False))

            @property
            def running(self):
                return next(self.ticks, False)

        ctx.pages = None
        ctx.locate_device_intv = 0
        ctx.trigger_dim_check = False
        ctx.current_state = GameSelectState()
        ctx.transition_to = lambda state: setattr(ctx, "current_state", state)
        ctx.set_game_status = lambda *_: None

        def finish_frame(_):
            return {}

        finish_frame.old_buttons = {}
        run_main_loop(
            dim_rt=DimWindowRuntime(last_dim_check_time=time.time()), dartsnut=OneFrame(), ctx=ctx,
            assets=SimpleNamespace(get_current_loading_frame=lambda: None),
            get_device_info=dict, parse_hhmm=lambda _: None,
            update_brightness_transition=lambda: None, start_brightness_transition=lambda _: None,
            init_widgets=lambda _: None, reload_pages_from_conf=lambda _: None,
            term_game_process=gl.term_game_process, start_game_process=gl.start_game_process,
            term_widget_processes=lambda _: None, get_buttons_pressed=finish_frame,
            in_game_state_cls=InGameState, get_remote_sync=lambda: None,
        )
        _wait_for(lambda: visible((64, 48)))
        assert not ctx.game["loading"] and frames[-1].size == (128, 160)
        inputs.buf[0] = 2  # physical B, not the legacy Scratch x key
        _wait_for(lambda: visible((96, 48)))
        assert project.read_bytes() == original
        assert (app / ".dartsnut_backend.json").read_bytes() == sidecar
        assert (store / "score").read_text() == "117"
    finally:
        if ctx.game:
            gl.term_game_process(ctx.game)
        else:
            display.close()
            display.unlink()
        inputs.close()
        inputs.unlink()


@pytest.mark.parametrize(("size", "center", "legacy"), [
    ((128, 160), (64, 48), False),
    ((64, 32), (32, 144), False),
    pytest.param((128, 160), (64, 48), True, id="legacy-node"),
])
def test_scratch_sideload_publishes_a_frame_and_stops(tmp_path, monkeypatch, size, center, legacy, scratch_wheel):
    uv = shutil.which("uv")
    assert uv
    monkeypatch.setenv("DARTSNUT_UV_BIN", uv)
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_FIND_LINKS", str(scratch_wheel))
    monkeypatch.setenv("DARTSNUT_CONTROLLER_MODE", "off")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr("runtime.sideload_session.subprocess_launch_kwargs", lambda: {"start_new_session": True})
    inputs = shared_memory.SharedMemory(create=True, size=64)
    inputs.buf[1:49] = b"\xff" * 48

    def prepare_environment(path, app_type):
        if not app_env.ensure_sideload_app_venv(path, app_type):
            return False
        _map_child_shared_memory(Path(path) / ".venv" / "bin" / "python", {"pdoshm": inputs.name})
        return True

    launches = []

    def launch(command, *, cwd, **kwargs):
        launches.append((command, cwd))
        return subprocess.Popen(command, cwd=cwd, **kwargs)

    sid = uuid4().hex[:8]
    callbacks = []
    manager = SideloadSessionManager(
        apps_dir=str(tmp_path / "apps"), ensure_venv=prepare_environment, popen=launch,
        suspend_production=lambda: callbacks.append("suspend"),
        restore_production=lambda: callbacks.append("restore"), start_watchdog=False,
    )
    display = SimpleNamespace(update_frame_buffer=lambda image: setattr(display, "frame", image))
    manager.upload_file(sid, "scratch", "Preview.sb3", _project(tmp_path / "test.sb3").read_bytes())
    app = tmp_path / "apps" / ".sideload" / sid / "scratch"
    if legacy:
        (app / ".venv").mkdir()
        manager.upload_file(sid, "scratch", "main.py", b'import os\nos.execvp("node", ["node", "runner.js"])\n')
        manager.upload_file(sid, "scratch", "pyproject.toml", LEGACY_MANIFEST.encode())
    else:
        manager.upload_file(sid, "scratch", ".venv/foreign", b"not the prepared environment")
        manager.upload_file(sid, "scratch", "main.py", b"raise AssertionError('uploader launcher ran')")
    manager.upload_file(sid, "scratch", "uv.lock", b"invalid lock")
    (tmp_path / "sitecustomize.py").write_text("raise SystemExit('untrusted Python path loaded')")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    started = False
    try:
        params = {"unused": "x" * (256 * 1024)}
        with pytest.raises(SideloadError, match="unsupported sideload size"):
            manager.start(session_id=sid, app_id="scratch", size=[8, 8])
        assert sorted(path.name for path in (app / ".venv").iterdir()) == ([] if legacy else ["foreign"])
        assert (app / "uv.lock").read_bytes() == b"invalid lock"
        assert manager.start(session_id=sid, app_id="scratch", size=list(size), params=params)["size"] == list(size)
        started = True
        python = app / ".venv" / "bin" / "python"
        [(command, cwd)] = launches
        assert Path(cwd) == app
        assert command[:5] == [str(python), "-I", "main.py", "--sb3", str(app / "Preview.sb3")]
        assert command[9:] == (["--game"] if size == (128, 160) else ["--widget-size", "64", "32"])
        assert tomllib.loads((app / "pyproject.toml").read_text())["project"]["dependencies"] == [
            "pydartsnut-scratch==0.4.1"
        ]
        assert subprocess.check_output([
            python, "-I", "-c",
            "import miniaudio; from importlib.metadata import version; print(version('pydartsnut-scratch'))",
        ], text=True).strip() == "0.4.1"

        def frame_ready():
            manager.render(display)
            return display.frame.getpixel(center) == (255, 0, 0)

        _wait_for(frame_ready)
        if size == (64, 32):
            assert display.frame.getpixel((10, 144)) == (0, 0, 0)
            assert display.frame.getpixel((64, 111)) == (0, 0, 0)
        else:
            assert display.frame.getpixel((96, 111)) == (207, 66, 56)

        assert not (app / ".venv" / "foreign").exists()
        lock = (app / "uv.lock").read_bytes()
        launcher = (app / "main.py").read_bytes()
        with pytest.raises(SideloadError, match="active sideload session"):
            manager.upload_file(sid, "scratch", "main.py", b"invalid launcher")
        assert (app / "main.py").read_bytes() == launcher
        with pytest.raises(SideloadError, match="unsupported sideload size"):
            manager.start(session_id=sid, app_id="scratch", size=[8, 8])
        assert manager.update_params(sid, params)["message"] == "Success"
        assert manager.render(display) is not None and display.frame.getpixel(center) == (255, 0, 0)

        monkeypatch.setenv("DARTSNUT_UV_BIN", str(tmp_path / "absent-uv"))
        replacement = "other-preview"
        manager.upload_file(replacement, "scratch", "Preview.sb3", (app / "Preview.sb3").read_bytes())
        with pytest.raises(SideloadError, match="failed to prepare app environment"):
            manager.start(session_id=replacement, app_id="scratch", size=list(size))
        assert manager.logs(sid)["running"]
        assert manager.start(session_id=sid, app_id="scratch", size=list(size))["message"] == "Success"
        _wait_for(frame_ready)
        assert (app / "uv.lock").read_bytes() == lock
    finally:
        try:
            if started:
                manager.stop(sid)
                _wait_for(lambda: callbacks == ["suspend", "restore"])
        finally:
            inputs.close()
            inputs.unlink()
    assert manager.render(display) is None
    assert not (tmp_path / "apps" / ".sideload" / sid).exists()
