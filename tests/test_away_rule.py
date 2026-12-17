"""S1 T1: the pure away-day rule.

No database and no clock: plain values in, a plain answer out. A booking is
affected when its own `[start, start + minutes)` overlaps the hours an away row
blocks on its day. Whole-session rows block the session's own hours, never the
whole day, so a booking made in extra hours outside the session is not flagged.
"""

from __future__ import annotations

from datetime import date, time

from app.schedule.away import AwayBlock, blocked_hours, is_affected

MON = date(2026, 10, 19)
TUE = date(2026, 10, 20)


def test_a_whole_session_row_blocks_the_sessions_own_hours():
    assert blocked_hours(None, None, time(12), time(18)) == (time(12), time(18))
    assert blocked_hours(time(13), time(14), time(12), time(18)) == (time(13), time(14))


def test_a_booking_inside_a_whole_session_block_is_affected():
    assert is_affected(MON, time(14), 15, [AwayBlock(MON, time(12), time(18))]) is True


def test_a_window_flags_only_overlapping_bookings():
    blocks = [AwayBlock(MON, time(13), time(14))]

    assert is_affected(MON, time(13, 45), 15, blocks) is True
    # 14:00 starts exactly when the block ends: back-to-back is not an overlap.
    assert is_affected(MON, time(14), 15, blocks) is False
    # 12:45 ends exactly when the block starts: also back-to-back.
    assert is_affected(MON, time(12, 45), 15, blocks) is False


def test_a_block_on_another_day_does_not_flag():
    assert is_affected(MON, time(14), 15, [AwayBlock(TUE, time(12), time(18))]) is False


def test_extra_hours_outside_the_sessions_own_hours_are_not_flagged():
    # The away row covers the session's own hours (9-13); the booking at 15:00
    # was made in extra hours that hang off the same session row.
    blocks = [AwayBlock(MON, time(9), time(13))]

    assert is_affected(MON, time(15), 15, blocks) is False


def test_no_blocks_means_not_affected():
    assert is_affected(MON, time(14), 15, []) is False


def test_a_booking_ending_at_the_last_minute_of_the_day_works():
    # 23:50 + 15 minutes would wrap past midnight; the end is clipped to 23:59.
    blocks = [AwayBlock(MON, time(23), time(23, 59))]

    assert is_affected(MON, time(23, 50), 15, blocks) is True
