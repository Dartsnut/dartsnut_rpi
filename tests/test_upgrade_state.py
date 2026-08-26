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
