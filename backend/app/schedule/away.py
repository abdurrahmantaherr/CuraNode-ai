"""Away days: which bookings are affected (S1).

The rule is pure: plain values in, a plain answer out, no database and no
clock. A booking is *affected* when its own `[start, start + minutes)` overlaps
the hours that a live away row blocks on the booking's day. The reads at the
bottom of the file feed the rule from the database.

An away row blocks its own window, or, when it has no times (a whole-session
away day), the session row's own hours. It never blocks "the whole day": a
booking made in extra hours hangs off the same session row but lies outside the
session's hours, so it is correctly not flagged.

Overlap is `engine.overlaps` (half-open; back-to-back is not an overlap).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..booking.schemas import HELD_STATUSES
from ..booking.slots import to_local
from ..db.models import Appointment, DoctorSchedule, ScheduleException, ScheduleExceptionType
from .engine import overlaps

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


# -- Reads ----------------------------------------------------------------
_AWAY_KINDS = (ScheduleExceptionType.LEAVE, ScheduleExceptionType.EMERGENCY)


async def affected_ids(
    session: AsyncSession, appointments: Sequence[Appointment]
) -> set[uuid.UUID]:
    """The ids among `appointments` that a live away row affects.

    One query for the away rows on the bookings' own sessions and dates, joined to
    their session rows for the session's hours and minutes per patient; none at
    all when no booking is held (`booked` or `checked_in`) on a session. The
    time-of-day test is done here in Python, never in SQL, so it behaves the same
    on SQLite and PostgreSQL.
    """
    held = [
        (appointment, to_local(appointment.slot_start))
        for appointment in appointments
        if appointment.status in HELD_STATUSES and appointment.schedule_id is not None
    ]
    if not held:
        return set()

    rows = await session.execute(
        select(
            ScheduleException.schedule_id,
            ScheduleException.exception_date,
            ScheduleException.start_time.label("row_start"),
            ScheduleException.end_time.label("row_end"),
            DoctorSchedule.start_time.label("session_start"),
            DoctorSchedule.end_time.label("session_end"),
            DoctorSchedule.slot_minutes,
        )
        .join(DoctorSchedule, DoctorSchedule.id == ScheduleException.schedule_id)
        .where(
            ScheduleException.schedule_id.in_({a.schedule_id for a, _ in held}),
            ScheduleException.exception_date.in_({local.date() for _, local in held}),
            ScheduleException.removed_at.is_(None),
            ScheduleException.kind.in_(_AWAY_KINDS),
        )
    )
    blocks: dict[uuid.UUID, list[AwayBlock]] = defaultdict(list)
    minutes: dict[uuid.UUID, int] = {}
    for row in rows:
        start, end = blocked_hours(row.row_start, row.row_end, row.session_start, row.session_end)
        blocks[row.schedule_id].append(AwayBlock(row.exception_date, start, end))
        minutes[row.schedule_id] = row.slot_minutes

    return {
        appointment.id
        for appointment, local in held
        if is_affected(
            local.date(),
            local.time(),
            minutes.get(appointment.schedule_id, 0),
            blocks.get(appointment.schedule_id, ()),
        )
    }


async def booking_is_affected(session: AsyncSession, appointment: Appointment) -> bool:
    """True when a live away row affects this one booking."""
    return appointment.id in await affected_ids(session, [appointment])
