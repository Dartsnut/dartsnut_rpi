"""Frame pacing of the main display loop.

The loop used to sleep 1/30 at the top of each iteration and then do its work, so
the real period was 33.3 ms plus that work. Measured on a device that came out at
~26.8 FPS for a loop claiming 30, and the gap widened as a frame got heavier.
"""
from __future__ import annotations

import pytest

from runtime.display_loop import (
    FRAME_INTERVAL_SECONDS,
    _advance_frame_deadline,
    _sleep_until,
)


def test_interval_is_thirty_fps():
    assert FRAME_INTERVAL_SECONDS == pytest.approx(1 / 30)


def test_deadline_advances_one_frame_while_on_schedule():
    deadline = 1000.0
    now = 1000.0
    nxt = _advance_frame_deadline(deadline, now)
    assert nxt == pytest.approx(deadline + FRAME_INTERVAL_SECONDS)


def test_work_does_not_stretch_the_period():
    """The whole bug: a frame's own work used to be added to its period.

    Simulate 300 frames of 4 ms work. With a fixed sleep each frame takes
    33.3 + 4 ms (26.8 FPS); paced to a deadline the loop finishes 300 frames in
    exactly 300 intervals.
    """
    work = 0.004
    deadline = 0.0
    now = 0.0
    for _ in range(300):
        now += work                      # do the frame's work
        deadline = _advance_frame_deadline(deadline, now)
        now = max(now, deadline)         # sleep until the deadline
    assert now == pytest.approx(300 * FRAME_INTERVAL_SECONDS)
    # 300 frames in 300 intervals is 30 FPS, not the 26.8 the old loop reached.
    assert now < 300 * (FRAME_INTERVAL_SECONDS + work)


def test_overrun_re_anchors_instead_of_building_a_backlog():
    """A frame slower than the interval must not leave the deadline in the past."""
    deadline = 0.0
    now = 0.5                            # 500 ms late, far beyond one frame
    nxt = _advance_frame_deadline(deadline, now)
    assert nxt == pytest.approx(now)


def test_no_catch_up_burst_after_a_stall():
    """One long stall is followed by normal frames, not a burst of them."""
    deadline = 0.0
    now = 2.0
    deadline = _advance_frame_deadline(deadline, now)   # re-anchored to 2.0
    assert deadline == pytest.approx(2.0)
    # The next frame is a full interval later, so nothing is owed.
    for _ in range(5):
        now = deadline
        deadline = _advance_frame_deadline(deadline, now)
        assert deadline - now == pytest.approx(FRAME_INTERVAL_SECONDS)


def test_sleep_until_returns_immediately_for_a_past_deadline():
    """A late frame must not sleep at all, and must never sleep a negative time."""
    import time as real_time

    before = real_time.monotonic()
    _sleep_until(before - 10.0)
    assert real_time.monotonic() - before < 0.05


def test_sleep_until_waits_for_a_future_deadline():
    import time as real_time

    before = real_time.monotonic()
    _sleep_until(before + 0.05)
    assert real_time.monotonic() - before >= 0.04
