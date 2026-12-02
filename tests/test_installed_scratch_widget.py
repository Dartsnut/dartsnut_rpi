"""Install a Scratch project and observe its frames through the widget page."""

import hashlib
import json
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from multiprocessing import shared_memory
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image

import widget_lifecycle as wl
from core import app_env
from core.app_metadata import write_app_metadata
from runtime.display_loop import update_widget_page_framebuffer
from states.widget import WidgetState


def _project(path):
    def block(opcode, **fields):
        return {"opcode": opcode, **fields}

    targets = [
        {"isStage": True, "name": "Stage", "variables": {"cfg": ["dart_x", -96]},
         "costumes": [{"name": "edges", "md5ext": "edges.svg"}]},
        {"name": "Marker", "visible": False,
         "costumes": [{"name": "marker", "md5ext": "marker.svg",
                       "rotationCenterX": 32, "rotationCenterY": 32}],
         "blocks": {
             "flag": block("event_whenflagclicked", topLevel=True, next="start"),
             "start": block("motion_setx", next="show", inputs={"X": [1, [12, "dart_x", "cfg"]]}),
             "show": block("looks_show", next="pause"),
             "pause": block("control_wait", next="move", inputs={"DURATION": [1, [4, "0.2"]]}),
             "move": block("motion_setx", inputs={"X": [1, [4, "96"]]}),
             "key": block("event_whenkeypressed", topLevel=True, next="hide",
                          fields={"KEY_OPTION": ["space", None]}),
             "dart": block("event_whenbroadcastreceived", topLevel=True, next="hide",
                           fields={"BROADCAST_OPTION": ["dart", "dart"]}),
             "hide": block("looks_hide"),
         }},
    ]
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("project.json", json.dumps({"targets": targets}))
        archive.writestr("edges.svg", '''<svg xmlns="http://www.w3.org/2000/svg" width="480" height="360" viewBox="0 0 480 360">
            <rect width="480" height="360" fill="#26384a"/>
            <rect width="480" height="24" fill="#00ff00"/>
            <rect y="336" width="480" height="24" fill="#ffff00"/>
            <rect width="24" height="360" fill="#ff0000"/>
            <rect x="456" width="24" height="360" fill="#0000ff"/>
        </svg>''')
        archive.writestr("marker.svg", '''<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">
            <rect width="64" height="64" fill="white"/>
        </svg>''')


def _tarball(tmp_path):
    project = tmp_path / "Widget Edges.sb3"
    _project(project)
    path = tmp_path / "widget.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        archive.add(project, arcname=project.name)
    return path


def _ordinary_widget(root):
    app = root / "apps" / "neighbor"
    python = app / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    (python.parent.parent / ".dartsnut_stamp").write_text("a" * 64)
    write_app_metadata("neighbor", {"id": "neighbor", "type": "widget"})
    (app / "main.py").write_text('''import argparse, json, os, sys, time
from multiprocessing import resource_tracker, shared_memory
from pathlib import Path

parser = argparse.ArgumentParser()
for option in ("--shm", "--params", "--data-store"):
    parser.add_argument(option, required=True)
args = parser.parse_args()
if sys.version_info >= (3, 13):
    shm = shared_memory.SharedMemory(name=args.shm, track=False)
else:
    shm = shared_memory.SharedMemory(name=args.shm)
    resource_tracker.unregister(shm._name, "shared_memory")
color = json.loads(args.params)["color"]
assert Path(args.data_store).name == "neighbor"
frame = bytes(color) * (int(os.environ["TEST_NEIGHBOR_WIDTH"]) * 32)
while True:
    if shm.buf[0] == 1:
        shm.buf[1:1 + len(frame)] = frame
        shm.buf[0] = 0
    time.sleep(0.01)
''')


def _page(widgets):
    # Keep names short enough for the Darwin POSIX SHM limit and unique per run.
    return {"uuid": uuid4().hex[:12], "duration": "60", "widgets": widgets}


def _next_frame(ctx, entries):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if all(entry.get("shm") is not None and entry["shm"].buf[0] == 0 for entry in entries):
            update_widget_page_framebuffer(ctx.pages[ctx.page_index], ctx.assets)
            WidgetState().update(ctx)
            return ctx.display.frame
        for entry in entries:
            process = entry.get("process")
            if process is not None:
                assert process.poll() is None, f"{entry['widget']['id']} exited without a frame"
        if any(entry.get("process") is None for entry in entries):
            WidgetState().update(ctx)
        time.sleep(0.005)
    pytest.fail("widget page did not publish a frame")


@pytest.mark.parametrize("size, stage, markers", [
    ((64, 32), (11, 0, 53, 32), (23, 40)),
    ((128, 128), (0, 16, 128, 112), (38, 89)),
])
def test_prepared_scratch_widget_animates_in_its_page_rectangle(tmp_path, monkeypatch, size, stage, markers, scratch_wheel):
    monkeypatch.chdir(tmp_path)
    uv = shutil.which("uv")
    assert uv
    monkeypatch.setenv("DARTSNUT_UV_BIN", uv)
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_FIND_LINKS", str(scratch_wheel))
    monkeypatch.setattr(app_env, "FAST_BACKOFF_SECONDS", ())
    monkeypatch.setattr(wl, "subprocess_launch_kwargs", lambda: {"start_new_session": True})
    monkeypatch.setattr(wl, "check_and_update_widget_version", lambda _: (False, None))
    store = tmp_path / "saved" / "scratch"
    store.mkdir(parents=True)
    (store / "saved.txt").write_text("keep me")
    monkeypatch.setattr(wl, "get_user_data_store_path", lambda app_id: str(store.parent / app_id))

    archive = _tarball(tmp_path)
    digest = hashlib.md5(archive.read_bytes()).hexdigest()
    run = subprocess.run

    def download(command, **kwargs):
        if command[0] == "wget":
            shutil.copyfile(archive, command[3])
            return subprocess.CompletedProcess(command, 0)
        if command[0] == "md5sum":
            return subprocess.CompletedProcess(command, 0, stdout=digest)
        return run(command, **kwargs)

    monkeypatch.setattr(wl.subprocess, "run", download)
    assert wl.download_app("scratch", "https://example.invalid/widget.tar.gz", digest,
                           {"widget_id": "scratch", "version": "7"})
    app = tmp_path / "apps" / "scratch"
    assert not (app / ".venv").exists(), "a cold widget should be prepared on page launch"
    project = next(app.glob("*.sb3"))
    original = project.read_bytes()
    sidecar_path = app / ".dartsnut_backend.json"
    sidecar = sidecar_path.read_bytes()
    failure, setup_done = threading.Event(), threading.Event()
    monkeypatch.setattr(wl, "show_snackbar", lambda *_, error=False, **__: failure.set() if error else None)
    monkeypatch.setattr(wl, "dismiss_snackbar", lambda _: setup_done.set())
    monkeypatch.setattr(wl, "_widget_environment_reset_attempts", {})
    monkeypatch.setattr(wl, "_widget_environment_reset_last_attempt", {})
    monkeypatch.setattr(wl, "_widget_environment_reset_reported", set())
    prep = _page([{"id": "scratch", "position": [0, 0, 63, 31], "fields": {}}])
    if size == (128, 128):
        # An older firmware stamped the empty dependency manifest as ready.
        (app / "pyproject.toml").write_text('[project]\nname="legacy-widget"\nversion="0.0.0"\n')
        (app / "main.py").write_text('raise AssertionError("legacy launcher started")')
        subprocess.run([uv, "venv", str(app / ".venv")], cwd=tmp_path, check=True)
        (app / ".venv" / ".dartsnut_stamp").write_text("b" * 64)
        assert not app_env.app_venv_ready("scratch")
        invalid = json.loads(sidecar)
        invalid["id"] = "another-widget"
        sidecar_path.write_text(json.dumps(invalid))
        denied = wl.start_page_process(prep)
        try:
            assert denied["widgets"][0]["process"] is None
            assert (app / "main.py").read_text() == 'raise AssertionError("legacy launcher started")'
        finally:
            wl.term_widget_processes([denied])
            sidecar_path.write_bytes(sidecar)
    with monkeypatch.context() as offline:
        offline.setenv("UV_NO_INDEX", "1")
        offline.setenv("UV_FIND_LINKS", str(tmp_path))
        cold = wl.start_page_process(prep)
        assert not setup_done.is_set()
        assert not wl._widget_environment_reset_attempts, "building an inactive page must not set up Scratch"
        wl.restart_widget_process(cold["widgets"][0], cold, 0)
        assert failure.wait(3), "offline setup failure was not reported"
        assert cold["widgets"][0]["process"] is None
        assert not app_env.app_venv_setup_failed("scratch"), "reset failure must not force a new download"
    # Let the next page visit retry without waiting out the throttle window.
    wl._widget_environment_reset_last_attempt.clear()
    setup_done.clear()
    wl.restart_widget_process(cold["widgets"][0], cold, 0)
    assert setup_done.wait(3), "Scratch environment reset did not complete"
    assert app_env.app_venv_ready("scratch")
    site_packages = subprocess.check_output([
        app / ".venv" / "bin" / "python", "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))",
    ], text=True).strip()
    # Route the SDK's fixed input name to a private name. It does not exist at launch.
    input_name = f"wi_{uuid4().hex[:12]}"
    (Path(site_packages) / "test_input.pth").write_text(
        "import multiprocessing.shared_memory as shm; attach = shm.SharedMemory; "
        f"shm.SharedMemory = lambda name, *args, _attach=attach, **kwargs: "
        f"_attach({input_name!r} if name == 'pdoshm' else name, *args, **kwargs)\n"
    )
    monkeypatch.setenv("DARTSNUT_UV_BIN", str(tmp_path / "missing-uv"))

    width, height = size
    y = 128 if height == 32 else 0
    neighbor_x = 64 if width == 64 else 0
    neighbor_width = 128 - neighbor_x
    neighbor_box = (neighbor_x, 128, 128, 160)
    color = (3, 100, 170)
    monkeypatch.setenv("TEST_NEIGHBOR_WIDTH", str(neighbor_width))
    _ordinary_widget(tmp_path)
    ctx = SimpleNamespace(
        pages=[], page_index=0, last_page_index=-1, page_freeze=False,
        page_tick=time.time(), next_page_prepared_index=-1, wifi_connected=True,
        assets=SimpleNamespace(get_current_loading_frame=lambda: Image.new("RGB", (64, 32)),
                               get_current_loading_frame_big=lambda: Image.new("RGB", (128, 64))),
        display=SimpleNamespace(),
    )
    ctx.display.update_frame_buffer = lambda frame: setattr(ctx.display, "frame", frame)
    neighbor = {"id": "neighbor", "position": [neighbor_x, 128, 127, 159], "fields": {"color": color}}
    widget_state = WidgetState()
    frame_size = 1 + width * height * 3
    scratch_page = _page([
        {"id": "scratch", "position": [0, y, width - 1, y + height - 1],
         "fields": {"dart_x": 0, "ignored": "x" * (256 * 1024)}},
        neighbor,
    ])
    scratch_name = f"widget_{scratch_page['uuid']}_0_shm"

    def host_segment(name, *, create=False, size=0):
        if create and name == scratch_name:
            assert size == frame_size
        segment = shared_memory.SharedMemory(name=name, create=create, size=size)
        if create and name == scratch_name:
            segment.buf[frame_size:] = b"\x77" * (segment.size - frame_size)
        return segment

    monkeypatch.setattr(wl, "shared_memory", SimpleNamespace(SharedMemory=host_segment))
    try:
        ctx.pages.append(wl.start_page_process(scratch_page))
        ctx.pages.append(wl.start_page_process(_page([neighbor])))
        widget_state.update(ctx)
        scratch, ordinary = ctx.pages[0]["widgets"]
        left, top, right, bottom = stage
        cx, cy = (left + right) // 2, y + (top + bottom) // 2
        first = _next_frame(ctx, [scratch, ordinary])
        assert bytes(scratch["shm"].buf[frame_size:]) == b"\x77" * (scratch["shm"].size - frame_size)
        assert first.crop((0, y, width, y + height)).getbbox() == stage
        assert first.getpixel((left, cy)) == (255, 0, 0)
        assert first.getpixel((right - 1, cy)) == (0, 0, 255)
        assert first.getpixel((cx, y + top)) == (0, 255, 0)
        assert first.getpixel((cx, y + bottom - 1)) == (255, 255, 0)
        assert first.getpixel((markers[0], cy)) == (255, 255, 255)
        assert first.getpixel((cx, cy)) == (38, 56, 74)
        # Remote field changes leave the running Scratch animation intact.
        ctx.state_str = "widget"
        updated_page = dict(scratch_page, widgets=[
            dict(scratch_page["widgets"][0], fields={"dart_x": 200}), neighbor,
        ])
        process = scratch["process"]
        assert wl.try_soft_apply_remote_supabase_pages(ctx, [
            updated_page, dict(ctx.pages[1], widgets=[neighbor]),
        ])
        assert scratch["process"] is process
        expected_neighbor = Image.new("RGB", (neighbor_width, 32), color).tobytes()
        for _ in range(12):
            last = _next_frame(ctx, [scratch])
            assert last.crop(neighbor_box).tobytes() == expected_neighbor
            if last.getpixel((markers[1], cy)) == (255, 255, 255):
                break
        else:
            pytest.fail("green-flag animation did not move the marker")

        inputs = shared_memory.SharedMemory(name=input_name, create=True, size=64)
        try:
            inputs.buf[1:49] = b"\xff" * 48
            inputs.buf[0] = 1  # Button A
            inputs.buf[1:5] = (13162).to_bytes(2, "little") + (16152).to_bytes(2, "little")
            for _ in range(4):
                after_input = _next_frame(ctx, [scratch])
                assert after_input.tobytes() == last.tobytes()
            child = scratch["process"]
            child.terminate()
            assert child.wait(timeout=3) == 0
            # The host owns the segment, even after the writer exits.
            attachment = shared_memory.SharedMemory(name=scratch_name)
            attachment.close()
            widget_state.update(ctx)
            assert _next_frame(ctx, [scratch, ordinary]).tobytes() == first.tobytes()
            for _ in range(12):
                if _next_frame(ctx, [scratch]).tobytes() == last.tobytes():
                    break
            else:
                pytest.fail("restarted Scratch widget stopped animating with input present")
        finally:
            inputs.close()
            inputs.unlink()

        widget_state.handle_input(ctx, {"btn_right": True})
        widget_state.update(ctx)
        assert ctx.page_index == 1
        other = _next_frame(ctx, ctx.pages[1]["widgets"])
        assert other.getbbox() == neighbor_box
        assert other.crop(neighbor_box).tobytes() == expected_neighbor
        widget_state.handle_input(ctx, {"btn_left": True})
        widget_state.update(ctx)
        assert ctx.page_index == 0
        assert _next_frame(ctx, [scratch, ordinary]).tobytes() == last.tobytes()
        assert (store / "saved.txt").read_text() == "keep me"
        assert project.read_bytes() == original
        assert (app / ".dartsnut_backend.json").read_bytes() == sidecar
    finally:
        processes = [entry["process"] for page in ctx.pages for entry in page["widgets"] if entry["process"]]
        wl.term_widget_processes(ctx.pages)
        for process in processes:
            process.wait(timeout=3)
