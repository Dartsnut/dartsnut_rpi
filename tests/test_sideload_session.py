import io
import json
import threading
import time

import pytest
from PIL import Image

from runtime.sideload_session import (
    HEARTBEAT_EXPIRY_SECONDS,
    SideloadError,
    SideloadSessionManager,
)


class FakeShm:
    def __init__(self, factory, name, size):
        self.factory = factory
        self.name = name
        self.buf = bytearray(size)
        self.closed = False

    def close(self):
        self.closed = True

    def unlink(self):
        self.factory.items.pop(self.name, None)


class FakeShmFactory:
    def __init__(self):
        self.items = {}

    def __call__(self, *, name, create=False, size=0):
        if create:
            if name in self.items:
                raise FileExistsError(name)
            value = FakeShm(self, name, size)
            self.items[name] = value
            return value
        if name not in self.items:
            raise FileNotFoundError(name)
        return self.items[name]


class FakeProcess:
    def __init__(self):
        self.pid = 4242
        self.stdout = io.StringIO("hello from app\n")
        self.stderr = io.StringIO("warning from app\n")
        self._done = threading.Event()
        self._exit_code = None

    def poll(self):
        return self._exit_code

    def wait(self, timeout=None):
        if timeout is None:
            self._done.wait()
        elif not self._done.wait(timeout):
            raise TimeoutError()
        return self._exit_code

    def exit(self, code=-9):
        self._exit_code = code
        self._done.set()


class FakeDisplay:
    def __init__(self):
        self.frame = None

    def update_frame_buffer(self, frame):
        self.frame = frame.copy()


def _manager(tmp_path, monkeypatch, *, monotonic=lambda: 0.0, events=None):
    app = tmp_path / "apps" / ".sideload" / "session-1" / "demo"
    app.mkdir(parents=True)
    (app / "main.py").write_text("pass\n", encoding="utf-8")
    (app / "conf.json").write_text(json.dumps({"size": [64, 32]}), encoding="utf-8")
    (app / ".venv" / "bin").mkdir(parents=True)
    process = FakeProcess()
    factory = FakeShmFactory()
    callbacks = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "runtime.sideload_session.terminate_process_group",
        lambda _pid: process.exit(),
    )
    manager = SideloadSessionManager(
        apps_dir=str(tmp_path / "apps"),
        monotonic=monotonic,
        shm_factory=factory,
        popen=lambda *_a, **_k: process,
        ensure_venv=lambda _app_path, _app_type: True,
        suspend_production=lambda: callbacks.append("suspend"),
        restore_production=lambda: callbacks.append("restore"),
        start_watchdog=False,
    )
    manager.start(
        session_id="session-1",
        app_id="demo",
        emit=(events.append if events is not None else None),
    )
    return manager, process, factory, callbacks


def test_64x32_renders_only_on_bottom_black_canvas(tmp_path, monkeypatch):
    events = []
    manager, process, factory, callbacks = _manager(tmp_path, monkeypatch, events=events)
    shm = next(iter(factory.items.values()))
    shm.buf[1:] = Image.new("RGB", (64, 32), "red").tobytes()
    shm.buf[0] = 0
    display = FakeDisplay()

    frame = manager.render(display)

    image = Image.frombytes("RGB", (128, 160), frame)
    assert image.getpixel((0, 0)) == (0, 0, 0)
    assert image.getpixel((63, 127)) == (0, 0, 0)
    assert image.getpixel((0, 128)) == (255, 0, 0)
    assert image.getpixel((63, 159)) == (255, 0, 0)
    assert image.getpixel((64, 159)) == (0, 0, 0)
    assert callbacks == ["suspend"]
    assert any(event["action"] == "sideload_frame" for event in events)
    raw = manager.frame("session-1", raw=True)
    assert raw["scope"] == "raw"
    assert (raw["width"], raw["height"]) == (64, 32)

    manager.stop("session-1")
    assert callbacks == ["suspend", "restore"]
    assert not factory.items


def test_heartbeat_expiry_restores_production_and_retains_logs(tmp_path, monkeypatch):
    clock = [0.0]
    events = []
    manager, _process, _factory, callbacks = _manager(
        tmp_path, monkeypatch, monotonic=lambda: clock[0], events=events
    )
    for _ in range(100):
        if len(manager.logs("session-1")["logs"]) >= 2:
            break
        time.sleep(0.001)

    clock[0] = HEARTBEAT_EXPIRY_SECONDS
    assert manager.check_expiry() is True
    assert manager.is_active() is False
    assert callbacks == ["suspend", "restore"]
    retained = manager.logs("session-1")
    assert {entry["stream"] for entry in retained["logs"]} == {"stdout", "stderr"}
    assert any(
        event.get("action") == "sideload_exit"
        and event.get("reason") == "heartbeat_expired"
        for event in events
    )


def test_upload_is_local_and_does_not_touch_production_config(tmp_path):
    apps = tmp_path / "apps"
    apps.mkdir()
    root_conf = apps / "conf.json"
    original = b'{"pages":[{"uuid":"prod"}]}'
    root_conf.write_bytes(original)
    production_app = apps / "demo"
    production_app.mkdir()
    (production_app / "main.py").write_bytes(b"print('production')\n")
    manager = SideloadSessionManager(apps_dir=str(apps), start_watchdog=False)

    result = manager.upload_file("session-1", "demo", "nested/main.py", b"print('ok')\n")

    assert result["message"] == "Success"
    assert (
        apps / ".sideload" / "session-1" / "demo" / "nested" / "main.py"
    ).read_bytes() == b"print('ok')\n"
    assert (production_app / "main.py").read_bytes() == b"print('production')\n"
    assert root_conf.read_bytes() == original


def test_rejects_unsupported_size_without_suspending_production(tmp_path, monkeypatch):
    app = tmp_path / "apps" / ".sideload" / "session-1" / "demo"
    app.mkdir(parents=True)
    (app / "main.py").write_text("pass\n", encoding="utf-8")
    calls = []
    manager = SideloadSessionManager(
        apps_dir=str(tmp_path / "apps"),
        suspend_production=lambda: calls.append("suspend"),
        start_watchdog=False,
    )

    try:
        manager.start(session_id="session-1", app_id="demo", size=[32, 32])
    except SideloadError as exc:
        assert "unsupported sideload size" in str(exc)
    else:
        raise AssertionError("unsupported size accepted")
    assert calls == []


def test_rejects_stale_session_id(tmp_path, monkeypatch):
    manager, _process, _factory, _callbacks = _manager(tmp_path, monkeypatch)
    try:
        manager.heartbeat("other-session")
    except SideloadError as exc:
        assert "stale" in str(exc)
    else:
        raise AssertionError("stale session accepted")
    manager.stop("session-1")


def test_update_params_keeps_staged_files_and_active_session(tmp_path, monkeypatch):
    app = tmp_path / "apps" / ".sideload" / "session-1" / "demo"
    app.mkdir(parents=True)
    main_path = app / "main.py"
    main_path.write_text("pass\n", encoding="utf-8")
    (app / ".venv" / "bin").mkdir(parents=True)
    processes = [FakeProcess(), FakeProcess()]
    commands = []
    factory = FakeShmFactory()
    callbacks = []

    def popen(command, **_kwargs):
        commands.append(command)
        return processes[len(commands) - 1]

    def terminate(pid):
        for process in processes:
            if process.pid == pid and process.poll() is None:
                process.exit()
                return

    processes[1].pid = 4243
    monkeypatch.setattr("runtime.sideload_session.terminate_process_group", terminate)
    manager = SideloadSessionManager(
        apps_dir=str(tmp_path / "apps"),
        shm_factory=factory,
        popen=popen,
        ensure_venv=lambda _app_path, _app_type: True,
        suspend_production=lambda: callbacks.append("suspend"),
        restore_production=lambda: callbacks.append("restore"),
        start_watchdog=False,
    )
    manager.start(session_id="session-1", app_id="demo", size=[64, 32])

    result = manager.update_params("session-1", {"label": "updated"})

    assert result["message"] == "Success"
    assert main_path.is_file()
    assert manager.is_active() is True
    assert manager.logs("session-1")["running"] is True
    assert callbacks == ["suspend"]
    assert json.loads(commands[1][commands[1].index("--params") + 1]) == {
        "label": "updated"
    }

    manager.stop("session-1")
    assert callbacks == ["suspend", "restore"]
    assert not factory.items


def test_start_replacing_an_active_session_keeps_its_payload(tmp_path, monkeypatch):
    """Restarting a session must not require re-uploading the program.

    _start_locked stops the previous session before checking the venv. Teardown
    used to delete apps/.sideload/<sid>/ along with the runtime state, so the
    start that followed validated a directory it had just removed and failed with
    "failed to prepare app environment" -- which is what happened on hardware
    every time a running session was replaced.
    """
    manager, first_process, _factory, _callbacks = _manager(tmp_path, monkeypatch)

    # Each launch needs a live process: the shared helper hands every popen the
    # same already-exited fake, which would make the replacement session look
    # dead the moment it starts.
    fresh = FakeProcess()
    fresh.pid = 4243
    manager._popen = lambda *_a, **_k: fresh
    monkeypatch.setattr(
        "runtime.sideload_session.terminate_process_group",
        lambda pid: first_process.exit() if pid == first_process.pid else None,
    )

    app = tmp_path / "apps" / ".sideload" / "session-1" / "demo"
    assert (app / "main.py").is_file()

    # Start again under the same session id, exactly as a client restart does.
    result = manager.start(session_id="session-1", app_id="demo", size=[64, 32])

    assert result["message"] == "Success"
    assert (app / "main.py").is_file(), "payload survived the replacement start"
    assert manager.is_active() is True

    manager.stop("session-1")
    # A finished session does not leave its staged program behind.
    assert not app.exists()


def test_start_after_a_plain_stop_requires_a_new_upload(tmp_path, monkeypatch):
    """stop() is a session end, not a pause: the payload goes with it."""
    manager, _process, _factory, _callbacks = _manager(tmp_path, monkeypatch)
    app = tmp_path / "apps" / ".sideload" / "session-1" / "demo"
    manager.stop("session-1")

    assert not app.exists()
    try:
        manager.start(session_id="session-1", app_id="demo", size=[64, 32])
    except SideloadError as exc:
        assert "upload" in str(exc) or "not found" in str(exc)
    else:
        raise AssertionError("start accepted a session whose payload was removed")


def test_replacement_start_survives_the_old_process_exit_observer(tmp_path, monkeypatch):
    """The old session's exit watcher must not delete the replacement's payload.

    Terminating the previous process wakes its _watch_process thread, which calls
    _finish() with no keep_payload flag. On hardware that thread removed the staged
    files after the replacement start had already validated them, so the game died
    with "Could not open the default X display" -- its directory was gone. The
    session is flagged before the kill so the observer preserves the files.
    """
    manager, first, _factory, _callbacks = _manager(tmp_path, monkeypatch)

    fresh = FakeProcess()
    fresh.pid = 4243
    manager._popen = lambda *_a, **_k: fresh
    monkeypatch.setattr(
        "runtime.sideload_session.terminate_process_group",
        lambda pid: first.exit() if pid == first.pid else None,
    )

    app = tmp_path / "apps" / ".sideload" / "session-1" / "demo"

    # Simulate the observer winning the race: run _finish on the old session the
    # way _watch_process would, after the flag has been set.
    previous = manager._active
    previous.keep_payload = True
    manager._finish(previous, reason="process_exited", exit_code=-9)

    assert app.is_dir(), "observer deleted the payload the replacement needs"

    result = manager.start(session_id="session-1", app_id="demo", size=[64, 32])
    assert result["message"] == "Success"
    assert (app / "main.py").is_file()
    manager.stop("session-1")


def test_a_scratch_payload_is_refused_while_the_runtime_is_not_ready(tmp_path, monkeypatch):
    """The sideload path is not a way around the runtime launch gate.

    A Scratch payload runs on the shared Node runtime, so a sideload start used
    to launch one against a missing or half-installed runtime and fail deep
    inside Node with "Could not locate the bindings file". The regular game path
    already refuses this; the sideload path must too.
    """
    import zipfile

    from runtime import sideload_session, scratch_runtime

    app = tmp_path / "apps" / ".sideload" / "session-1" / "demo"
    app.mkdir(parents=True)
    # A payload the firmware recognises as Scratch: one .sb3 with project.json.
    with zipfile.ZipFile(app / "game.sb3", "w") as archive:
        archive.writestr("project.json", json.dumps({"targets": [{"isStage": True}]}))

    started: list[str] = []
    monkeypatch.setattr(
        "runtime.sideload_session.terminate_process_group", lambda _pid: None
    )

    def _popen(*_a, **_k):
        started.append("popen")
        return FakeProcess()

    monkeypatch.setattr(scratch_runtime, "is_installed", lambda: False)
    monkeypatch.setattr(scratch_runtime, "node_abi", lambda: "115")
    installs: list[str] = []
    monkeypatch.setattr(
        scratch_runtime, "start_install_async", lambda **kwargs: installs.append("install") or True
    )
    manager = SideloadSessionManager(
        apps_dir=str(tmp_path / "apps"),
        popen=_popen,
        ensure_venv=lambda _app_path, _app_type: True,
        start_watchdog=False,
    )

    with pytest.raises(SideloadError) as excinfo:
        manager.start(session_id="session-1", app_id="demo")

    assert "not ready" in str(excinfo.value)
    assert started == [], "the runner must not be launched"
    # The phone user has no display to wait on, so the session fails fast and the
    # install runs meanwhile for the retry.
    assert installs == ["install"]


def test_a_device_without_node_does_not_start_a_sideload_install(tmp_path, monkeypatch):
    import zipfile

    from runtime import sideload_session, scratch_runtime

    app = tmp_path / "apps" / ".sideload" / "session-1" / "demo"
    app.mkdir(parents=True)
    with zipfile.ZipFile(app / "game.sb3", "w") as archive:
        archive.writestr("project.json", json.dumps({"targets": [{"isStage": True}]}))

    monkeypatch.setattr(scratch_runtime, "is_installed", lambda: False)
    monkeypatch.setattr(scratch_runtime, "node_abi", lambda: "")
    installs: list[str] = []
    monkeypatch.setattr(
        scratch_runtime, "start_install_async", lambda **kwargs: installs.append("install") or True
    )
    manager = SideloadSessionManager(
        apps_dir=str(tmp_path / "apps"),
        popen=lambda *_a, **_k: FakeProcess(),
        ensure_venv=lambda _app_path, _app_type: True,
        start_watchdog=False,
    )

    with pytest.raises(SideloadError):
        manager.start(session_id="session-1", app_id="demo")

    assert installs == [], "no Node means the install cannot succeed"
