"""Exercise the v1 sideload contract with the pinned engine and actual SDK I/O."""

import asyncio
import base64
import io
import json
import os
import struct
import subprocess
import time
import zipfile
from multiprocessing import shared_memory
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from core.app_env import ensure_sideload_app_venv
from runtime.sideload_session import SideloadSessionManager
from runtime.websocket_action_handlers_sideload import try_handle_sideload_actions


def project(colour):
    sprite = {
        "name": "Marker", "visible": False, "x": -12, "y": 5,
        "costumes": [{"md5ext": "dot.svg", "rotationCenterX": 3, "rotationCenterY": 3}],
        "blocks": {
            "flag": {"opcode": "event_whenflagclicked", "topLevel": True, "next": "show"},
            "show": {"opcode": "looks_show"},
            "key": {"opcode": "event_whenkeypressed", "topLevel": True, "next": "move-x",
                    "fields": {"KEY_OPTION": ["b", None]}},
            "move-x": {"opcode": "motion_setx", "inputs": {"X": [1, [4, "12"]]}},
            "dart": {"opcode": "event_whenbroadcastreceived", "topLevel": True, "next": "move-y",
                     "fields": {"BROADCAST_OPTION": ["dart", "dart"]}},
            "move-y": {"opcode": "motion_sety", "inputs": {"Y": [1, [4, "-9"]]}},
        },
    }
    stage = {"isStage": True, "name": "Stage", "broadcasts": {"dart": "dart"},
             "costumes": [{"md5ext": "stage.svg", "rotationCenterX": 64, "rotationCenterY": 80}]}
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("project.json", json.dumps({"targets": [stage, sprite]}))
        archive.writestr("stage.svg", '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="160">'
                         '<rect width="128" height="160" fill="#26384a"/></svg>')
        archive.writestr("dot.svg", '<svg xmlns="http://www.w3.org/2000/svg" width="6" height="6">'
                         f'<rect width="6" height="6" fill="{colour}"/></svg>')
    return output.getvalue()


def test_explicit_scratch_sideload_replaces_only_on_start(tmp_path, monkeypatch):
    wheelhouse = os.environ.get("DARTSNUT_TEST_PLATFORM_WHEELS")
    if not wheelhouse:
        pytest.skip("set DARTSNUT_TEST_PLATFORM_WHEELS to the offline platform dependency wheels")
    monkeypatch.setenv("UV_NO_INDEX", "1")
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_FIND_LINKS", wheelhouse)
    monkeypatch.setenv("DARTSNUT_CONTROLLER_MODE", "off")
    monkeypatch.setattr("runtime.sideload_session.subprocess_launch_kwargs", lambda: {"start_new_session": True})
    inputs = shared_memory.SharedMemory(create=True, size=64)
    inputs.buf[:49] = b"\x00" + b"\xff" * 48

    def prepare_environment(path, app_type):
        if not ensure_sideload_app_venv(path, app_type):
            return False
        python = Path(path) / ".venv" / "bin" / "python"
        site_packages = subprocess.check_output(
            [python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True,
        ).strip()
        # Alias the SDK's fixed input name to a private, real shared-memory segment.
        (Path(site_packages) / "test_input.pth").write_text(
            "import multiprocessing.shared_memory as shm; attach = shm.SharedMemory; "
            "shm.SharedMemory = lambda name, *args, _attach=attach, **kwargs: "
            f"_attach({inputs.name!r} if name == 'pdoshm' else name, *args, **kwargs)\n"
        )
        return True

    apps = tmp_path / "apps"
    apps.mkdir()
    config = apps / "conf.json"
    config.write_text('{"pages":[{"uuid":"production"}]}')
    transitions = []
    manager = SideloadSessionManager(
        apps_dir=str(apps), ensure_venv=prepare_environment, start_watchdog=False,
        suspend_production=lambda: transitions.append("suspend"),
        restore_production=lambda: transitions.append("restore"),
    )
    display = SimpleNamespace(update_frame_buffer=lambda image: setattr(display, "frame", image))
    endpoint = SimpleNamespace(sideload_manager=manager)
    events = []

    async def request(action, session_id, **params):
        async def receive(req_id, payload):
            (events if req_id is None else responses).append(payload)

        responses = []
        message = {"session_id": session_id, "app_id": "scratch", **params}
        assert await try_handle_sideload_actions(action=action, req_id=1, message=message,
                                                 endpoint_config=endpoint, send_response=receive)
        [result] = responses
        assert "error" not in result, result
        return result

    async def next_frame(session_id, matches=lambda _: True):
        deadline = time.monotonic() + 3
        events.clear()
        while time.monotonic() < deadline:
            manager.render(display)
            await asyncio.sleep(0.005)
            if any(event["action"] == "sideload_frame" and event["session_id"] == session_id for event in events):
                if matches(display.frame):
                    return display.frame
                events.clear()
        pytest.fail(f"{session_id} did not publish the expected frame: {manager.logs(session_id)}")

    async def exercise():
        original = project("red")
        revised = project("cyan")
        red, cyan = (255, 0, 0), (0, 255, 255)
        cases = [
            ([128, 160], [0, 0], (52, 75), (0, 0, 128, 160)),
            ([128, 128], [0, 0], (52, 59), (0, 0, 128, 128)),
            ([128, 64], [0, 0], (52, 27), (0, 0, 128, 64)),
            ([64, 32], [0, 128], (20, 139), (0, 128, 64, 160)),
        ]
        for index, (size, origin, marker, bounds) in enumerate(cases):
            session_id = f"preview-{index}"
            source, colour = (revised, cyan) if index else (original, red)
            await request("sideload_upload", session_id, relative_path="Preview.sb3",
                          file_data=base64.b64encode(source).decode("ascii"))
            if index:
                previous = f"preview-{index - 1}"
                assert manager.logs(previous)["running"]
                assert display.frame.getbbox() == cases[index - 1][3]
            reply = await request("sideload_start", session_id, size=size, params={})
            assert reply["size"] == size
            assert reply["position"] == origin
            frame = await next_frame(session_id, lambda image: image.getpixel(marker) == colour)
            assert frame.getbbox() == bounds
            raw = await request("sideload_frame", session_id, raw=True)
            assert [raw["width"], raw["height"]] == size
            assert (apps / ".sideload" / session_id / "scratch" / "Preview.sb3").read_bytes() == source
            assert transitions == ["suspend"]

            # Dart row 120 was formerly reserved for controls; B is a physical SDK button.
            struct.pack_into("<HH", inputs.buf, 1, 1800 + 40 * 299, 1800 + 120 * 299)
            inputs.buf[0] = 2
            if not index:
                await next_frame(session_id, lambda image: image.getpixel((76, 89)) == red)
            else:
                for _ in range(5):
                    assert (await next_frame(session_id)).tobytes() == frame.tobytes()
            inputs.buf[:49] = b"\x00" + b"\xff" * 48

        await request("sideload_stop", session_id)
        assert transitions == ["suspend", "restore"]
        assert manager.render(display) is None
        assert config.read_text() == '{"pages":[{"uuid":"production"}]}'
        assert not any((apps / ".sideload").iterdir())

    async def scenario():
        try:
            await exercise()
        finally:
            await asyncio.to_thread(manager.close)

    try:
        asyncio.run(scenario())
    finally:
        inputs.close()
        inputs.unlink()
