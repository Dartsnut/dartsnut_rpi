import json
import logging

from runtime import device_json_identity


def test_verify_repairs_missing_model_from_boot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "device.json"
    path.write_text(json.dumps({"brightness": "5"}), encoding="utf-8")

    monkeypatch.setattr(
        device_json_identity,
        "load_boot_device_identity",
        lambda: {"serial": "S1", "model": "PixelDart"},
    )
    monkeypatch.setattr(device_json_identity, "load_boot_serial", lambda: "S1")

    assert device_json_identity.verify_and_repair_device_json(str(path)) is True
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["serial"] == "S1"
    assert data["model"] == "PixelDart"
    assert data["brightness"] == "5"


def test_verify_overwrites_wrong_model_with_boot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "device.json"
    path.write_text(
        json.dumps({"serial": "S1", "model": "Wrong", "volume": "10"}),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        device_json_identity,
        "load_boot_device_identity",
        lambda: {"serial": "S1", "model": "PixelBoard"},
    )
    monkeypatch.setattr(device_json_identity, "load_boot_serial", lambda: "S1")

    assert device_json_identity.verify_and_repair_device_json(str(path)) is True
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["model"] == "PixelBoard"
    assert data["volume"] == "10"


def test_verify_accepts_serial_only_without_model_error(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "device.json"
    path.write_text(json.dumps({"serial": "S1"}), encoding="utf-8")

    monkeypatch.setattr(
        device_json_identity,
        "load_boot_device_identity",
        lambda: {},
    )

    with caplog.at_level(logging.ERROR):
        assert device_json_identity.verify_and_repair_device_json(str(path)) is True
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "model" not in data
    assert "model" not in caplog.text


def test_verify_skips_serial_repair_when_serial_file_missing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "device.json"
    path.write_text(json.dumps({"model": "PixelDart"}), encoding="utf-8")

    monkeypatch.setattr(device_json_identity, "load_boot_serial", lambda: None)
    monkeypatch.setattr(device_json_identity, "load_boot_device_identity", lambda: {})

    assert device_json_identity.verify_and_repair_device_json(str(path)) is True
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "serial" not in data
    assert data["model"] == "PixelDart"

def test_identity_repair_preserves_malformed_device_json(tmp_path, monkeypatch):
    path = tmp_path / "device.json"
    serial_path = tmp_path / "serial.txt"
    original = b"{not-json"
    path.write_bytes(original)
    serial_path.write_text("SERIAL-42\n", encoding="utf-8")
    monkeypatch.setattr(device_json_identity, "BOOT_SERIAL_FILE", str(serial_path))
    monkeypatch.setattr(
        device_json_identity,
        "get_bluetooth_adapter_address",
        lambda: "aa:bb:cc:dd:ee:ff",
    )

    assert device_json_identity.reconcile_device_json_identity(str(path)) == {}
    assert not device_json_identity.verify_and_repair_device_json(str(path))
    assert path.read_bytes() == original
def test_reconcile_repairs_local_identity_from_ble_and_serial(tmp_path, monkeypatch):
    device_path = tmp_path / "device.json"
    serial_path = tmp_path / "serial.txt"
    device_path.write_text(
        json.dumps({"id": "00:00:00:00:00:01", "serial": "OLD", "name": "Board"}),
        encoding="utf-8",
    )
    serial_path.write_text("SERIAL-42\n", encoding="utf-8")
    monkeypatch.setattr(device_json_identity, "BOOT_SERIAL_FILE", str(serial_path))
    monkeypatch.setattr(
        device_json_identity,
        "get_bluetooth_adapter_address",
        lambda: "aa:bb:cc:dd:ee:ff",
    )

    serial_before = serial_path.read_bytes()
    repaired = device_json_identity.reconcile_device_json_identity(str(device_path))

    assert repaired["id"] == "AA:BB:CC:DD:EE:FF"
    assert repaired["serial"] == "SERIAL-42"
    assert json.loads(device_path.read_text(encoding="utf-8"))["id"] == (
        "AA:BB:CC:DD:EE:FF"
    )
    assert serial_path.read_bytes() == serial_before

def test_reconcile_local_identity_patch_repairs_both_sides(tmp_path, monkeypatch):
    device_path = tmp_path / "device.json"
    serial_path = tmp_path / "serial.txt"
    device_path.write_text(
        json.dumps({"id": "00:00:00:00:00:01", "serial": "OLD"}),
        encoding="utf-8",
    )
    serial_path.write_text("BOOT-SN\n", encoding="utf-8")
    monkeypatch.setattr(device_json_identity, "BOOT_SERIAL_FILE", str(serial_path))
    monkeypatch.setattr(
        device_json_identity,
        "get_bluetooth_adapter_address",
        lambda: "aa:bb:cc:dd:ee:ff",
    )

    repaired, patch = device_json_identity.reconcile_local_identity_patch(
        {"id": "00:00:00:00:00:01", "sn": "REMOTE-SN"},
        str(device_path),
    )

    assert repaired["id"] == "AA:BB:CC:DD:EE:FF"
    assert repaired["serial"] == "BOOT-SN"
    assert patch == {"id": "AA:BB:CC:DD:EE:FF", "sn": "BOOT-SN"}
    assert serial_path.read_text(encoding="utf-8") == "BOOT-SN\n"


def test_missing_serial_file_skips_remote_serial_reconciliation(tmp_path, monkeypatch):
    serial_path = tmp_path / "serial.txt"
    monkeypatch.setattr(device_json_identity, "BOOT_SERIAL_FILE", str(serial_path))
    monkeypatch.setattr(
        device_json_identity,
        "get_bluetooth_adapter_address",
        lambda: "aa:bb:cc:dd:ee:ff",
    )

    patch = device_json_identity.remote_identity_patch(
        {"id": "00:00:00:00:00:01", "sn": "REMOTE-SERIAL"}
    )

    assert patch == {"id": "AA:BB:CC:DD:EE:FF"}


def test_identity_helpers_refuse_serial_file_as_write_target(tmp_path, monkeypatch):
    serial_path = tmp_path / "serial.txt"
    serial_path.write_text("SERIAL-42\n", encoding="utf-8")
    monkeypatch.setattr(device_json_identity, "BOOT_SERIAL_FILE", str(serial_path))
    before = serial_path.read_bytes()

    assert device_json_identity.reconcile_device_json_identity(str(serial_path)) == {}
    assert not device_json_identity.verify_and_repair_device_json(str(serial_path))
    assert serial_path.read_bytes() == before
    alias_path = tmp_path / "serial-alias.json"
    alias_path.symlink_to(serial_path)
    assert device_json_identity.reconcile_device_json_identity(str(alias_path)) == {}
    assert not device_json_identity.verify_and_repair_device_json(str(alias_path))
    assert serial_path.read_bytes() == before
