from __future__ import annotations

from runtime.remote_sync_port import RemoteSyncPort
from runtime.sync.outcomes import OUTCOME_ACKED, OUTCOME_PENDING
from runtime.websocket_ports import JsonOpsPort, WebsocketEndpointConfig, WebsocketServiceRegistry


# WebSocket-driven local actions that publish remote state
def test_device_action_updates_brightness_and_publishes_remote(
    run_action, websocket_registry, fake_remote_sync
):
    local_state = {"brightness": None}

    endpoint_config = WebsocketEndpointConfig(
        set_brightness=lambda v: local_state.__setitem__("brightness", int(v))
        or fake_remote_sync.publish_partial_state({"brightness": int(v)})
    )
    result = run_action(
        message={"action": "set_brightness", "req_id": 1, "brightness": 7},
        registry=websocket_registry,
        endpoint_config=endpoint_config,
    )

    assert result["req_id"] == 1
    assert result["payload"]["action"] == "set_brightness"
    assert result["payload"]["message"] == "Success"
    assert local_state["brightness"] == 7
    assert fake_remote_sync.published[-1] == {"brightness": 7}


def test_device_action_updates_volume_and_publishes_remote(
    run_action, websocket_registry, fake_remote_sync
):
    local_state = {"volume": None}
    endpoint_config = WebsocketEndpointConfig(
        set_volume=lambda v: local_state.__setitem__("volume", int(v))
        or fake_remote_sync.publish_partial_state({"volume": int(v)})
    )
    result = run_action(
        message={"action": "set_volume", "req_id": 2, "volume": 48},
        registry=websocket_registry,
        endpoint_config=endpoint_config,
    )

    assert result["req_id"] == 2
    assert result["payload"]["action"] == "set_volume"
    assert result["payload"]["message"] == "Success"
    assert local_state["volume"] == 48
    assert fake_remote_sync.published[-1] == {"volume": 48}


def test_device_action_set_device_name_publishes_remote(run_action, websocket_registry, fake_remote_sync):
    calls: list[str] = []
    registry = WebsocketServiceRegistry(
        file_ops=websocket_registry.file_ops,
        json_ops=JsonOpsPort(
            read_json_file=websocket_registry.json_ops.read_json_file,
            write_json_file=websocket_registry.json_ops.write_json_file,
            get_device_info=websocket_registry.json_ops.get_device_info,
            set_device_name=lambda name: calls.append(name)
            or fake_remote_sync.publish_partial_state({"device_info": {"name": name}})
            or {"action": "set_device_name", "message": "ok"},
        ),
        bluetooth_ops=websocket_registry.bluetooth_ops,
        git_ops=websocket_registry.git_ops,
        device_ops=websocket_registry.device_ops,
        user_data_ops=websocket_registry.user_data_ops,
    )
    result = run_action(
        message={"action": "set_device_name", "req_id": 3, "device_name": "Kitchen"},
        registry=registry,
        endpoint_config=WebsocketEndpointConfig(),
    )

    assert calls == ["Kitchen"]
    assert result["payload"]["action"] == "set_device_name"
    assert fake_remote_sync.published[-1] == {"device_info": {"name": "Kitchen"}}


# Reset contract
def test_remote_reset_request_returns_an_observable_ref(fake_remote_sync):
    """A reset is a command, not a published patch.

    This replaces the test that pinned the old reset payload shape. Through the
    remote-sync interface the call now hands back a ref and publishes nothing:
    the old payload was inert on the wire (the sanitizer dropped its empty games
    list) and its apply path is gone.
    """
    ref = fake_remote_sync.request_device_reset()

    assert ref
    assert fake_remote_sync.ref_status(ref) == OUTCOME_PENDING

    fake_remote_sync.ack(ref)

    assert fake_remote_sync.ref_status(ref) == OUTCOME_ACKED
    assert fake_remote_sync.published == []


def test_fake_remote_sync_satisfies_the_port(fake_remote_sync):
    """The fake stands in for the real port, so it must match its surface.

    `RemoteSyncPort` is runtime_checkable, so this pins the fake to the port's
    member names: a method renamed on one side only fails here rather than
    silently testing a transport the production code cannot use.
    """
    assert isinstance(fake_remote_sync, RemoteSyncPort)
