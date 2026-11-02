"""Behaviour tests for the Scratch launch gate.

The seam is ``start_game_process``, which is where a game already refuses to
start when its virtualenv is not ready. A Scratch game has a second readiness
condition — the shared Node runtime — and these assert that it is enforced there
rather than surfacing as a crash after the display has switched to loading.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from PIL import Image

import game_lifecycle as gl


def _install_app(apps_root: Path, app_id: str, *, scratch: bool = False) -> Path:
    directory = apps_root / app_id
    directory.mkdir(parents=True)
    (directory / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (directory / ".dartsnut_backend.json").write_text(
        json.dumps({"id": app_id, "type": "game", "name": app_id, "version": "1.0.0"}),
        encoding="utf-8",
    )
    if scratch:
        manifest = {
            "targets": [{"isStage": True, "name": "Stage"}],
            "monitors": [],
            "extensions": [],
        }
        with zipfile.ZipFile(directory / "game.sb3", "w") as archive:
            archive.writestr("project.json", json.dumps(manifest))
    return directory


@pytest.fixture()
def apps_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "apps"
    root.mkdir()
    monkeypatch.setattr(gl, "app_venv_ready", lambda gameid: True)
    # The gate distinguishes "node missing" from "still provisioning", which
    # would otherwise spawn a real Node process inside these tests.
    monkeypatch.setattr(gl.scratch_runtime, "node_abi", lambda: "115")
    return root


@pytest.fixture()
def notices(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    captured: list[str] = []
    monkeypatch.setattr(gl, "_launch_blocked_notifier", captured.append)
    return captured


@pytest.fixture()
def no_process_spawn(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record the launch command instead of spawning, and stub the shm segment."""
    commands: list[list[str]] = []

    class _FakeSharedMemory:
        def __init__(self, name=None, create=False, size=0):
            self.name = name
            self.buf = bytearray(size or 16)

        def close(self):
            pass

        def unlink(self):
            pass

    class _FakeProcess:
        pid = 4321

        def poll(self):
            return None

    def _popen(command, **kwargs):
        commands.append(list(command))
        return _FakeProcess()

    monkeypatch.setattr(gl.subprocess, "Popen", _popen)
    monkeypatch.setattr(gl, "get_user_data_store_path", lambda gameid: "/tmp/dartsnut-test-store")
    monkeypatch.setattr(gl, "subprocess_launch_kwargs", dict)
    # Other suites replace assets.create_loading_image with a bare object; pin a
    # real image so these tests do not depend on file execution order.
    monkeypatch.setattr(gl.assets, "create_loading_image", lambda: Image.new("RGB", (128, 160)))
    return commands


# --- The gate -----------------------------------------------------------------


def test_scratch_game_is_refused_when_the_runtime_is_missing(
    apps_root: Path, notices: list[str], no_process_spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_app(apps_root, "sb3game", scratch=True)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: False)

    assert gl.start_game_process("sb3game") is None
    # The picker reloads on None and would otherwise look like a dead button.
    assert notices == [gl.SCRATCH_RUNTIME_MISSING_MESSAGE]
    assert no_process_spawn == [], "must not spawn a runner it cannot run"


def test_scratch_game_starts_when_the_runtime_is_current(
    apps_root: Path, notices: list[str], no_process_spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_app(apps_root, "sb3game", scratch=True)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: True)

    game = gl.start_game_process("sb3game")

    assert game is not None
    assert notices == []
    # It launches through the normal path: the app venv's python running main.py.
    assert no_process_spawn and no_process_spawn[0][1] == "main.py"
    gl.term_game_process(game)


def test_python_game_is_not_gated_on_the_scratch_runtime(
    apps_root: Path, notices: list[str], no_process_spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_app(apps_root, "chess", scratch=False)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: False)

    game = gl.start_game_process("chess")

    assert game is not None
    assert notices == []
    gl.term_game_process(game)


def test_the_gate_runs_after_the_venv_check(
    apps_root: Path, notices: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A not-ready venv is still reported as such, not as a missing runtime."""
    _install_app(apps_root, "sb3game", scratch=True)
    monkeypatch.setattr(gl, "app_venv_ready", lambda gameid: False)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: False)

    assert gl.start_game_process("sb3game") is None
    assert notices == [], "the venv refusal must not claim the runtime is missing"


def test_a_missing_app_directory_is_not_a_scratch_game(
    apps_root: Path, notices: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gl, "ensure_game_downloaded", lambda gameid: False)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: False)

    assert gl.start_game_process("absent") is None
    assert notices == []


# --- Notification plumbing ----------------------------------------------------


def test_notifier_failure_never_breaks_a_launch(
    apps_root: Path, no_process_spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_app(apps_root, "sb3game", scratch=True)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: False)

    def _explode(message: str) -> None:
        raise RuntimeError("display unavailable")

    monkeypatch.setattr(gl, "_launch_blocked_notifier", _explode)

    # The refusal still happens, and still returns cleanly.
    assert gl.start_game_process("sb3game") is None


def test_no_notifier_is_fine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gl, "_launch_blocked_notifier", None)
    # Must not raise.
    gl._notify_launch_blocked("Preparing game...")


def test_notifier_can_be_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[str] = []
    try:
        gl.set_launch_blocked_notifier(captured.append)
        gl._notify_launch_blocked("hello")
        assert captured == ["hello"]
    finally:
        gl.set_launch_blocked_notifier(None)


# --- Detection ----------------------------------------------------------------


def test_a_python_app_is_not_detected_as_scratch(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _install_app(tmp_path / "apps", "chess", scratch=False)

    assert gl._is_scratch_game("chess") is False


def test_an_app_with_an_sb3_is_detected_as_scratch(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _install_app(tmp_path / "apps", "sb3game", scratch=True)

    assert gl._is_scratch_game("sb3game") is True


def test_a_device_without_node_says_so_instead_of_promising_a_retry(
    apps_root: Path, notices: list[str], no_process_spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No Node never resolves on its own, so the message must not imply it will."""
    _install_app(apps_root, "sb3game", scratch=True)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: False)
    monkeypatch.setattr(gl.scratch_runtime, "node_abi", lambda: "")

    assert gl.start_game_process("sb3game") is None
    assert notices == [gl.SCRATCH_RUNTIME_UNSUPPORTED_MESSAGE]
