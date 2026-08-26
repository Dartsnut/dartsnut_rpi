import pytest

import upgrade_state


def test_set_upgrade_in_progress_writes_atomic_state(tmp_path, monkeypatch):
    state_path = tmp_path / "run" / "dartsnut" / "upgrade_in_progress"
    monkeypatch.setattr(upgrade_state, "UPGRADE_STATE_PATH", str(state_path))

    upgrade_state.set_upgrade_in_progress(True)

    assert state_path.read_text(encoding="utf-8") == "1\n"
    assert list(state_path.parent.glob(".upgrade_in_progress.*")) == []

    upgrade_state.set_upgrade_in_progress(False)

    assert state_path.read_text(encoding="utf-8") == "0\n"
    assert list(state_path.parent.glob(".upgrade_in_progress.*")) == []


def test_clear_falls_back_to_missing_when_replace_fails(tmp_path, monkeypatch):
    state_path = tmp_path / "run" / "dartsnut" / "upgrade_in_progress"
    monkeypatch.setattr(upgrade_state, "UPGRADE_STATE_PATH", str(state_path))
    upgrade_state.set_upgrade_in_progress(True)

    monkeypatch.setattr(
        upgrade_state.os,
        "replace",
        lambda *_args: (_ for _ in ()).throw(OSError("replace failed")),
    )

    upgrade_state.set_upgrade_in_progress(False)

    assert not state_path.exists()
    assert list(state_path.parent.glob(".upgrade_in_progress.*")) == []


def test_clear_falls_back_to_missing_when_temp_creation_fails(tmp_path, monkeypatch):
    state_path = tmp_path / "run" / "dartsnut" / "upgrade_in_progress"
    monkeypatch.setattr(upgrade_state, "UPGRADE_STATE_PATH", str(state_path))
    upgrade_state.set_upgrade_in_progress(True)
    monkeypatch.setattr(
        upgrade_state.tempfile,
        "mkstemp",
        lambda **_kwargs: (_ for _ in ()).throw(OSError("mkstemp failed")),
    )

    upgrade_state.set_upgrade_in_progress(False)

    assert not state_path.exists()


def test_clear_raises_when_write_and_remove_both_fail(tmp_path, monkeypatch):
    state_path = tmp_path / "run" / "dartsnut" / "upgrade_in_progress"
    monkeypatch.setattr(upgrade_state, "UPGRADE_STATE_PATH", str(state_path))
    upgrade_state.set_upgrade_in_progress(True)

    monkeypatch.setattr(
        upgrade_state.os,
        "replace",
        lambda *_args: (_ for _ in ()).throw(OSError("replace failed")),
    )
    real_unlink = upgrade_state.os.unlink

    def fail_target_unlink(path):
        if path == str(state_path):
            raise OSError("unlink failed")
        return real_unlink(path)

    monkeypatch.setattr(upgrade_state.os, "unlink", fail_target_unlink)

    with pytest.raises(RuntimeError, match="Unable to clear"):
        upgrade_state.set_upgrade_in_progress(False)
