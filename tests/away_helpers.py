"""Shared setup for the away-day tests (S1): a booking on the Monday after "now",
and the away rows that flag it. Time comes from `tests.booking_helpers.freeze`:
"now" is Monday 12 October 2026, 13:00 in Pakistan."""

from __future__ import annotations

from datetime import date, time

from app.db.models import (
    Appointment,
    Doctor,
    DoctorSchedule,
    ScheduleException,
    ScheduleExceptionType,
)
from app.db.types import utcnow

from tests.booking_helpers import TODAY, add_appointment, at, freeze, make_patient
from tests.queue_helpers import add_entry, booked_today, make_admin, todays_session

NEXT_MONDAY = date(2026, 10, 19)


async def add_away_row(
    db,
    schedule: DoctorSchedule,
    day: date = NEXT_MONDAY,
    *,
    kind: str = "leave",
    start: str | None = None,
    end: str | None = None,
    reason: str | None = None,
    removed: bool = False,
) -> ScheduleException:
    """One exception row on `schedule` for `day`. With no `start` and `end` it is a
    whole-session row; `removed=True` makes it a soft-removed one."""
    row = ScheduleException(
        schedule_id=schedule.id,
        exception_date=day,
        kind=ScheduleExceptionType(kind),
        start_time=time.fromisoformat(start) if start else None,
        end_time=time.fromisoformat(end) if end else None,
        reason=reason,
        removed_at=utcnow() if removed else None,
    )
    db.add(row)
    await db.commit()
    return row


async def booking_next_monday(
    db,
    clinic,
    *,
    hhmm: str = "14:00",
    status: str = "booked",
    email: str = "away.dr@x.com",
    name: str = "Dr Away",
) -> tuple[Doctor, DoctorSchedule, Appointment]:
    """A verified doctor with a Monday 12:00-18:00 session, and one booking for a
    fresh patient on `NEXT_MONDAY` at `hhmm`."""
    doctor, schedule = await todays_session(db, clinic, email=email, name=name)
    _, patient, _ = await make_patient(db)
    appointment = await add_appointment(
        db, patient, doctor, clinic, schedule, at(NEXT_MONDAY, hhmm), status=status
    )
    return doctor, schedule, appointment


def clock(monkeypatch, hhmm: str) -> None:
    """Freeze "now" at today's `hhmm` (Pakistan)."""
    freeze(monkeypatch, now=at(TODAY, hhmm))


async def desk_today(db, clinic):
    doctor, schedule = await todays_session(db, clinic)
    _, admin = await make_admin(db, clinic)
    return doctor, schedule, admin


async def arrival(db, clinic, doctor, schedule, n, hhmm, *, token=None, state="waiting"):
    """Patient `n` (away.b{n}@x.com) booked today at `hhmm`; with a `token`, already queued."""
    _, patient, actor = await make_patient(db, email=f"away.b{n}@x.com", name=f"Patient {n}")
    appointment = await booked_today(db, clinic, doctor, schedule, patient, hhmm)
    if token is not None:
        await add_entry(db, appointment, token, state)
    return appointment, actor
