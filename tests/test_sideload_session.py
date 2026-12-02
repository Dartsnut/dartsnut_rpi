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


@pytest.mark.parametrize("expire", [False, True])
@pytest.mark.parametrize("same_session", [False, True])
def test_slow_replacement_setup_allows_active_preview_to_end(tmp_path, monkeypatch, expire, same_session):
    from concurrent.futures import ThreadPoolExecutor

    clock = [0.0]
    manager, process, factory, callbacks = _manager(tmp_path, monkeypatch, monotonic=lambda: clock[0])
    sid = "session-1" if same_session else "session-2"
    replacement = tmp_path / "apps" / ".sideload" / sid / "replacement" / "main.py"
    replacement.parent.mkdir(parents=True)
    replacement.write_text("pass\n")
    preparing, release = threading.Event(), threading.Event()

    def slow_setup(*_):
        preparing.set()
        release.wait()
        return same_session

    manager._ensure_venv = slow_setup
    with ThreadPoolExecutor(max_workers=2) as pool:
        replaced = pool.submit(manager.start, session_id=sid, app_id="replacement")
        try:
            assert preparing.wait(2)
            clock[0] = HEARTBEAT_EXPIRY_SECONDS
            stopped = (pool.submit(manager.check_expiry) if expire
                       else pool.submit(manager.stop, "session-1"))
            assert stopped.result(timeout=2)
            assert manager.is_active() is False
            assert process.poll() is not None
            assert not factory.items
            assert callbacks == ["suspend", "restore"]
            assert replacement.is_file()
        finally:
            release.set()
        error = "session ended during setup" if same_session else "failed to prepare app environment"
        with pytest.raises(SideloadError, match=error):
            replaced.result(timeout=2)
    assert replacement.exists() == (not same_session)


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
    """A successful same-session start survives the outgoing process observer."""
    manager, first_process, _factory, _callbacks = _manager(tmp_path, monkeypatch)

    # Each launch needs a live process: the shared helper hands every popen the
    # same already-exited fake, which would make the replacement session look
    # dead the moment it starts.
    fresh = FakeProcess()
    fresh.pid = 4243
    manager._popen = lambda *_a, **_k: fresh
    monkeypatch.setattr(
        "runtime.sideload_session.terminate_process_group",
        lambda pid: (first_process if pid == first_process.pid else fresh).exit(),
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


def test_failed_replacement_start_leaves_the_active_preview_running(tmp_path, monkeypatch):
    manager, process, factory, callbacks = _manager(tmp_path, monkeypatch)
    app = tmp_path / "apps" / ".sideload" / "session-1" / "demo"
    segment = next(iter(factory.items.values()))
    segment.buf[1:] = Image.new("RGB", (64, 32), "red").tobytes()
    segment.buf[0] = 0

    def fail_spawn(*_args, **_kwargs):
        raise OSError("unable to start preview")

    manager._popen = fail_spawn
    try:
        with pytest.raises(SideloadError, match="unable to start preview"):
            manager.start(session_id="session-1", app_id="demo")
        assert manager.logs("session-1")["running"]
        assert (app / "main.py").is_file()
        assert process.poll() is None
        assert factory.items == {segment.name: segment}
        display = FakeDisplay()
        manager.render(display)
        assert display.frame.getpixel((0, 128)) == (255, 0, 0)
        assert callbacks == ["suspend"]
    finally:
        manager.stop("session-1")
    assert not factory.items
    assert not app.exists()
    assert callbacks == ["suspend", "restore"]
