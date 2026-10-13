import sys
import types

from runtime import bluetooth_identity


def _install_fake_bluezero(monkeypatch, managed_objects):
    """Fake bluezero whose Adapter class must never be constructed."""

    class _LeakyAdapter:
        def __init__(self, *args, **kwargs):
            raise AssertionError("Adapter() registers D-Bus receivers that leak")

        @staticmethod
        def available():
            raise AssertionError("Adapter.available() constructs leaking Adapters")

    adapter = types.ModuleType("bluezero.adapter")
    adapter.Adapter = _LeakyAdapter
    constants = types.ModuleType("bluezero.constants")
    constants.ADAPTER_INTERFACE = "org.bluez.Adapter1"
    dbus_tools = types.ModuleType("bluezero.dbus_tools")
    dbus_tools.get_managed_objects = lambda: managed_objects
    package = types.ModuleType("bluezero")
    package.adapter = adapter
    package.constants = constants
    package.dbus_tools = dbus_tools
    for name, module in (
        ("bluezero", package),
        ("bluezero.adapter", adapter),
        ("bluezero.constants", constants),
        ("bluezero.dbus_tools", dbus_tools),
    ):
        monkeypatch.setitem(sys.modules, name, module)


def test_get_bluetooth_adapter_address_reads_bluez_without_adapter_objects(
    monkeypatch,
):
    # Repeated lookups ran on a 30s loop; building bluezero Adapters each time
    # leaked signal receivers until signal dispatch pegged a core.
    _install_fake_bluezero(
        monkeypatch,
        {
            "/org/bluez": {"org.bluez.AgentManager1": {}},
            "/org/bluez/hci0": {
                "org.bluez.Adapter1": {"Address": "88:A2:9E:41:C4:E5"},
            },
        },
    )
    assert bluetooth_identity.get_bluetooth_adapter_address() == "88:A2:9E:41:C4:E5"


def test_get_bluetooth_adapter_address_returns_none_without_adapter(monkeypatch):
    _install_fake_bluezero(monkeypatch, {"/org/bluez": {"org.bluez.AgentManager1": {}}})
    assert bluetooth_identity.get_bluetooth_adapter_address() is None


def test_build_bluetooth_local_name_uses_hardware_model_and_normalized_mac_suffix(
    monkeypatch,
):
    monkeypatch.setattr(bluetooth_identity, "resolve_device_model", lambda: "PixelBoard")
    assert bluetooth_identity.build_bluetooth_local_name(
        {"model": "PixelDart"},
        "AA:BB:CC:DD:EE:FF",
    ) == "PixelBoard-eeff"


def test_build_bluetooth_local_name_normalizes_mac_suffix(monkeypatch):
    monkeypatch.setattr(bluetooth_identity, "resolve_device_model", lambda: "PixelDart")
    assert bluetooth_identity.build_bluetooth_local_name({}, "bad") == "PixelDart-0000"
    assert bluetooth_identity.build_bluetooth_local_name(
        {"model": "  "},
        "AA:BB:CC:DD:EE:FF",
    ) == "PixelDart-eeff"


def test_normalize_bluetooth_adapter_address_accepts_common_formats():
    assert bluetooth_identity.normalize_bluetooth_adapter_address(
        "aa:bb:cc:dd:ee:ff"
    ) == "AA:BB:CC:DD:EE:FF"
    assert bluetooth_identity.normalize_bluetooth_adapter_address(
        "AA-BB-CC-DD-EE-FF"
    ) == "AA:BB:CC:DD:EE:FF"
    assert bluetooth_identity.normalize_bluetooth_adapter_address(
        "AABBCCDDEEFF"
    ) == "AA:BB:CC:DD:EE:FF"
    assert bluetooth_identity.normalize_bluetooth_adapter_address("not-a-mac") is None


def test_resolve_bluetooth_device_id_prefers_device_mac_then_adapter(monkeypatch):
    monkeypatch.setattr(
        bluetooth_identity,
        "get_bluetooth_adapter_address",
        lambda: "11:22:33:44:55:66",
    )

    assert bluetooth_identity.resolve_bluetooth_device_id(
        {"ble_mac": "aa:bb:cc:dd:ee:ff"}
    ) == "AA:BB:CC:DD:EE:FF"
    assert bluetooth_identity.resolve_bluetooth_device_id(
        {"mac_address": "AA-BB-CC-DD-EE-00"}
    ) == "AA:BB:CC:DD:EE:00"
    assert bluetooth_identity.resolve_bluetooth_device_id(
        {"id": "AA:BB:CC:DD:EE:01"}
    ) == "AA:BB:CC:DD:EE:01"
    assert bluetooth_identity.resolve_bluetooth_device_id({}) == (
        "11:22:33:44:55:66"
    )


def test_resolve_bluetooth_local_name_prefers_device_ble_mac(monkeypatch):
    monkeypatch.setattr(bluetooth_identity, "resolve_device_model", lambda: "PixelBoard")
    monkeypatch.setattr(
        bluetooth_identity,
        "get_bluetooth_adapter_address",
        lambda: "11:22:33:44:55:66",
    )
    assert bluetooth_identity.resolve_bluetooth_local_name(
        {"model": "PixelDart", "ble_mac": "AA:BB:CC:DD:EE:FF"}
    ) == "PixelBoard-eeff"


def test_resolve_bluetooth_local_name_returns_none_without_adapter(monkeypatch):
    monkeypatch.setattr(
        bluetooth_identity,
        "get_bluetooth_adapter_address",
        lambda: None,
    )
    assert bluetooth_identity.resolve_bluetooth_local_name({"model": "PixelDart"}) is None
