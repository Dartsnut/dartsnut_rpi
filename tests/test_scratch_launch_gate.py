"""Behaviour tests for the Scratch launch gate and its launch-time install.

The seam is ``start_game_process``, which is where a game already refuses to
start when its virtualenv is not ready. A Scratch game has a second readiness
condition — the shared Node runtime — and these assert that a launch installs it
in the background rather than at boot, so a device that never launches a Scratch
game never pays for it.
"""

from __future__ import annotations

import json
import types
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
    monkeypatch.setattr(gl.scratch_runtime, "node_abi", lambda: "115")
    return root


@pytest.fixture()
def snackbars(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Capture snackbars as (message, is_error) instead of drawing them."""
    captured: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        gl,
        "show_snackbar",
        lambda message, **kwargs: captured.append((message, kwargs.get("error", False))),
    )
    monkeypatch.setattr(gl, "dismiss_snackbar", lambda token: None)
    return captured


@pytest.fixture()
def installs(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Record launch installs instead of running npm."""
    scheduled: list[dict] = []

    def _start_install_async(*, on_start=None, on_done=None):
        scheduled.append({"on_start": on_start, "on_done": on_done})
        return True

    monkeypatch.setattr(gl.scratch_runtime, "start_install_async", _start_install_async)
    return scheduled


@pytest.fixture()
def ctx() -> types.SimpleNamespace:
    return types.SimpleNamespace(start_game=False, game_id=None, set_game_status=None)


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


def test_a_scratch_launch_installs_the_runtime_instead_of_refusing(
    apps_root: Path, snackbars, installs, ctx, no_process_spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_app(apps_root, "sb3game", scratch=True)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: False)

    game = gl.start_game_process("sb3game", ctx)

    assert game == {"game_id": "sb3game", "runtime_setup_pending": True}
    assert no_process_spawn == [], "must not spawn a runner it cannot run"
    assert len(installs) == 1, "the launch must schedule the install"


def test_the_pending_launch_announces_the_setup_and_relaunches(
    apps_root: Path, snackbars, installs, ctx, no_process_spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_app(apps_root, "sb3game", scratch=True)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: False)

    gl.start_game_process("sb3game", ctx)
    installs[0]["on_start"]()
    assert snackbars == [(gl.SCRATCH_SETTING_UP_MESSAGE, False)]

    installs[0]["on_done"](True)
    # Relaunch is the display loop's job: it watches these two fields.
    assert ctx.start_game is True
    assert ctx.game_id == "sb3game"


def test_a_failed_setup_says_so_and_does_not_relaunch(
    apps_root: Path, snackbars, installs, ctx, no_process_spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_app(apps_root, "sb3game", scratch=True)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: False)

    gl.start_game_process("sb3game", ctx)
    installs[0]["on_done"](False)

    assert snackbars == [(gl.SCRATCH_SETUP_FAILED_MESSAGE, True)]
    assert ctx.start_game is False, "a failed setup must not re-arm the launch"


def test_a_finished_setup_does_not_hijack_a_game_started_meanwhile(
    apps_root: Path, snackbars, installs, ctx, no_process_spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The install takes ~35 s; the user may start another game in that window."""
    _install_app(apps_root, "sb3game", scratch=True)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: False)

    gl.start_game_process("sb3game", ctx)
    # Meanwhile the user launched a plain Python game.
    ctx.game = {"game_id": "chess", "process": None}

    installs[0]["on_done"](True)

    assert ctx.start_game is False, "must not tear down the running game"
    assert ctx.game == {"game_id": "chess", "process": None}



def test_a_scratch_game_starts_when_the_runtime_is_current(
    apps_root: Path, snackbars, installs, ctx, no_process_spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_app(apps_root, "sb3game", scratch=True)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: True)

    game = gl.start_game_process("sb3game", ctx)

    assert game is not None and not game.get("runtime_setup_pending")
    assert installs == []
    # It launches through the normal path: the app venv's python running main.py.
    assert no_process_spawn and no_process_spawn[0][1] == "main.py"
    gl.term_game_process(game)


def test_a_device_without_node_says_so_instead_of_installing(
    apps_root: Path, snackbars, installs, ctx, no_process_spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No Node never resolves on its own, so no install is worth starting."""
    _install_app(apps_root, "sb3game", scratch=True)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: False)
    monkeypatch.setattr(gl.scratch_runtime, "node_abi", lambda: "")

    assert gl.start_game_process("sb3game", ctx) is None
    assert snackbars == [(gl.SCRATCH_RUNTIME_UNSUPPORTED_MESSAGE, True)]
    assert installs == []


def test_python_game_is_not_gated_on_the_scratch_runtime(
    apps_root: Path, snackbars, installs, ctx, no_process_spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_app(apps_root, "chess", scratch=False)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: False)

    game = gl.start_game_process("chess", ctx)

    assert game is not None
    assert snackbars == []
    assert installs == []
    gl.term_game_process(game)


def test_the_gate_runs_after_the_venv_check(
    apps_root: Path, snackbars, installs, ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A not-ready venv is reset first, not skipped in favour of a runtime install."""
    _install_app(apps_root, "sb3game", scratch=True)
    monkeypatch.setattr(gl, "app_venv_ready", lambda gameid: False)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: False)

    game = gl.start_game_process("sb3game", ctx)

    assert game == {"game_id": "sb3game", "reset_pending": True}
    assert installs == [], "the runtime install must wait for a working venv"


def test_a_missing_app_directory_is_not_a_scratch_game(
    apps_root: Path, snackbars, installs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gl, "ensure_game_downloaded", lambda gameid: False)
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: False)

    assert gl.start_game_process("absent") is None
    assert snackbars == []
    assert installs == []


# --- Detection ----------------------------------------------------------------


def test_a_python_app_is_not_detected_as_scratch(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _install_app(tmp_path / "apps", "chess", scratch=False)

    assert gl._is_scratch_game("chess") is False


def test_a_stale_launch_shim_is_refreshed_at_launch(
    apps_root: Path, snackbars, installs, ctx, no_process_spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A game installed by an older release must pick up the current shim.

    The shim is copied from a firmware template at install time, so it does not
    update itself. A stale one exec'd a bare `node`, which silently ran apt's
    binary on a device where the vendored Node was the whole point.
    """
    directory = _install_app(apps_root, "sb3game", scratch=True)
    (directory / "main.py").write_text("# stale shim from an older release\n", encoding="utf-8")
    monkeypatch.setattr(gl.scratch_runtime, "is_installed", lambda: True)

    game = gl.start_game_process("sb3game", ctx)

    assert game is not None
    assert "stale shim" not in (directory / "main.py").read_text(encoding="utf-8")
    assert "DARTSNUT_NODE_ROOT" in (directory / "main.py").read_text(encoding="utf-8")
    gl.term_game_process(game)


def test_an_app_with_an_sb3_is_detected_as_scratch(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _install_app(tmp_path / "apps", "sb3game", scratch=True)

    assert gl._is_scratch_game("sb3game") is True
