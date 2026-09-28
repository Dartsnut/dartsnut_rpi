import json

from runtime import bootstrap
from runtime import device_json_identity


def test_ensure_device_info_id_noop_when_id_exists(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    device_path = tmp_path / "device.json"
    device_path.write_text(
        json.dumps({"id": "AA:BB:CC:DD:EE:FF"}),
        encoding="utf-8",
    )

    device_info = {"id": "AA:BB:CC:DD:EE:FF"}
    out = bootstrap._ensure_device_info_id(device_info)

    assert out["id"] == "AA:BB:CC:DD:EE:FF"
    persisted = json.loads(device_path.read_text(encoding="utf-8"))
    assert persisted["id"] == "AA:BB:CC:DD:EE:FF"


def test_ensure_device_info_id_backfills_from_ble_mac_and_persists(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    device_path = tmp_path / "device.json"
    device_path.write_text(json.dumps({"ble_mac": "aa:bb:cc:dd:ee:ff"}), encoding="utf-8")

    monkeypatch.setattr(
        device_json_identity,
        "load_boot_device_identity",
        lambda: {},
    )

    device_info = {"ble_mac": "aa:bb:cc:dd:ee:ff"}
    out = bootstrap._ensure_device_info_id(device_info)

    assert out["id"] == "AA:BB:CC:DD:EE:FF"
    persisted = json.loads(device_path.read_text(encoding="utf-8"))
    assert persisted["id"] == "AA:BB:CC:DD:EE:FF"


def test_ensure_device_info_id_does_not_invent_serial_without_source(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    device_path = tmp_path / "device.json"
    device_path.write_text(
        json.dumps({"model": "PixelBoard", "brightness": "9"}),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        device_json_identity,
        "load_boot_device_identity",
        lambda: {},
    )

    device_info = {"id": "AA:BB:CC:DD:EE:FF", "model": "PixelBoard"}
    out = bootstrap._ensure_device_info_id(device_info)

    assert out["id"] == "AA:BB:CC:DD:EE:FF"
    assert out["model"] == "PixelBoard"
    persisted = json.loads(device_path.read_text(encoding="utf-8"))
    assert persisted["model"] == "PixelBoard"
    assert persisted["brightness"] == "9"

def test_ensure_device_info_id_continues_when_identity_repair_fails(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def fail_reconcile(*_args, **_kwargs):
        raise PermissionError("device.json is read-only")

    monkeypatch.setattr(
        device_json_identity,
        "reconcile_device_json_identity",
        fail_reconcile,
    )

    out = bootstrap._ensure_device_info_id({"id": "AA:BB:CC:DD:EE:FF"})

    assert out["id"] == "AA:BB:CC:DD:EE:FF"

def test_ensure_device_info_id_preserves_malformed_device_json(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    device_path = tmp_path / "device.json"
    original = b"{not-json"
    device_path.write_bytes(original)

    out = bootstrap._ensure_device_info_id({"id": "AA:BB:CC:DD:EE:FF"})

    assert out["id"] == "AA:BB:CC:DD:EE:FF"
    assert device_path.read_bytes() == original


def test_ensure_device_info_id_does_not_copy_serial_without_source(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    device_path = tmp_path / "device.json"
    device_path.write_text(
        json.dumps(
            {
                "id": "AA:BB:CC:DD:EE:FF",
                "serial": "LOCAL-SN",
                "model": "PixelDart",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(device_json_identity, "load_boot_serial", lambda: None)
    monkeypatch.setattr(device_json_identity, "load_boot_device_identity", lambda: {})

    bootstrap._ensure_device_info_id(
        {
            "id": "AA:BB:CC:DD:EE:FF",
            "serial": "INCOMING-SN",
            "model": "PixelDart",
        }
    )

    persisted = json.loads(device_path.read_text(encoding="utf-8"))
    assert persisted["serial"] == "LOCAL-SN"

def test_ensure_device_info_id_does_not_persist_serial_without_source(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    device_path = tmp_path / "device.json"
    device_path.write_text(json.dumps({}), encoding="utf-8")

    monkeypatch.setattr(
        device_json_identity,
        "load_boot_device_identity",
        lambda: {},
    )

    device_info = {
        "ble_mac": "aa:bb:cc:dd:ee:ff",
        "serial": "SN-001",
        "model": "PixelDart",
    }
    out = bootstrap._ensure_device_info_id(device_info)

    assert out["id"] == "AA:BB:CC:DD:EE:FF"
    persisted = json.loads(device_path.read_text(encoding="utf-8"))
    assert persisted["id"] == "AA:BB:CC:DD:EE:FF"
    assert "serial" not in persisted
    assert persisted["model"] == "PixelDart"


def test_ensure_device_info_id_reads_missing_identity_from_boot(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    device_path = tmp_path / "device.json"
    device_path.write_text(json.dumps({}), encoding="utf-8")

    monkeypatch.setattr(
        device_json_identity,
        "load_boot_device_identity",
        lambda: {"serial": "BOOT-SN", "model": "PixelBoard"},
    )

    device_info = {"ble_mac": "aa:bb:cc:dd:ee:ff"}
    out = bootstrap._ensure_device_info_id(device_info)

    assert out["id"] == "AA:BB:CC:DD:EE:FF"
    assert out["model"] == "PixelBoard"
    persisted = json.loads(device_path.read_text(encoding="utf-8"))
    assert persisted["id"] == "AA:BB:CC:DD:EE:FF"
    assert persisted["model"] == "PixelBoard"


def test_ensure_device_info_id_backfills_identity_when_id_already_exists(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    device_path = tmp_path / "device.json"
    device_path.write_text(
        json.dumps({"id": "AA:BB:CC:DD:EE:FF"}),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        device_json_identity,
        "load_boot_device_identity",
        lambda: {"serial": "BOOT-SN2", "model": "PixelDart"},
    )

    out = bootstrap._ensure_device_info_id({"id": "AA:BB:CC:DD:EE:FF"})

    assert out["id"] == "AA:BB:CC:DD:EE:FF"
    assert out["model"] == "PixelDart"
    persisted = json.loads(device_path.read_text(encoding="utf-8"))
    assert persisted["id"] == "AA:BB:CC:DD:EE:FF"
    assert persisted["model"] == "PixelDart"
def test_ensure_device_info_id_repairs_id_and_serial_from_local_authorities(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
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

    out = bootstrap._ensure_device_info_id({"id": "00:00:00:00:00:01"})
    persisted = json.loads(device_path.read_text(encoding="utf-8"))

    assert out["id"] == "AA:BB:CC:DD:EE:FF"
    assert out["serial"] == "BOOT-SN"
    assert persisted["id"] == "AA:BB:CC:DD:EE:FF"
    assert persisted["serial"] == "BOOT-SN"


def test_ensure_device_info_id_does_not_copy_persisted_serial_without_source(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    device_path = tmp_path / "device.json"
    serial_path = tmp_path / "serial.txt"
    device_path.write_text(
        json.dumps({"id": "00:00:00:00:00:01", "serial": "LOCAL-SN"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(device_json_identity, "BOOT_SERIAL_FILE", str(serial_path))
    monkeypatch.setattr(
        device_json_identity,
        "get_bluetooth_adapter_address",
        lambda: "aa:bb:cc:dd:ee:ff",
    )

    out = bootstrap._ensure_device_info_id({"id": "00:00:00:00:00:01"})
    persisted = json.loads(device_path.read_text(encoding="utf-8"))

    assert out["id"] == "AA:BB:CC:DD:EE:FF"
    assert "serial" not in out
    assert persisted["serial"] == "LOCAL-SN"


def test_start_background_subsystems_does_not_start_udp_broadcast_thread(monkeypatch):
    started_targets = []
    all_ready_calls: list[bool] = []

    class _FakeThread:
        def __init__(self, target=None, args=(), daemon=None):
            self.target = target
            self.args = args
            self.daemon = daemon

        def start(self):
            started_targets.append(self.target)

    class _FakeRemoteSync:
        def set_connectivity_callback(self, _cb):
            return None

        def start_sync_if_available(self, *_args, **_kwargs):
            return None

        def request_set_all_games_ready(self):
            all_ready_calls.append(True)

    class _FakeDartsnut:
        def update_frame_buffer(self, _img):
            return None

    runtime = type(
        "FakeRemoteConfigRuntime",
        (),
        {
            "awaiting_games_ready_confirmation": False,
            "startup_games_ready_confirmed_at": None,
            "startup_filter_playing_until_newer_update": False,
            "startup_settlement_completed": False,
            "startup_firmware_version": None,
        },
    )()

    monkeypatch.setattr(bootstrap.threading, "Thread", _FakeThread)
    monkeypatch.setattr(bootstrap, "get_remote_sync", lambda: _FakeRemoteSync())
    monkeypatch.setattr(bootstrap.assets, "create_loading_image", lambda: object())
    controller_status_loop = lambda: None

    bootstrap.start_background_subsystems(
        dartsnut=_FakeDartsnut(),
        device_info={},
        get_version=lambda: {"version": "1.2.3"},
        set_volume=lambda _v: None,
        start_ble_server=lambda *_a, **_k: None,
        locate_device=lambda: None,
        start_websocket_server=lambda *_a, **_k: None,
        set_brightness=lambda _v: None,
        reload_config=lambda: None,
        set_time_zone=lambda _tz: None,
        get_widgets_framebuffer=lambda: [],
        start_game_from_websocket=lambda _gid: True,
        trigger_dim_check=lambda: None,
        check_connection_loop=lambda: None,
        network_state_remote_loop=lambda: None,
        controller_status_loop=controller_status_loop,
        apply_remote_config=lambda _cfg: None,
        on_remote_connectivity_changed=lambda _c: None,
        request_network_state_refresh=lambda: None,
        remote_config_runtime=runtime,
    )

    target_names = {getattr(target, "__name__", "") for target in started_targets}
    assert "udp_broadcast" not in target_names
    assert len(started_targets) == 5
    assert controller_status_loop in started_targets
    assert runtime.awaiting_games_ready_confirmation is True
    assert runtime.startup_settlement_completed is False
    assert runtime.startup_games_ready_confirmed_at is None
    assert runtime.startup_filter_playing_until_newer_update is False
    assert all_ready_calls == []
