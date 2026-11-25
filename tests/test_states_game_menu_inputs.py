import time

import states.game as sgame
import states.menu as smenu
from states.game import GameSelectState, InGameState
from states.menu import MenuState


class _Proc:
    def __init__(self):
        self.signals = []

    def poll(self):
        return None

    def send_signal(self, sig):
        self.signals.append(sig)


class _Ctx:
    def __init__(self):
        self.game_list = [{"id": "g1", "preview": [bytearray(128 * 128 * 3)]}]
        self.game_index = 0
        self.game_preview_index = 0
        self.page_tick = time.time()
        self.game = None
        self.pages = []
        self.current_button_state = {}
        self.transitions = []
        self.reload_conf = False
        self.trigger_dim_check = False
        self.status_calls = []
        self.proc = _Proc()

        self.term_game_process = lambda _g: None
        self.term_widget_processes = lambda _p: None
        self.start_game_process = lambda _gid, _ctx: {"process": self.proc, "game_id": "g1"}
        self.set_game_status = lambda gid, st: self.status_calls.append((gid, st))
        self.get_device_info = lambda: {}
        self.setting_select_index = 0

    def transition_to(self, state):
        self.transitions.append(type(state).__name__)


def test_menu_input_wrap_and_home_transition(monkeypatch):
    monkeypatch.setattr(smenu, "is_pixelboard_device", lambda: False)
    ctx = _Ctx()
    ctx.menu_select_index = 0
    ctx.pages = [{"uuid": "x"}]
    state = MenuState()

    state.handle_input(ctx, {"btn_left": True})
    assert ctx.menu_select_index == 2
    state.handle_input(ctx, {"btn_right": True})
    assert ctx.menu_select_index == 0

    state.handle_input(ctx, {"btn_home": True})
    assert ctx.transitions[-1] == "WidgetState"


def test_menu_settings_entry_lands_on_the_first_selectable_row(monkeypatch):
    import states.settings as ssettings

    monkeypatch.setattr(smenu, "is_pixelboard_device", lambda: False)
    ctx = _Ctx()
    ctx.menu_select_index = 2
    # Stale leftovers from a previous visit must not survive re-entry.
    ctx.setting_select_index = 0
    state = MenuState()

    state.handle_input(ctx, {"btn_a": True})

    assert ctx.transitions[-1] == "SettingsState"
    assert ctx.setting_select_index == ssettings.SETTINGS_FIRST_SELECTABLE_INDEX
    assert ctx.setting_select_index == ssettings.SETTINGS_VOLUME_INDEX

def test_game_select_input_wrap_and_start_transition():
    ctx = _Ctx()
    state = GameSelectState()

    state.handle_input(ctx, {"btn_left": True})
    assert ctx.game_index == 0

    state.handle_input(ctx, {"btn_right": True})
    assert ctx.game_index == 0

    state.handle_input(ctx, {"btn_a": True})
    assert ctx.transitions[-1] == "InGameState"
    assert ctx.status_calls[-1] == ("g1", "playing")


def test_game_select_btn_b_transitions_to_menu():
    ctx = _Ctx()
    state = GameSelectState()

    state.handle_input(ctx, {"btn_b": True})

    assert ctx.transitions[-1] == "MenuState"


def test_game_select_sets_reload_conf_when_start_fails():
    ctx = _Ctx()
    ctx.start_game_process = lambda _gid, _ctx: None
    state = GameSelectState()

    state.handle_input(ctx, {"btn_a": True})

    assert ctx.reload_conf is True


def test_ingame_home_opens_overlay_and_overlay_b_ends_game(monkeypatch):
    monkeypatch.setattr(sgame, "is_pixelboard_device", lambda: False)
    ctx = _Ctx()
    state = InGameState()
    ctx.game = {"process": ctx.proc, "game_id": "g1"}

    # HOME on PixelDart pauses process and opens pause overlay.
    state.handle_input(ctx, {"btn_home": True})
    assert state.is_showing_exit_game_overlay(ctx) is True
    assert ctx.proc.signals, "expected SIGSTOP signal"

    # B in overlay ends game and returns to menu.
    state.handle_input(ctx, {"btn_b": True})
    assert ctx.game is None
    assert ctx.transitions[-1] == "MenuState"
    assert ctx.status_calls[-1] == ("g1", "ready")


class _Display:
    def __init__(self):
        self.frames = []
        self.presents = 0

    def update_frame_buffer(self, frame):
        self.frames.append(frame)

    def present(self):
        self.presents += 1


def test_game_select_shows_loading_before_pico8_start(monkeypatch):
    ctx = _Ctx()
    ctx.game_list = [{"id": "pico8", "preview": [bytearray(128 * 128 * 3)]}]
    ctx.display = _Display()
    monkeypatch.setattr(sgame.assets, "create_loading_image", lambda: "loading-frame")
    seen = []

    def _start(gid, _ctx):
        seen.append((gid, list(ctx.display.frames), ctx.display.presents))
        return {"process": ctx.proc, "game_id": gid}

    ctx.start_game_process = _start
    GameSelectState().handle_input(ctx, {"btn_a": True})

    assert seen == [("pico8", ["loading-frame"], 1)]
    assert ctx.transitions[-1] == "InGameState"
    assert ctx.status_calls[-1] == ("pico8", "playing")


def test_game_select_does_not_paint_loading_for_other_games():
    ctx = _Ctx()
    ctx.display = _Display()
    GameSelectState().handle_input(ctx, {"btn_a": True})

    assert ctx.display.frames == []


def test_game_select_stays_on_the_picker_while_a_setup_runs(monkeypatch):
    """A pending install or reset relaunches itself; the picker must not advance."""
    ctx = _Ctx()
    ctx.display = _Display()
    monkeypatch.setattr(sgame.assets, "create_loading_image", lambda: "loading-frame")
    ctx.start_game_process = lambda _gid, _ctx: {"game_id": "g1", "runtime_setup_pending": True}

    GameSelectState().handle_input(ctx, {"btn_a": True})

    assert ctx.display.frames == ["loading-frame"]
    assert ctx.transitions == []
    assert ctx.game is None
