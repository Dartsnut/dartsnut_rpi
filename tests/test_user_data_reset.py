import json

import python_websocket.user_data_operations as udo


def test_reset_user_data_file_writes_defaults(tmp_path, monkeypatch):
    data_file = tmp_path / "user_data.json"
    monkeypatch.setattr(udo, "PERSISTENT_DATA_FILE", str(data_file))
    monkeypatch.setattr(udo, "PERSISTENT_DATA_DIR", str(tmp_path))

    data_file.write_text(
        json.dumps(
            {
                "user_id": "u1",
                "jwt_token": "t",
                "refresh_token": "r",
            }
        ),
        encoding="utf-8",
    )

    udo.reset_user_data_file()

    with open(data_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    assert data["user_id"] == ""
    assert data["jwt_token"] == ""
    assert data["refresh_token"] == ""
