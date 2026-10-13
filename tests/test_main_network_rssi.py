import ast
import pathlib
from types import SimpleNamespace


def _load(names, namespace):
    source = pathlib.Path(__file__).parents[1].joinpath("main.py").read_text()
    module = ast.parse(source)
    nodes = [
        node for node in module.body
        if (isinstance(node, ast.FunctionDef) and node.name in names)
        or (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id in names for t in node.targets)
        )
    ]
    exec(
        compile(ast.Module(body=nodes, type_ignores=[]), "main.py", "exec"),
        namespace,
    )
    return namespace


class _StopLoop(Exception):
    """Raised by the stubbed wait() to leave network_state_remote_loop."""


class _Event:
    def __init__(self):
        self._set = False
        self.waits = 0

    def is_set(self):
        return self._set

    def set(self):
        self._set = True

    def clear(self):
        self._set = False

    def wait(self, _timeout):
        self.waits += 1
        if self.waits >= 2:
            raise _StopLoop


class _Sync:
    def __init__(self):
        self.published = []

    def is_connected(self):
        return True

    def publish_partial_state(self, updates):
        self.published.append(dict(updates))


def _run_loop(rssi_reading):
    """Run the network poller with a scripted RSSI value per cycle."""
    event = _Event()
    sync = _Sync()
    readings = list(rssi_reading)
    seen = []

    def get_wifi_rssi_cached():
        value = readings[min(len(seen), len(readings) - 1)]
        seen.append(value)
        return value

    namespace = {
        "machine_api": SimpleNamespace(
            normalize_ip=lambda value: value,
            normalize_ssid=lambda value: value,
            get_ip_address=lambda: "192.168.1.5",
            get_current_ssid=lambda: "HomeNet",
            get_wifi_rssi_cached=get_wifi_rssi_cached,
        ),
        "get_remote_sync": lambda: sync,
        "device_json_identity": SimpleNamespace(
            reconcile_local_identity_patch=lambda info: (info, None)
        ),
        "get_device_info": lambda: {},
        "_network_state_refresh_event": event,
        "_is_reset_in_progress": lambda: False,
        "_log": SimpleNamespace(warning=lambda *_a: None),
    }
    loaded = _load(
        {
            "RSSI_DEADBAND_DBM",
            "_rssi_change_exceeds_deadband",
            "network_state_remote_loop",
            "_reconcile_identity_with_remote",
        },
        namespace,
    )
    try:
        loaded["network_state_remote_loop"]()
    except _StopLoop:
        pass
    return sync.published


def test_rssi_deadband_publishes_first_reading_and_large_moves():
    namespace = _load({"RSSI_DEADBAND_DBM", "_rssi_change_exceeds_deadband"}, {})
    exceeds = namespace["_rssi_change_exceeds_deadband"]

    assert namespace["RSSI_DEADBAND_DBM"] == 5
    assert exceeds(-56, None) is True
    assert exceeds(None, -56) is False
    assert exceeds(-58, -56) is False
    assert exceeds(-53, -56) is False
    assert exceeds(-51, -56) is True
    assert exceeds(-70, -56) is True


def test_network_loop_publishes_rssi_as_dbm_string():
    published = _run_loop([-56])

    assert published == [
        {"ip_address": "192.168.1.5", "ssid": "HomeNet", "rssi": "-56"}
    ]


def test_network_loop_suppresses_rssi_when_reading_is_unavailable():
    published = _run_loop([None])

    assert published == [{"ip_address": "192.168.1.5", "ssid": "HomeNet"}]
    assert all("rssi" not in updates for updates in published)


def test_network_loop_publishes_rssi_only_past_the_deadband():
    # First cycle publishes -56; the second (same IP/SSID, -58) moves less than
    # the deadband, so nothing is published at all.
    published = _run_loop([-56, -58])

    assert published == [
        {"ip_address": "192.168.1.5", "ssid": "HomeNet", "rssi": "-56"}
    ]


def test_network_loop_publishes_rssi_again_after_large_move():
    published = _run_loop([-56, -70])

    assert published == [
        {"ip_address": "192.168.1.5", "ssid": "HomeNet", "rssi": "-56"},
        {"rssi": "-70"},
    ]
