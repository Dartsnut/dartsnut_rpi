import runtime.remote_sync_port as rsp

from runtime.sync.outcomes import OUTCOME_ACKED


def test_create_default_remote_sync_matches_bridge_availability():
    try:
        import supabase_sync_bridge  # noqa: F401

        expect_bridge = True
    except ImportError:
        expect_bridge = False
    impl = rsp.create_default_remote_sync()
    if expect_bridge:
        assert isinstance(impl, rsp.SupabaseRemoteSync)
    else:
        assert isinstance(impl, rsp.NoOpRemoteSync)


def test_noop_remote_sync_request_methods_are_safe():
    n = rsp.NoOpRemoteSync()
    n.request_set_game_status("g", "ready")
    n.request_set_all_games_ready()
    assert n.request_device_reset() == ""
    n.start_sync_if_available({}, lambda: None, lambda _c: None)
    n.restart_sync({}, lambda: None, lambda _c: None)


def test_noop_remote_sync_has_no_ref_outcome():
    """The no-op queues nothing, so every ref reads as unknowable."""
    n = rsp.NoOpRemoteSync()
    assert n.ref_status("") is None
    assert n.ref_status("anything") is None


def test_supabase_remote_sync_reads_the_ref_outcome_from_the_bridge(monkeypatch):
    """The overlay's only outcome signal is this delegation."""
    seen = []

    class _Bridge:
        @staticmethod
        def reset_ref_status(ref):
            seen.append(ref)
            return OUTCOME_ACKED

    monkeypatch.setattr(rsp, "_ssb", _Bridge)
    assert rsp.SupabaseRemoteSync().ref_status("ref-7") == OUTCOME_ACKED
    assert seen == ["ref-7"]
