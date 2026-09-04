from python_websocket import user_data_operations as uops


def _patch_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(uops, "PERSISTENT_DATA_DIR", str(tmp_path / "var"))
    monkeypatch.setattr(uops, "PERSISTENT_DATA_FILE", str(tmp_path / "var" / "user_data.json"))


def test_update_and_get_user_data(tmp_path, monkeypatch):
    _patch_paths(monkeypatch, tmp_path)
    update = uops.update_user_info(user_id="u1", jwt_token="j", refresh_token="r")
    data = uops.get_user_data()
    assert update["message"] == "Success"
    assert data["user_id"] == "u1"


def test_user_data_has_no_local_playtime(tmp_path, monkeypatch):
    _patch_paths(monkeypatch, tmp_path)
    uops.update_user_info(user_id="u2")
    data = uops.get_user_data()
    assert "game_playtimes" not in data
