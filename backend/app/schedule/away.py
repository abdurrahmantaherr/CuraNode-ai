"""Away days: which bookings are affected (S1).

The rule is pure: plain values in, a plain answer out, no database and no
clock. A booking is *affected* when its own `[start, start + minutes)` overlaps
the hours that a live away row blocks on the booking's day. The reads at the
bottom of the file feed the rule from the database.

An away row blocks its own window, or, when it has no times (a whole-session
away day), the session row's own hours. It never blocks "the whole day": a
booking made in extra hours hangs off the same session row but lies outside the
session's hours, so it is correctly not flagged.

Extra hours may also be added *over* away time (D7 R4): the doctor takes the day
off, then comes in for an hour after all. The extra row hangs off a session row
(often the very one that is away), so a booking in it carries that session's id
and lies inside the session's hours. Such a booking is never affected: a booking
whose start lies inside a live extra window on its own session and Pakistan date
is not flagged. "Inside" is the booking system's own test
(`booking.slots.in_window`, the window `engine.effective_windows` reports for an
extra): `extra.start <= start < extra.end`, judged by the start alone. A booking
that starts inside the extra and runs past its end is inside; one that starts
before the extra is not, and is judged by the away rows as usual.

Overlap is `engine.overlaps` (half-open; back-to-back is not an overlap).

The live queue also asks *whether the doctor is there right now*. `DaySession` is
one session row's day with away time on it: its away hours and extra hours, and
the answers that follow from them. `day_sessions` reads them in one query.

Known limit: the rule uses the session's CURRENT `slot_minutes`. If the doctor
changes minutes per patient after bookings exist, a booking's end, and so a flag
at the very edge of an away window, can differ from the length it was booked
with. No behaviour depends on this beyond that edge.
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
from ..db.models import (
    Appointment,
    DoctorAffiliation,
    DoctorSchedule,
    ScheduleException,
    ScheduleExceptionType,
)
from .engine import overlaps, subtract

_LAST_MINUTE = 23 * 60 + 59  # 23:59, the latest end a `time` can hold without wrapping


@dataclass(frozen=True)
class AwayBlock:
    """A window on one date: the hours one away row blocks, or one live extra window."""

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


def in_extra(day: date, start: time, extras: Iterable[AwayBlock]) -> bool:
    """True when `start` on `day` lies inside a live extra window: the booking
    system's test (`booking.slots.in_window`), `extra.start <= start < extra.end`."""
    return any(e.day == day and e.start <= start < e.end for e in extras)


def is_affected(
    day: date,
    start: time,
    minutes: int,
    blocks: Iterable[AwayBlock],
    *,
    extras: Iterable[AwayBlock] = (),
) -> bool:
    """True when `[start, start + minutes)` on `day` overlaps any block on that
    day, unless the booking starts inside one of the live `extras` (extra hours
    that refill away time) on that day. The booking's end is clipped at 23:59 so
    a late booking never wraps past midnight."""
    if in_extra(day, start, extras):
        return False
    end_minute = min(start.hour * 60 + start.minute + minutes, _LAST_MINUTE)
    end = time(end_minute // 60, end_minute % 60)
    return any(b.day == day and overlaps(start, end, b.start, b.end) for b in blocks)


# -- One session's day, for the live queue ---------------------------------
@dataclass(frozen=True)
class DaySession:
    """A session row on one date that has away time: its own hours and minutes per
    patient, the hours blocked (`blocks`) and the extra hours (`extras`).

    The doctor *is there* at a time when, of the day's stretches (working time,
    extras included, and away time with the extras cut out of it), the latest one
    to have started is working time. So: not during an absence, not after an
    absence that lasts to the end of the session, and there again once back, even
    when the queue runs past the session's end."""

    schedule_id: uuid.UUID
    doctor_id: uuid.UUID
    clinic_id: uuid.UUID
    day: date
    start: time
    end: time
    slot_minutes: int
    blocks: tuple[AwayBlock, ...]
    extras: tuple[AwayBlock, ...] = ()

    def affects(self, start: time) -> bool:
        """True when a booking starting at `start` is affected: `is_affected`."""
        return is_affected(self.day, start, self.slot_minutes, self.blocks, extras=self.extras)

    def doctor_is_there(self, at: time) -> bool:
        return self._latest(at) is True

    def absence_in_force(self, at: time) -> bool:
        """True when an absence has begun and the doctor is not (back) there."""
        return self._latest(at) is False

    def working_ends(self) -> time | None:
        """When the last working stretch ends, or None when there is none."""
        return max((end for _, end, working in self._stretches() if working), default=None)

    def _stretches(self) -> list[tuple[time, time, bool]]:
        """(start, end, working) of every stretch of the day. Away time has the
        extras cut out of it."""
        cuts = [(b.start, b.end) for b in self.blocks]
        extras = [(e.start, e.end) for e in self.extras]
        work = subtract(self.start, self.end, cuts) + extras
        gone = [piece for start, end in cuts for piece in subtract(start, end, extras)]
        return [(a, b, True) for a, b in work] + [(a, b, False) for a, b in gone]

    def _latest(self, at: time) -> bool | None:
        """True: the doctor is there. False: away. None: nothing has started yet."""
        started = [s for s in self._stretches() if s[0] <= at]
        return max(started, key=lambda s: s[0])[2] if started else None


# -- Reads ----------------------------------------------------------------
_AWAY_KINDS = (ScheduleExceptionType.LEAVE, ScheduleExceptionType.EMERGENCY)
_READ_KINDS = (*_AWAY_KINDS, ScheduleExceptionType.EXTRA)


async def affected_ids(
    session: AsyncSession, appointments: Sequence[Appointment]
) -> set[uuid.UUID]:
    """The ids among `appointments` that a live away row affects.

    Callers pass only the appointments they care about (the upcoming ones); this
    function does not look at the clock, so a past booking passed in is judged
    like any other.

    One query for the live away and extra rows on the bookings' own sessions and
    dates, joined to their session rows for the session's hours and minutes per
    patient; the rows are split by kind here. None at all when no booking is held
    (`booked` or `checked_in`) on a session. The time-of-day test is done here in
    Python, never in SQL, so it behaves the same on SQLite and PostgreSQL.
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
            ScheduleException.kind,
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
            ScheduleException.kind.in_(_READ_KINDS),
        )
    )
    blocks: dict[uuid.UUID, list[AwayBlock]] = defaultdict(list)
    extras: dict[uuid.UUID, list[AwayBlock]] = defaultdict(list)
    minutes: dict[uuid.UUID, int] = {}
    for row in rows:
        if row.kind == ScheduleExceptionType.EXTRA:
            if row.row_start is not None and row.row_end is not None:  # the CHECK requires both
                extras[row.schedule_id].append(
                    AwayBlock(row.exception_date, row.row_start, row.row_end)
                )
            continue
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
            extras=extras.get(appointment.schedule_id, ()),
        )
    }


async def booking_is_affected(session: AsyncSession, appointment: Appointment) -> bool:
    """True when a live away row affects this one booking."""
    return appointment.id in await affected_ids(session, [appointment])


async def day_sessions(
    session: AsyncSession,
    day: date,
    *,
    doctor_ids: Iterable[uuid.UUID] | None = None,
    schedule_ids: Iterable[uuid.UUID] | None = None,
) -> dict[uuid.UUID, DaySession]:
    """The sessions with live away time on `day`, by `schedule_id`, filtered by the
    ids given (at least one of the two). A session with only extra hours that day
    is not listed. One query, and none when the ids given are empty."""
    wanted = {
        column: set(ids)
        for column, ids in (
            (DoctorAffiliation.doctor_id, doctor_ids),
            (DoctorSchedule.id, schedule_ids),
        )
        if ids is not None
    }
    if not wanted or not all(wanted.values()):
        return {}

    rows = await session.execute(
        select(
            ScheduleException.schedule_id,
            ScheduleException.kind,
            ScheduleException.start_time.label("row_start"),
            ScheduleException.end_time.label("row_end"),
            DoctorSchedule.start_time.label("session_start"),
            DoctorSchedule.end_time.label("session_end"),
            DoctorSchedule.slot_minutes,
            DoctorAffiliation.doctor_id,
            DoctorAffiliation.clinic_id,
        )
        .join(DoctorSchedule, DoctorSchedule.id == ScheduleException.schedule_id)
        .join(DoctorAffiliation, DoctorAffiliation.id == DoctorSchedule.affiliation_id)
        .where(
            ScheduleException.exception_date == day,
            ScheduleException.removed_at.is_(None),
            ScheduleException.kind.in_(_READ_KINDS),
            *(column.in_(ids) for column, ids in wanted.items()),
        )
        .order_by(ScheduleException.start_time)
    )
    heads: dict[uuid.UUID, tuple] = {}
    blocks: dict[uuid.UUID, list[AwayBlock]] = defaultdict(list)
    extras: dict[uuid.UUID, list[AwayBlock]] = defaultdict(list)
    for row in rows:
        heads[row.schedule_id] = row
        if row.kind == ScheduleExceptionType.EXTRA:
            if row.row_start is not None and row.row_end is not None:  # the CHECK requires both
                extras[row.schedule_id].append(AwayBlock(day, row.row_start, row.row_end))
            continue
        start, end = blocked_hours(row.row_start, row.row_end, row.session_start, row.session_end)
        blocks[row.schedule_id].append(AwayBlock(day, start, end))

    return {
        schedule_id: DaySession(
            schedule_id,
            heads[schedule_id].doctor_id,
            heads[schedule_id].clinic_id,
            day,
            heads[schedule_id].session_start,
            heads[schedule_id].session_end,
            heads[schedule_id].slot_minutes,
            tuple(away_hours),
            tuple(extras.get(schedule_id, ())),
        )
        for schedule_id, away_hours in blocks.items()
    }
