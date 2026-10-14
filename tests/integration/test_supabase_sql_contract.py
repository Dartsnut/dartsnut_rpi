from __future__ import annotations

import os
import uuid

import pytest
import requests


pytestmark = pytest.mark.contract


def _require_contract_env() -> tuple[str, str]:
    if os.getenv("RUN_SUPABASE_CONTRACT") != "1":
        pytest.skip("Set RUN_SUPABASE_CONTRACT=1 to run contract tests")
    url = os.getenv("SUPABASE_URL", "").rstrip("/")
    key = os.getenv("SUPABASE_KEY") or os.getenv("SUPABASE_ANON_KEY") or ""
    if not url or not key:
        pytest.skip("SUPABASE_URL and SUPABASE_KEY/SUPABASE_ANON_KEY are required")
    return url, key


def test_apply_remote_device_patch_merges_and_sets_source():
    base_url, api_key = _require_contract_env()
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    device_id = f"ITEST-{uuid.uuid4()}"

    rpc_url = f"{base_url}/rest/v1/rpc/apply_remote_device_patch"
    row_url = f"{base_url}/rest/v1/remote_devices"

    first = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {"brightness": 7},
            "p_full": False,
            "p_source": "integration_test",
        },
        timeout=15,
    )
    assert first.status_code in (200, 201), first.text

    second = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {"volume": 25},
            "p_full": False,
            "p_source": "integration_test",
        },
        timeout=15,
    )
    assert second.status_code in (200, 201), second.text

    query = requests.get(
        row_url,
        headers=headers,
        params={"device_id": f"eq.{device_id}", "select": "state,last_update_source"},
        timeout=15,
    )
    assert query.status_code == 200, query.text
    rows = query.json()
    assert len(rows) == 1
    row = rows[0]
    assert row["state"]["brightness"] == 7
    assert row["state"]["volume"] == 25
    assert row["last_update_source"] == "integration_test"


def test_apply_remote_device_patch_preserves_legacy_games_replace_behavior():
    base_url, api_key = _require_contract_env()
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    device_id = f"ITEST-GAMES-LEGACY-{uuid.uuid4()}"
    rpc_url = f"{base_url}/rest/v1/rpc/apply_remote_device_patch"
    row_url = f"{base_url}/rest/v1/remote_devices"

    seed = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {
                "games": [
                    {"id": "g1", "status": "ready", "version": "1"},
                    {"id": "g2", "status": "ready", "version": "1"},
                ]
            },
            "p_full": False,
            "p_source": "integration_test",
        },
        timeout=15,
    )
    assert seed.status_code in (200, 201), seed.text

    partial = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {
                "games": [{"id": "g1", "status": "playing", "version": "1"}]
            },
            "p_full": False,
            "p_source": "integration_test",
        },
        timeout=15,
    )
    assert partial.status_code in (200, 201), partial.text

    query = requests.get(
        row_url,
        headers=headers,
        params={"device_id": f"eq.{device_id}", "select": "state"},
        timeout=15,
    )
    assert query.status_code == 200, query.text
    games = query.json()[0]["state"]["games"]
    assert games == [{"id": "g1", "status": "playing", "version": "1"}]


def test_apply_remote_device_patch_v2_updates_existing_games_only_and_filters_fields():
    base_url, api_key = _require_contract_env()
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    device_id = f"ITEST-GAMES-{uuid.uuid4()}"
    rpc_url = f"{base_url}/rest/v1/rpc/apply_remote_device_patch_v2"
    row_url = f"{base_url}/rest/v1/remote_devices"

    seed = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {
                "games": [
                    {"id": "g1", "name": "Game One", "status": "ready", "version": "1"},
                    {"id": "g2", "status": "ready", "version": "1"},
                ],
                "device_info": {"id": device_id, "name": "Remote Name"},
                "dim_window": {"dim_window_enabled": True},
            },
            "p_full": True,
            "p_source": "integration_test",
        },
        timeout=15,
    )
    assert seed.status_code in (200, 201), seed.text

    partial = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {
                "games": [
                    {
                        "id": "g1",
                        "name": "Mutated Name",
                        "status": "playing",
                        "version": "2",
                    },
                    {"id": "g3", "status": "ready", "version": "1"},
                ],
                "device_info": {"id": device_id, "name": "Local Name"},
                "dim_window": {"dim_window_enabled": False},
                "latency": 123,
            },
            "p_full": False,
            "p_source": "integration_test",
        },
        timeout=15,
    )
    assert partial.status_code in (200, 201), partial.text

    query = requests.get(
        row_url,
        headers=headers,
        params={"device_id": f"eq.{device_id}", "select": "state"},
        timeout=15,
    )
    assert query.status_code == 200, query.text
    games = {g["id"]: g for g in query.json()[0]["state"]["games"]}
    assert set(games) == {"g1", "g2"}
    assert games["g1"]["status"] == "playing"
    assert games["g1"]["version"] == "2"
    assert games["g1"]["name"] == "Game One"
    assert games["g2"]["status"] == "ready"
    state = query.json()[0]["state"]
    assert state["device_info"] == {"id": device_id, "name": "Remote Name"}
    assert state["dim_window"] == {"dim_window_enabled": True}
    assert state["latency"] == 123


def test_apply_remote_device_patch_v2_partial_does_not_create_missing_row():
    base_url, api_key = _require_contract_env()
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    device_id = f"ITEST-PARTIAL-FIRST-{uuid.uuid4()}"
    rpc_url = f"{base_url}/rest/v1/rpc/apply_remote_device_patch_v2"
    row_url = f"{base_url}/rest/v1/remote_devices"

    partial = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {
                "ssid": "Dartsnut",
                "ip_address": "192.168.31.37",
                "device_updated_at": "2026-06-24T05:49:06Z",
            },
            "p_full": False,
            "p_source": "supabase_bridge",
        },
        timeout=15,
    )
    assert partial.status_code in (200, 201, 204), partial.text

    query = requests.get(
        row_url,
        headers=headers,
        params={"device_id": f"eq.{device_id}", "select": "state"},
        timeout=15,
    )
    assert query.status_code == 200, query.text
    assert query.json() == []

    full = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {
                "volume": 50,
                "brightness": 4,
                "games": [{"id": "g1", "status": "ready", "version": "1"}],
            },
            "p_full": True,
            "p_source": "supabase_bridge",
        },
        timeout=15,
    )
    assert full.status_code in (200, 201), full.text

    query = requests.get(
        row_url,
        headers=headers,
        params={"device_id": f"eq.{device_id}", "select": "state"},
        timeout=15,
    )
    assert query.status_code == 200, query.text
    assert query.json()[0]["state"]["games"] == [
        {"id": "g1", "status": "ready", "version": "1"}
    ]


def test_apply_remote_device_patch_v2_tracks_rough_bridge_uptime():
    base_url, api_key = _require_contract_env()
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    device_id = f"ITEST-UPTIME-{uuid.uuid4()}"
    rpc_url = f"{base_url}/rest/v1/rpc/apply_remote_device_patch_v2"
    uptime_url = f"{base_url}/rest/v1/device_uptime"
    remote_url = f"{base_url}/rest/v1/remote_devices"

    first = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {"brightness": 70},
            "p_full": True,
            "p_source": "supabase_bridge_init",
        },
        timeout=15,
    )
    assert first.status_code in (200, 201), first.text

    def read_uptime() -> dict:
        response = requests.get(
            uptime_url,
            headers=headers,
            params={"device_id": f"eq.{device_id}", "select": "online_seconds,last_seen_at"},
            timeout=15,
        )
        assert response.status_code == 200, response.text
        rows = response.json()
        assert len(rows) == 1
        return rows[0]

    initial = read_uptime()
    assert initial["online_seconds"] == 0

    direct_write = requests.patch(
        uptime_url,
        headers={**headers, "Prefer": "return=representation"},
        params={"device_id": f"eq.{device_id}"},
        json={"online_seconds": 999999, "last_seen_at": "2099-01-01T00:00:00Z"},
        timeout=15,
    )
    assert direct_write.status_code in (401, 403), direct_write.text

    second = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {"brightness": 71},
            "p_full": False,
            "p_source": "supabase_bridge",
        },
        timeout=15,
    )
    assert second.status_code in (200, 201), second.text
    counted = read_uptime()
    assert counted["online_seconds"] == 0

    immediate_retry = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {"brightness": 71},
            "p_full": False,
            "p_source": "supabase_bridge",
        },
        timeout=15,
    )
    assert immediate_retry.status_code in (200, 201), immediate_retry.text
    after_retry = read_uptime()
    assert 0 <= after_retry["online_seconds"] - counted["online_seconds"] <= 5

    second_heartbeat = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {"brightness": 72},
            "p_full": False,
            "p_source": "supabase_bridge_heartbeat",
        },
        timeout=15,
    )
    assert second_heartbeat.status_code in (200, 201), second_heartbeat.text
    after_stale_gap = read_uptime()
    assert 0 <= after_stale_gap["online_seconds"] - after_retry["online_seconds"] <= 5

    # Non-bridge writes preserve state behavior but do not change uptime.
    app_write = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {"volume": 25},
            "p_full": False,
            "p_source": "mobile_app_test",
        },
        timeout=15,
    )
    assert app_write.status_code in (200, 201), app_write.text
    after_app = read_uptime()
    assert after_app["online_seconds"] == after_stale_gap["online_seconds"]

    state_query = requests.get(
        remote_url,
        headers=headers,
        params={"device_id": f"eq.{device_id}", "select": "state,last_update_source"},
        timeout=15,
    )
    assert state_query.status_code == 200, state_query.text
    state = state_query.json()[0]
    assert state["state"]["brightness"] == 72
    assert state["state"]["volume"] == 25
    assert state["last_update_source"] == "mobile_app_test"


def test_remote_device_commands_table_contract():
    base_url, api_key = _require_contract_env()
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    device_id = f"ITEST-CMD-{uuid.uuid4()}"
    row_url = f"{base_url}/rest/v1/remote_device_commands"

    inserted = requests.post(
        row_url,
        headers={**headers, "Prefer": "return=representation"},
        json={"device_id": device_id},
        timeout=15,
    )
    assert inserted.status_code in (200, 201), inserted.text
    row = inserted.json()[0]
    assert row["device_id"] == device_id
    assert row["command"] == ""
    assert row["command_token"] == ""
    assert row["running_command_token"] == ""
    assert row["started_at"] is None
    assert row["stop_requested_at"] is None
    assert row["status_code"] is None
    assert row["log_filename"] == ""
    assert row["last_update_source"] == ""
    assert row["updated_at"]

    updated = requests.patch(
        row_url,
        headers={**headers, "Prefer": "return=representation"},
        params={"device_id": f"eq.{device_id}"},
        json={
            "command": "ls",
            "command_token": "cmd-token-1",
            "stop_requested_at": "2026-07-08T01:02:03Z",
            "last_update_source": "integration_test",
        },
        timeout=15,
    )
    assert updated.status_code in (200, 204), updated.text

    query = requests.get(
        row_url,
        headers=headers,
        params={
            "device_id": f"eq.{device_id}",
            "select": "command,command_token,running_command_token,started_at,stop_requested_at,status_code,log_filename,last_update_source,updated_at",
        },
        timeout=15,
    )
    assert query.status_code == 200, query.text
    rows = query.json()
    assert len(rows) == 1
    assert rows[0]["command"] == "ls"
    assert rows[0]["command_token"] == "cmd-token-1"
    assert rows[0]["running_command_token"] == ""
    assert rows[0]["started_at"] is None
    assert rows[0]["stop_requested_at"].startswith("2026-07-08T01:02:03")
    assert rows[0]["last_update_source"] == "integration_test"

def test_apply_remote_device_patch_v3_removes_only_requested_game():
    base_url, api_key = _require_contract_env()
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    device_id = f"ITEST-GAMES-REMOVE-{uuid.uuid4()}"
    rpc_url = f"{base_url}/rest/v1/rpc/apply_remote_device_patch_v3"
    row_url = f"{base_url}/rest/v1/remote_devices"

    seed = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {
                "games": [
                    {"id": "g-remove", "status": "ready", "version": "1"},
                    {"id": "g-keep", "status": "ready", "version": "1"},
                ]
            },
            "p_full": True,
            "p_source": "supabase_bridge",
            "p_user_id": None,
        },
        timeout=15,
    )
    assert seed.status_code in (200, 201), seed.text

    removal = requests.post(
        rpc_url,
        headers=headers,
        json={
            "p_device_id": device_id,
            "p_patch": {"games": [{"id": "g-remove", "status": "removed"}]},
            "p_full": False,
            "p_source": "supabase_bridge",
            "p_user_id": None,
        },
        timeout=15,
    )
    assert removal.status_code in (200, 201), removal.text

    query = requests.get(
        row_url,
        headers=headers,
        params={"device_id": f"eq.{device_id}", "select": "state"},
        timeout=15,
    )
    assert query.status_code == 200, query.text
    assert query.json()[0]["state"]["games"] == [
        {"id": "g-keep", "status": "ready", "version": "1"}
    ]



# The standard twelve, pinned in the same order the reset function defines them.
# Duplicated here on purpose: the point of the contract is that a future
# migration cannot silently change what a reset produces.
EXPECTED_RESET_GAMES = [
    {"id": "01dartgame", "version": "1.0.6", "status": "downloading"},
    {"id": "colorbuster", "version": "1.0.3", "status": "downloading"},
    {"id": "aroundtheworld", "version": "0.4.3", "status": "downloading"},
    {"id": "savingthehostage", "version": "1.0.4", "status": "downloading"},
    {"id": "flipdarts", "version": "0.1.3", "status": "downloading"},
    {"id": "cricket", "version": "1.0.4", "status": "downloading"},
    {"id": "toydarts", "version": "1.0.2", "status": "downloading"},
    {"id": "tictactoe", "version": "0.4.3", "status": "downloading"},
    {"id": "cubecrush", "version": "1.0.3", "status": "downloading"},
    {"id": "minigolf", "version": "0.1.2", "status": "downloading"},
    {"id": "12draw", "version": "0.4.4", "status": "downloading"},
    {"id": "splashgame", "version": "1.0.1", "status": "downloading"},
]


def test_reset_remote_device_applies_deltas_and_preserves_untouched_keys():
    base_url, api_key = _require_contract_env()
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    device_id = f"ITEST-RESET-{uuid.uuid4()}"
    reset_url = f"{base_url}/rest/v1/rpc/reset_remote_device"
    row_url = f"{base_url}/rest/v1/remote_devices"

    # Every key the reset does not name, plus a stale game absent from the twelve
    # so the replace-not-merge property is observable.
    seeded = {
        "device_info": {
            "id": device_id,
            "sn": "SN-RESET-1",
            "model": "PixelDart",
            "hardware_version": "2.1",
            "name": "Den",
        },
        "firmware": {"version": "2.1.0", "update": True},
        "bluetooth": {"controllers": [{"mac": "AA:BB:CC:DD:EE:FF"}], "is_scan": False},
        "time_zone": "Asia/Taipei",
        "brightness": 7,
        "volume": 42,
        "dim_window": {"dim_window_enabled": True, "dim_level": 10},
        "latency": 123,
        "rssi": "-56",
        "pages": [{"id": "page-1", "widgets": []}],
        "games": [
            {"id": "stale-game", "status": "playing", "version": "9.9.9"},
            {"id": "01dartgame", "status": "ready", "version": "0.0.1"},
        ],
        "user": {"token": "stale-token", "id": "user-1"},
    }
    seed = requests.post(
        row_url,
        headers={**headers, "Prefer": "return=representation"},
        json={
            "device_id": device_id,
            "state": seeded,
            "last_update_source": "integration_test",
        },
        timeout=15,
    )
    assert seed.status_code in (200, 201), seed.text

    reset = requests.post(
        reset_url,
        headers=headers,
        json={"p_device_id": device_id},
        timeout=15,
    )
    assert reset.status_code in (200, 201, 204), reset.text

    query = requests.get(
        row_url,
        headers=headers,
        params={"device_id": f"eq.{device_id}", "select": "state,last_update_source"},
        timeout=15,
    )
    assert query.status_code == 200, query.text
    rows = query.json()
    assert len(rows) == 1
    state = rows[0]["state"]

    # The three things the reset names.
    assert state["pages"] == []
    assert state["games"] == EXPECTED_RESET_GAMES

    # The token must be an object whose token is null, never a JSON null. A bare
    # null is ignored by the device's token-cache updater and the cached token
    # file would survive the reset, so assert the container as well as the value.
    assert isinstance(state["user"], dict)
    assert "token" in state["user"]
    assert state["user"]["token"] is None

    # Games are replaced wholesale, not merged by id: the stale entry is gone and
    # the pre-existing 01dartgame entry was overwritten at the pinned version.
    assert [g["id"] for g in state["games"]] == [g["id"] for g in EXPECTED_RESET_GAMES]
    assert [g for g in state["games"] if g["id"] == "01dartgame"] == [
        {"id": "01dartgame", "version": "1.0.6", "status": "downloading"}
    ]

    # The load-bearing negative assertion: everything the reset does not name
    # survives unchanged. A regression to a full replace fails here first.
    assert state["device_info"] == seeded["device_info"]
    assert state["firmware"] == seeded["firmware"]
    assert state["bluetooth"] == seeded["bluetooth"]
    assert state["time_zone"] == seeded["time_zone"]
    assert state["brightness"] == seeded["brightness"]
    assert state["volume"] == seeded["volume"]
    assert state["dim_window"] == seeded["dim_window"]
    assert state["latency"] == seeded["latency"]
    assert state["rssi"] == seeded["rssi"]

    # The reset is attributed to the firmware boot-time source: the one source the
    # bridge's echo filter passes through unconditionally.
    assert rows[0]["last_update_source"] == "supabase_bridge_init"


def test_reset_remote_device_without_existing_row_writes_nothing():
    # Pinned behaviour, deliberate: a reset for a device id with no row returns
    # null and creates nothing. A reset must not invent a device, and a partial row
    # would leave a half-provisioned device that the boot-time identity patch could
    # never reconcile. This matches apply_remote_device_patch_v2/v3, which also
    # treat a missing row as a no-op. The call is still accounted as presence,
    # which is why this test does not assert on device_uptime.
    base_url, api_key = _require_contract_env()
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    device_id = f"ITEST-RESET-MISSING-{uuid.uuid4()}"
    reset_url = f"{base_url}/rest/v1/rpc/reset_remote_device"
    row_url = f"{base_url}/rest/v1/remote_devices"

    reset = requests.post(
        reset_url,
        headers=headers,
        json={"p_device_id": device_id},
        timeout=15,
    )
    assert reset.status_code in (200, 201, 204), reset.text
    # The function returns NULL, and that is the contract: PostgREST serialises
    # a NULL composite as an all-null object rather than a bare JSON null, so
    # assert every returned column is null. A function that instead inserted a
    # partial row would hand back the row it created and fail here.
    body = reset.json()
    assert body is None or all(value is None for value in body.values())

    query = requests.get(
        row_url,
        headers=headers,
        params={"device_id": f"eq.{device_id}", "select": "state"},
        timeout=15,
    )
    assert query.status_code == 200, query.text
    assert query.json() == []
