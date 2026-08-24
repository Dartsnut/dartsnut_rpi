import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.app_metadata import (
    read_app_metadata,
    resolve_app_metadata,
    validate_app_metadata,
    write_app_metadata,
)


def test_write_and_read_app_metadata_round_trip(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "apps" / "chess").mkdir(parents=True)

    write_app_metadata(
        "chess",
        {
            "id": "backend-chess",
            "type": "game",
            "version": "2.0.0",
            "name": "Chess",
            "preview_urls": ["covers/chess.png"],
            "download_url": "https://example.com/chess.tar.gz",
            "download_md5": "abc123",
        },
    )

    data = read_app_metadata("chess")
    assert data["id"] == "backend-chess"
    assert data["type"] == "game"
    assert data["version"] == "2.0.0"
    assert data["preview_urls"] == ["covers/chess.png"]
    assert data["download_md5"] == "abc123"
    assert data["updated_at"]


def test_read_app_metadata_returns_empty_for_missing_or_invalid_json(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app_dir = tmp_path / "apps" / "broken"
    app_dir.mkdir(parents=True)

    assert read_app_metadata("missing") == {}

    (app_dir / ".dartsnut_backend.json").write_text("{invalid", encoding="utf-8")
    assert read_app_metadata("broken") == {}


def test_app_metadata_rejects_unsafe_app_ids(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    for unsafe in ("../chess", ".hidden", "bad/name", "bad\\name", ""):
        try:
            read_app_metadata(unsafe)
            assert False, f"expected ValueError for {unsafe!r}"
        except ValueError:
            pass

        try:
            write_app_metadata(unsafe, {"id": "x"})
            assert False, f"expected ValueError for {unsafe!r}"
        except ValueError:
            pass


def test_write_app_metadata_does_not_preserve_unknown_fields(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app_dir = tmp_path / "apps" / "chess"
    app_dir.mkdir(parents=True)

    write_app_metadata("chess", {"id": "chess", "type": "game", "extra": "ignored"})

    raw = json.loads((app_dir / ".dartsnut_backend.json").read_text(encoding="utf-8"))
    assert "extra" not in raw
    assert set(raw) == {
        "id",
        "type",
        "version",
        "name",
        "preview_urls",
        "download_url",
        "download_md5",
        "updated_at",
    }


def test_read_app_metadata_rejects_missing_or_unknown_type(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app_dir = tmp_path / "apps" / "broken"
    app_dir.mkdir(parents=True)

    for payload in (
        {"id": "broken", "version": "1.0.0"},
        {"id": "broken", "type": "service", "version": "1.0.0"},
    ):
        (app_dir / ".dartsnut_backend.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
        assert read_app_metadata("broken") == {}


def test_validate_app_metadata_requires_backend_identity(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError):
        validate_app_metadata("chess", {"type": "game", "version": "1.0.0"})


def test_resolve_sideload_package_shapes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    game_dir = tmp_path / "apps" / "new-game"
    game_dir.mkdir(parents=True)
    (game_dir / "main.py").write_text("pass\n", encoding="utf-8")

    widget_dir = tmp_path / "apps" / "new-widget"
    widget_dir.mkdir()
    (widget_dir / "main.py").write_text("pass\n", encoding="utf-8")
    (widget_dir / "conf.json").write_text(
        json.dumps({"size": [128, 32], "fields": []}), encoding="utf-8"
    )

    assert resolve_app_metadata("new-game")["type"] == "game"
    assert resolve_app_metadata("new-widget")["type"] == "widget"


def test_resolve_legacy_type_and_backend_precedence(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app_dir = tmp_path / "apps" / "legacy"
    app_dir.mkdir(parents=True)
    (app_dir / "main.py").write_text("pass\n", encoding="utf-8")
    (app_dir / "conf.json").write_text(
        json.dumps({"id": "legacy", "type": "game", "version": "1.0.0"}),
        encoding="utf-8",
    )
    assert resolve_app_metadata("legacy")["type"] == "game"

    write_app_metadata(
        "legacy", {"id": "legacy", "type": "widget", "version": "2.0.0"}
    )
    resolved = resolve_app_metadata("legacy")
    assert resolved["type"] == "widget"
    assert resolved["version"] == "2.0.0"
