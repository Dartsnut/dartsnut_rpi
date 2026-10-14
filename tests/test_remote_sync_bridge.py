import json

import remote_sync_bridge as rsb


def test_normalize_config_payload_converts_null_lists_to_empty_lists():
    payload = {
        "ip_address": "",
        "ssid": "",
        "pages": None,
        "games": None,
        "dim_window": {"dim_window_enabled": False},
    }

    normalized = rsb._normalize_config_payload(payload)

    assert normalized["pages"] == []
    assert normalized["games"] == []
    assert normalized["ip_address"] == ""


def test_build_initial_state_includes_remote_parity_fields(monkeypatch):
    monkeypatch.setattr(rsb._ssb.os.path, "isfile", lambda _p: False)
    monkeypatch.setattr(rsb._ssb.device_json_identity, "load_boot_serial", lambda: "SN123")
    state = rsb._build_initial_state(
        {
            "id": "AA:BB:CC:DD:EE:FF",
            "brightness": "70",
            "volume": "50",
            "dim_window_enabled": True,
            "dim_window_start": "22:00",
            "dim_window_end": "06:00",
            "dim_level": 20,
            "dim_restore_seconds": 30,
            "serial": "SN123",
            "model": "PixelBoard",
            "name": "Kitchen",
            "firmware_version": "1.2.3",
            "firmware_update": False,
            "updated_at": "2026-01-01T00:00:00",
        }
    )

    assert state["device_info"]["id"] == "AA:BB:CC:DD:EE:FF"
    assert state["brightness"] == 7
    assert state["volume"] == 50
    assert state["pages"] == []
    assert state["games"] == []


def test_request_device_reset_queues_a_command_without_a_game_list(monkeypatch):
    """A reset is a command, so nothing caller-supplied reaches the wire.

    This replaces the test that pinned the old reset payload shape. The reset no
    longer publishes a patch at all: it enqueues a reset-kind entry whose socket
    frame the bridge turns into `reset_remote_device(cfg.device_id)`.
    """
    published = []
    monkeypatch.setattr(
        rsb._ssb,
        "publish_device_state_update",
        lambda payload, source=None: published.append((payload, source)),
    )

    enqueued = []

    class _Outbox:
        def enqueue(self, patch, *, full=False, source=None, kind="patch"):
            enqueued.append((patch, full, source, kind))
            return "shim-ref"

    engine = rsb._ssb.SyncEngine(
        on_apply_config=lambda _cfg: None,
        merge_on_first_connect=lambda cfg: cfg,
        normalize_config=rsb._ssb._normalize_config_payload,
        remember_remote_game_ids=lambda _cfg: None,
    )
    engine.attach_outbox(_Outbox())
    monkeypatch.setattr(rsb._ssb, "_sync_engine", engine)

    ref = rsb.request_device_reset()

    assert ref == "shim-ref"
    # Nothing goes through the patch path, which is exactly where the old reset's
    # "games": [] was dropped by the sanitizer on its way to the socket.
    assert published == []
    assert enqueued == [({}, False, None, "reset_device")]


def test_build_initial_state_keeps_serial_and_identity(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(rsb._ssb, "resolve_pixeldarts_hardware_version", lambda: "")
    monkeypatch.setattr(rsb._ssb.device_json_identity, "load_boot_serial", lambda: "SN-RESET")
    with open(tmp_path / "device.json", "w", encoding="utf-8") as f:
        json.dump(
            {
                "id": "AA:BB:CC:DD:EE:FF",
                "serial": "SN-RESET",
                "model": "PixelBoard",
                "name": "Kitchen",
                "brightness": "40",
                "volume": "30",
            },
            f,
        )

    state = rsb._build_initial_state(
        {
            "id": "AA:BB:CC:DD:EE:FF",
            "name": "Kitchen",
            "brightness": "40",
            "volume": "30",
        }
    )

    assert state["device_info"]["id"] == "AA:BB:CC:DD:EE:FF"
    assert state["device_info"]["sn"] == "SN-RESET"
    assert state["device_info"]["model"] == "PixelBoard"
    assert state["device_info"]["name"] == "Kitchen"
