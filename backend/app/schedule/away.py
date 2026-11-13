"""Away days: which bookings are affected (S1).

The rule is pure: plain values in, a plain answer out, no database and no
clock. A booking is *affected* when its own `[start, start + minutes)` overlaps
the hours that a live away row blocks on the booking's day.

An away row blocks its own window, or, when it has no times (a whole-session
away day), the session row's own hours. It never blocks "the whole day": a
booking made in extra hours hangs off the same session row but lies outside the
session's hours, so it is correctly not flagged.

Overlap is `engine.overlaps` (half-open; back-to-back is not an overlap).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, time

from app.schedule.engine import overlaps

_LAST_MINUTE = 23 * 60 + 59  # 23:59, the latest end a `time` can hold without wrapping


@dataclass(frozen=True)
class AwayBlock:
    """The hours one away row blocks on one date."""

    day: date
    start: time
    end: time


def blocked_hours(
    row_start: time | None,
    row_end: time | None,
    session_start: time,
    session_end: time,
) -> tuple[time, time]:
    """The hours an away row blocks: its own window, or, with no times, the
    session row's own hours."""
    if row_start is None or row_end is None:
        return session_start, session_end
    return row_start, row_end


def is_affected(day: date, start: time, minutes: int, blocks: Iterable[AwayBlock]) -> bool:
    """True when `[start, start + minutes)` on `day` overlaps any block on that
    day. The booking's end is clipped at 23:59 so a late booking never wraps
    past midnight."""
    end_minute = min(start.hour * 60 + start.minute + minutes, _LAST_MINUTE)
    end = time(end_minute // 60, end_minute % 60)
    return any(b.day == day and overlaps(start, end, b.start, b.end) for b in blocks)
