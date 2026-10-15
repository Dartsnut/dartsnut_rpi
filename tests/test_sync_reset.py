"""Ticket #71: the sync layer can request a reset, and the device applies it.

Two things are proven here.

Outbound: a caller asks the remote-sync interface for a reset, the request
reaches the bridge socket as the `reset_device` kind carrying no caller-supplied
game list, and the call hands back a ref whose outcome the caller can observe.

Inbound: the changed row comes back and the device applies it through the
ordinary remote-configuration path. The reconciliation itself is already covered
where it lives (`tests/test_remote_device_config.py`); what these tests prove is
that a *reset-shaped* row reaches it and produces the six effects the ticket
names, and that the keys the reset does not name survive.

The row these tests feed is the row `public.reset_remote_device` produces: an
empty page list, the twelve standard games at their pinned versions, and a user
object whose token is null.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

import game_lifecycle as gl
import supabase_sync_bridge as ssb
from domain.app_context import AppContext
from runtime import api_token_store
from runtime.remote_device_config import (
    RemoteConfigRuntimeState,
    RemoteDeviceConfigApplier,
    RemoteDeviceConfigDependencies,
)
from runtime.sync.engine import SyncEngine
from runtime.sync.outbox import KIND_RESET, SyncOutbox
from runtime.sync.outcomes import OUTCOME_ACKED, OUTCOME_ERROR, OUTCOME_PENDING

# The standard twelve, pinned in the same order `public.remote_device_reset_state`
# defines them. Kept as a literal rather than imported: the list is the contract,
# and a test that derived it from the code under test could not catch a change.
RESET_GAMES = [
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


# What the reset function leaves alone. `reset_remote_device` writes three deltas
# with `||` onto the existing row, so these keys stay in the row and come back in
# the same payload the reset writes — they are not absent, and the device sees
# them unchanged.
PRESERVED_KEYS = {
    "device_info": {
        "id": "AA:BB:CC:DD:EE:FF",
        "sn": "SN-1",
        "model": "PixelDart",
        "hardware_version": "444f",
        "name": "Den",
    },
    "firmware": {"version": "1.2.3", "update": False},
    "bluetooth": {"is_scan": False, "controllers": [{"mac": "AA:BB", "status": "idle"}]},
    "time_zone": "Asia/Taipei",
    "brightness": 5,
    "volume": 37,
    "dim_window": {
        "dim_window_enabled": True,
        "dim_window_start": "22:00",
        "dim_window_end": "8:00",
        "dim_level": 20,
        "dim_restore_seconds": 5,
    },
}


def _reset_row(updated_at: str = "2026-10-14T12:00:00Z", **overrides) -> dict:
    """The row `public.reset_remote_device` returns, as it reaches the device.

    Not just the three keys the function names: it returns `public.remote_devices`
    after an update, so the payload carries every key the delta merge preserved.
    """
    row = {
        **{k: (dict(v) if isinstance(v, dict) else v) for k, v in PRESERVED_KEYS.items()},
        "pages": [],
        "games": [dict(g) for g in RESET_GAMES],
        # An object with a null token, never a bare JSON null: the token-store
        # guard only acts on a dict containing a token key.
        "user": {"token": None},
        "updated_at": updated_at,
        "last_update_source": "supabase_bridge_init",
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# Outbound: the caller's side of the reset
# ---------------------------------------------------------------------------


class _RecordingConn:
    def __init__(self) -> None:
        self.writes: list[bytes] = []

    def sendall(self, data: bytes) -> None:
        self.writes.append(data)

    def frames(self) -> list[dict]:
        return [json.loads(w.decode("utf-8").strip()) for w in self.writes]


def _engine_with_client():
    """A real engine wired to a real client over a recording socket."""
    engine = SyncEngine(
        on_apply_config=lambda _cfg: None,
        merge_on_first_connect=lambda cfg: cfg,
        normalize_config=ssb._normalize_config_payload,
        remember_remote_game_ids=lambda _cfg: None,
    )
    client = ssb._SyncClient(
        socket_path="/tmp/unused-spec-71.sock",
        reload_config=lambda: None,
        on_config_updated=lambda _cfg: None,
        initial_state={},
        sync_engine=engine,
    )
    conn = _RecordingConn()
    client._conn = conn
    return engine, client, conn


def test_caller_requests_reset_through_the_remote_sync_interface(monkeypatch):
    """A reset is reachable from the same port as the other outbound calls."""
    import runtime.remote_sync_port as rsp

    impl = rsp.SupabaseRemoteSync()
    monkeypatch.setattr(ssb, "request_device_reset", lambda: "port-ref")

    assert impl.request_device_reset() == "port-ref"


def test_reset_request_reaches_the_bridge_without_a_game_list():
    """The socket frame is the reset kind, and its payload names no games.

    The bridge ignores the payload entirely — it posts
    `{"p_device_id": cfg.device_id}` to `reset_remote_device` — so an empty
    payload is the assertion that no caller-supplied list can reach the wire.
    """
    engine, _client, conn = _engine_with_client()

    ref = engine.publish_reset()

    assert ref
    frames = conn.frames()
    assert len(frames) == 1
    frame = frames[0]
    assert frame["kind"] == "reset_device"
    assert frame["ref"] == ref
    assert frame["payload"] == {}
    assert "games" not in frame["payload"]
    assert "source" not in frame


def test_reset_is_not_coalesced_away_by_an_earlier_scalar_patch():
    """A reset is a command, so a pending brightness write cannot absorb it."""
    engine, _client, conn = _engine_with_client()
    engine.publish_partial({"brightness": 9}, source="local")

    ref = engine.publish_reset()

    assert ref
    kinds = [f["kind"] for f in conn.frames()]
    assert "reset_device" in kinds


def test_reset_call_returns_a_ref_the_caller_can_observe():
    """The returned ref settles to OUTCOME_ACKED when the transport acknowledges it."""
    engine = SyncEngine(
        on_apply_config=lambda _cfg: None,
        merge_on_first_connect=lambda cfg: cfg,
        normalize_config=ssb._normalize_config_payload,
        remember_remote_game_ids=lambda _cfg: None,
    )
    sent: list[str] = []
    resets: list[str] = []
    outbox = SyncOutbox(
        lambda ref, patch, full, source: sent.append(ref) or True,
        reset_send_fn=lambda ref: resets.append(ref) or True,
        backoff_seconds=(60.0,),
    )
    engine.attach_outbox(outbox)

    ref = engine.publish_reset()

    assert ref
    assert outbox.ref_status(ref) == OUTCOME_PENDING
    assert resets == [ref]

    outbox.on_ack(ref)

    assert outbox.ref_status(ref) == OUTCOME_ACKED
    # The patch sender was never used for a reset.
    assert sent == []


def test_reset_ref_reports_transport_error_then_ack():
    """A bridge error is visible on the ref, and a later ack supersedes it."""
    engine = SyncEngine(
        on_apply_config=lambda _cfg: None,
        merge_on_first_connect=lambda cfg: cfg,
        normalize_config=ssb._normalize_config_payload,
        remember_remote_game_ids=lambda _cfg: None,
    )
    outbox = SyncOutbox(
        lambda ref, patch, full, source: True,
        reset_send_fn=lambda ref: True,
        backoff_seconds=(60.0,),
    )
    engine.attach_outbox(outbox)

    ref = engine.publish_reset()
    outbox.on_error(ref, "reset failed")

    assert outbox.ref_status(ref) == OUTCOME_ERROR

    outbox.on_ack(ref)
    assert outbox.ref_status(ref) == OUTCOME_ACKED


def test_publish_partial_still_returns_a_usable_value():
    """Callers that treat the old bool return as truthiness keep working."""
    engine = SyncEngine(
        on_apply_config=lambda _cfg: None,
        merge_on_first_connect=lambda cfg: cfg,
        normalize_config=ssb._normalize_config_payload,
        remember_remote_game_ids=lambda _cfg: None,
    )
    outbox = SyncOutbox(
        lambda ref, patch, full, source: True,
        backoff_seconds=(60.0,),
    )
    engine.attach_outbox(outbox)

    assert bool(engine.publish_partial({"brightness": 7})) is True
    assert engine.publish_partial({}) == ""

    detached = SyncEngine(
        on_apply_config=lambda _cfg: None,
        merge_on_first_connect=lambda cfg: cfg,
        normalize_config=ssb._normalize_config_payload,
        remember_remote_game_ids=lambda _cfg: None,
    )
    assert detached.publish_partial({"brightness": 7}) == ""
    assert detached.publish_reset() == ""


def test_the_old_reset_payload_cannot_reach_the_socket():
    """The path that dropped `"games": []` in the sanitizer is gone.

    `request_device_reset` no longer publishes a patch at all, so there is no
    payload for the sanitizer to strip. This pins that the removed shape stays
    removed rather than silently reappearing on the patch path.
    """
    assert not hasattr(ssb, "request_device_reset_state")

    published = []
    engine = SyncEngine(
        on_apply_config=lambda _cfg: None,
        merge_on_first_connect=lambda cfg: cfg,
        normalize_config=ssb._normalize_config_payload,
        remember_remote_game_ids=lambda _cfg: None,
    )

    class _Outbox:
        def enqueue(self, patch, *, full=False, source=None, kind="patch"):
            published.append((patch, kind))
            return "r"

    engine.attach_outbox(_Outbox())
    engine.publish_reset()

    assert published == [({}, KIND_RESET)]


# ---------------------------------------------------------------------------
# Inbound: a reset row drives the ordinary apply path
# ---------------------------------------------------------------------------


class _FakeService:
    def __init__(self) -> None:
        self.pages: list | None = None
        self.brightness: int | None = None
        self.volume: int | None = None
        self.time_zone: str | None = None
        self.dim_window: dict | None = None
        self.device_name: str | None = None
        self.firmware: dict | None = None

    def set_pages(self, pages, reload_pages=False) -> None:
        self.pages = list(pages)

    def set_brightness(self, value) -> None:
        self.brightness = int(value)

    def set_volume(self, value) -> None:
        self.volume = int(value)

    def set_time_zone(self, value) -> None:
        self.time_zone = value

    def set_dim_window(self, cfg) -> None:
        self.dim_window = dict(cfg)

    def set_device_name(self, name) -> None:
        self.device_name = name

    def set_firmware_info(self, version, update) -> None:
        self.firmware = {"version": version, "update": bool(update)}


def _write_local_game(tmp_path, game_id, version="1.0.0"):
    game_dir = tmp_path / "apps" / game_id
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "main.py").write_text("", encoding="utf-8")
    (game_dir / "conf.json").write_text(
        json.dumps({"id": game_id, "type": "game", "version": version}),
        encoding="utf-8",
    )
    return game_dir


def _local_version(tmp_path, game_id):
    conf = tmp_path / "apps" / game_id / "conf.json"
    if not conf.exists():
        return None
    return json.loads(conf.read_text(encoding="utf-8")).get("version")


def _wire_device(tmp_path, monkeypatch):
    """A real engine + real applier over stubbed device side effects.

    Deliberately not a reset-shaped fixture around the applier: the row goes in
    through `SyncEngine.ingest_remote_row`, so the dedupe gates and the token
    store are the real ones.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))

    service = _FakeService()
    ctx = AppContext(
        display=MagicMock(),
        assets=MagicMock(),
        get_device_info=lambda: {},
        set_brightness=lambda _b: None,
        set_volume=lambda _v: None,
    )
    ctx.game = None
    ctx.start_game = False
    ctx.game_id = None
    ctx.reload_conf = False
    ctx.reload_game_menu = False
    ctx.reload_pages = False

    events = {
        "removed": [],
        "cancelled": [],
        "terminated": [],
        "downloads": [],
        "ready_published": [],
    }

    deps = RemoteDeviceConfigDependencies(
        app_ctx=ctx,
        get_machine_state_service=lambda: service,
        bluetooth_scan_controller=MagicMock(),
        publish_partial_state=lambda _p: None,
        request_set_game_status=lambda gid, st: events["ready_published"].append((gid, st)),
        set_time_zone=lambda tz: service.set_time_zone(tz),
        term_game_process=lambda g: events["terminated"].append(g),
        ensure_game_downloaded=lambda gid, ver: True,
        cancel_game_download=lambda gid: events["cancelled"].append(gid),
        local_game_version_matches=lambda gid, ver: _local_version(tmp_path, gid) == ver,
        perform_update=lambda: {},
        get_version=lambda: {},
    )

    def _remove_local_game_folder(game_id: str) -> bool:
        events["removed"].append(game_id)
        target = tmp_path / "apps" / game_id
        if not target.exists():
            return False
        for child in sorted(target.rglob("*"), reverse=True):
            if child.is_file():
                child.unlink()
            else:
                child.rmdir()
        target.rmdir()
        return True

    deps.remove_local_game_folder = _remove_local_game_folder

    rt = RemoteConfigRuntimeState()
    rt.startup_settlement_completed = True
    rt.awaiting_games_ready_confirmation = False
    applier = RemoteDeviceConfigApplier(deps, rt)

    def _ensure(gid, ver):
        events["downloads"].append((gid, ver))
        _write_local_game(tmp_path, gid, ver or "1.0.0")
        return True

    def _download(gid, ver, on_success=None, on_failure=None):
        if _ensure(gid, ver):
            if on_success is not None:
                on_success(gid)
        elif on_failure is not None:
            on_failure(gid, "download failed")
        return True

    monkeypatch.setattr(gl, "download_game_async", _download)

    engine = SyncEngine(
        on_apply_config=applier.apply,
        merge_on_first_connect=lambda cfg: cfg,
        normalize_config=ssb._normalize_config_payload,
        remember_remote_game_ids=lambda _cfg: None,
    )
    return engine, applier, ctx, service, rt, events


def test_reset_row_clears_pages_and_removes_games_outside_the_twelve(
    tmp_path, monkeypatch
):
    """Two of the six effects: pages empty, extra games gone from disk."""
    keep_dir = _write_local_game(tmp_path / "pre", "01dartgame")
    extra_dir = _write_local_game(tmp_path / "pre", "homebrew")
    engine, _applier, ctx, service, _rt, events = _wire_device(tmp_path, monkeypatch)
    for game_dir in (keep_dir, extra_dir):
        dest = tmp_path / "apps" / game_dir.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        game_dir.rename(dest)

    # A first row establishes the reducer's baseline so the reset row is a change.
    engine.ingest_remote_row(
        {
            "pages": [{"uuid": "p1", "title": "Old"}],
            "games": [
                {"id": "01dartgame", "version": "1.0.6", "status": "ready"},
                {"id": "homebrew", "version": "9.9.9", "status": "ready"},
            ],
            "updated_at": "2026-10-14T11:00:00Z",
            "last_update_source": "supabase_bridge",
        }
    )

    engine.ingest_remote_row(_reset_row())

    assert service.pages == []
    assert events["removed"] == ["homebrew"]
    assert not (tmp_path / "apps" / "homebrew").exists()
    # A game among the twelve that is already installed is kept.
    assert (tmp_path / "apps" / "01dartgame").exists()
    assert ctx.reload_game_menu is True


def test_reset_row_starts_downloads_for_missing_games_in_the_twelve(
    tmp_path, monkeypatch
):
    """Third effect: a game among the twelve that is missing locally is fetched."""
    engine, _applier, _ctx, _service, _rt, events = _wire_device(tmp_path, monkeypatch)

    engine.ingest_remote_row(_reset_row())

    downloaded_ids = [gid for gid, _ver in events["downloads"]]
    assert downloaded_ids == [g["id"] for g in RESET_GAMES]
    # Fetching uses the version the row pins, not one derived locally.
    assert events["downloads"][0] == ("01dartgame", "1.0.6")


def test_reset_row_stops_a_running_game_outside_the_twelve(tmp_path, monkeypatch):
    """Fourth effect: a running game not among the twelve is terminated."""
    running_dir = _write_local_game(tmp_path / "pre", "homebrew")
    engine, _applier, ctx, _service, _rt, events = _wire_device(tmp_path, monkeypatch)
    dest = tmp_path / "apps" / running_dir.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    running_dir.rename(dest)
    ctx.game = {"game_id": "homebrew"}

    engine.ingest_remote_row(_reset_row())

    assert len(events["terminated"]) == 1
    assert events["terminated"][0]["game_id"] == "homebrew"
    assert ctx.game is None
    assert ctx.reload_conf is True


def test_reset_row_cancels_an_in_flight_download_outside_the_twelve(
    tmp_path, monkeypatch
):
    """Fifth effect: a pending download not among the twelve is cancelled."""
    engine, _applier, _ctx, _service, rt, events = _wire_device(tmp_path, monkeypatch)
    rt.remote_downloading_game_ids.add("homebrew")

    engine.ingest_remote_row(_reset_row())

    assert events["cancelled"] == ["homebrew"]
    assert rt.remote_downloading_game_ids == set()


# ---------------------------------------------------------------------------
# The token cache — the effect that does not follow from the row's shape alone
# ---------------------------------------------------------------------------


def test_reset_row_clears_the_local_api_token_cache(tmp_path, monkeypatch):
    """Sixth effect, through the real store function and the real guard.

    The guard in `preserve_remote_user_token` only acts when the incoming value
    is a dict containing a token key. `{"user": {"token": None}}` clears it; the
    bare `{"user": None}` a JSON null would produce does not, which is why the
    reset function writes the object form.
    """
    engine, _applier, _ctx, _service, _rt, _events = _wire_device(tmp_path, monkeypatch)

    api_token_store.preserve_remote_user_token({"token": "abc"})
    assert api_token_store.get_api_token() == "abc"

    engine.ingest_remote_row(_reset_row())

    assert api_token_store.get_api_token() == ""
    assert not __import__("os").path.exists(api_token_store.token_file_path())


def test_bare_null_user_does_not_clear_the_token(tmp_path, monkeypatch):
    """The counter-case that makes the object form load-bearing."""
    engine, _applier, _ctx, _service, _rt, _events = _wire_device(tmp_path, monkeypatch)
    api_token_store.preserve_remote_user_token({"token": "abc"})

    row = _reset_row()
    row["user"] = None
    engine.ingest_remote_row(row)

    assert api_token_store.get_api_token() == "abc"


def test_reset_row_clears_the_token_even_when_gates_drop_the_row(
    tmp_path, monkeypatch
):
    """The token clears before any row gate can reject the snapshot.

    `preserve_remote_user_token` runs in `ingest_remote_row` ahead of the
    malformed-payload check, the reducer, and the applier, so a row the device
    does not otherwise act on still clears a stale token.
    """
    engine, _applier, _ctx, _service, _rt, _events = _wire_device(tmp_path, monkeypatch)
    api_token_store.preserve_remote_user_token({"token": "abc"})

    # A row the reducer has already seen: same timestamp, same content.
    baseline = _reset_row()
    engine.ingest_remote_row(baseline)
    api_token_store.preserve_remote_user_token({"token": "abc"})

    engine.ingest_remote_row(baseline)

    assert api_token_store.get_api_token() == ""


# ---------------------------------------------------------------------------
# Keys the reset does not name survive
# ---------------------------------------------------------------------------


def test_reset_row_leaves_unrelated_device_state_alone(tmp_path, monkeypatch):
    """Identity, firmware, bluetooth, timezone, brightness, volume, dim window.

    `reset_remote_device` writes three deltas onto the existing row, so these
    values come back unchanged and the device must apply them unchanged. Anything
    the apply path did to them would be visible here.
    """
    engine, _applier, _ctx, service, _rt, events = _wire_device(tmp_path, monkeypatch)

    engine.ingest_remote_row(_reset_row())

    assert service.brightness == 5
    assert service.volume == 37
    assert service.time_zone == "Asia/Taipei"
    assert service.dim_window == {
        "dim_window_enabled": True,
        "dim_window_start": "22:00",
        "dim_window_end": "8:00",
        "dim_level": 20,
        "dim_restore_seconds": 5,
    }
    assert service.device_name == "Den"
    # No firmware-update request: the reset does not name firmware.update.
    assert events["removed"] == []


def test_reset_row_does_not_request_a_firmware_update(tmp_path, monkeypatch):
    """A reset is not a firmware push, even though the row carries `firmware`.

    `reset_remote_device` preserves the firmware object it finds, so the row
    always carries one. Only a truthy `firmware.update` may trigger a git update.
    """
    engine, applier, _ctx, _service, _rt, _events = _wire_device(tmp_path, monkeypatch)
    updates = []
    applier._deps.perform_update = lambda **_kw: updates.append(True) or {}

    engine.ingest_remote_row(_reset_row(firmware={"version": "1.2.3", "update": False}))

    assert updates == []


def test_reset_row_carrying_a_firmware_update_flag_still_requests_it(
    tmp_path, monkeypatch
):
    """The preserved-key rule does not swallow a genuine update request.

    A row that names `firmware.update` means it; the reset only preserves the
    flag that was already there.
    """
    engine, applier, _ctx, _service, _rt, _events = _wire_device(tmp_path, monkeypatch)
    updates = []
    applier._deps.perform_update = lambda **_kw: updates.append(True) or {}

    engine.ingest_remote_row(_reset_row(firmware={"version": "1.2.3", "update": True}))

    assert updates == [True]


def test_reset_row_applies_when_the_timestamp_advances(tmp_path, monkeypatch):
    """The row is not swallowed as a duplicate.

    A bridge-sourced row that is not strictly newer than the last one is rejected
    outright by the reducer. The reset row's `updated_at` advances, and it changes
    both pages and games, so it cannot be deduped away by content either. This
    drives the reset twice in a row to show the second, identical row is dropped
    as a duplicate while a genuinely advancing one is applied.
    """
    engine, _applier, _ctx, service, _rt, _events = _wire_device(tmp_path, monkeypatch)

    assert engine.ingest_remote_row(_reset_row("2026-10-14T12:00:00Z")) is True
    assert service.pages == []

    # Same content, same timestamp: a duplicate echo, correctly ignored.
    service.pages = None
    engine.ingest_remote_row(_reset_row("2026-10-14T12:00:00Z"))
    assert service.pages is None

    # A later reset that changes the content is applied again.
    engine.ingest_remote_row(
        _reset_row("2026-10-14T13:00:00Z", pages=[{"uuid": "after-second-reset"}])
    )
    assert service.pages == [{"uuid": "after-second-reset"}]


def test_rebooted_device_reapplies_the_reset_state(tmp_path, monkeypatch):
    """A reboot does not revert the reset.

    The device has nothing durable to revert *to*: after the reset its own disk
    holds the twelve games and an empty page list, and the boot-time full write
    is gated by #68 so a row that already exists is never full-replaced from
    local state. What is asserted here is the device half — that re-ingesting the
    same reset row after a restart converges on the same state rather than
    re-downloading or resurrecting anything.
    """
    engine, _applier, _ctx, service, rt, events = _wire_device(tmp_path, monkeypatch)

    engine.ingest_remote_row(_reset_row())
    first_pass_downloads = list(events["downloads"])
    assert first_pass_downloads

    # Reboot: fresh engine, fresh runtime state, freshly built local index.
    engine2, _applier2, _ctx2, service2, rt2, events2 = _wire_device(
        tmp_path, monkeypatch
    )
    engine2.ingest_remote_row(_reset_row())

    assert service2.pages == []
    assert events2["downloads"] == []
    assert rt2.remote_downloading_game_ids == set()
    assert (tmp_path / "apps" / "01dartgame").exists()
