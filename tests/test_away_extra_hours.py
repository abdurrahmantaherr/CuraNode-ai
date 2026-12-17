"""S1 final review: extra hours that refill away time, and the Pakistan date.

The doctor may add extra hours over time already taken off (D7 R4). The extra
row hangs off a session row (often the very one that is away), so a booking
inside it carries that session's id and falls inside the session's own hours.
Such a booking is NOT affected: the doctor is there. "Inside" is the booking
system's own test (`booking.slots.in_window`): the booking's start lies in
`[extra.start, extra.end)` on the same Pakistan date.

"Now" is Monday 12 October 2026, 13:00 in Pakistan; the doctor's Monday session
runs 12:00-18:00 in 15-minute slots.
"""

from __future__ import annotations

from datetime import date, time, timedelta

import pytest
from app.errors import QueueRefused
from app.queueing import service as queue_service
from app.schedule.away import AwayBlock, affected_ids, is_affected

from tests.away_helpers import NEXT_MONDAY, add_away_row, booking_next_monday
from tests.booking_helpers import (
    MONDAY,
    TODAY,
    add_appointment,
    add_session,
    at,
    freeze,
    make_patient,
)
from tests.queue_helpers import booked_today, entry_of, make_admin, todays_session

MON = date(2026, 10, 19)


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    freeze(monkeypatch)


async def person(db, n: int):
    _, patient, _ = await make_patient(db, email=f"away.x{n}@x.com", name=f"Patient {n}")
    return patient


# ── The pure rule ────────────────────────────────────────────────────────
def test_a_booking_inside_a_live_extra_is_not_affected():
    blocks = [AwayBlock(MON, time(12), time(18))]
    extras = [AwayBlock(MON, time(14), time(15))]

    assert is_affected(MON, time(14), 15, blocks, extras=extras) is False
    assert is_affected(MON, time(16), 15, blocks, extras=extras) is True


def test_inside_an_extra_is_judged_by_the_start_like_the_booking_system():
    # `slots.in_window`: start <= t < end. A booking that starts inside the extra
    # and runs past its end is inside; one that starts before it is not.
    blocks = [AwayBlock(MON, time(12), time(18))]
    extras = [AwayBlock(MON, time(14), time(15))]

    assert is_affected(MON, time(14, 50), 15, blocks, extras=extras) is False
    assert is_affected(MON, time(13, 55), 15, blocks, extras=extras) is True
    assert is_affected(MON, time(15), 15, blocks, extras=extras) is True  # end is exclusive


def test_an_extra_on_another_day_does_not_protect():
    blocks = [AwayBlock(MON, time(12), time(18))]
    extras = [AwayBlock(MON + timedelta(days=7), time(14), time(15))]

    assert is_affected(MON, time(14), 15, blocks, extras=extras) is True


# ── Read from the database ───────────────────────────────────────────────
async def test_an_extra_over_a_whole_day_leave_protects_the_booking(db, clinic):
    _, schedule, appointment = await booking_next_monday(db, clinic, hhmm="14:00")
    await add_away_row(db, schedule)
    await add_away_row(db, schedule, kind="extra", start="13:00", end="15:00")

    assert await affected_ids(db, [appointment]) == set()


async def test_an_extra_over_a_window_leave_protects_the_booking(db, clinic):
    _, schedule, appointment = await booking_next_monday(db, clinic, hhmm="14:00")
    await add_away_row(db, schedule, start="13:00", end="15:00")
    await add_away_row(db, schedule, kind="extra", start="13:00", end="15:00")

    assert await affected_ids(db, [appointment]) == set()


async def test_a_booking_on_the_same_away_day_outside_the_extra_is_still_flagged(db, clinic):
    doctor, schedule, inside = await booking_next_monday(db, clinic, hhmm="14:00")
    outside = await add_appointment(
        db, await person(db, 2), doctor, clinic, schedule, at(NEXT_MONDAY, "16:00")
    )
    await add_away_row(db, schedule)
    await add_away_row(db, schedule, kind="extra", start="13:00", end="15:00")

    assert await affected_ids(db, [inside, outside]) == {outside.id}


async def test_a_removed_extra_no_longer_protects_the_booking(db, clinic):
    _, schedule, appointment = await booking_next_monday(db, clinic, hhmm="14:00")
    await add_away_row(db, schedule)
    await add_away_row(db, schedule, kind="extra", start="13:00", end="15:00", removed=True)

    assert await affected_ids(db, [appointment]) == {appointment.id}


async def test_an_extra_on_another_session_does_not_protect(db, clinic):
    doctor, schedule, appointment = await booking_next_monday(db, clinic, hhmm="14:00")
    morning = await add_session(db, doctor, clinic, weekday=MONDAY, start="08:00", end="11:00")
    await add_away_row(db, schedule)
    await add_away_row(db, morning, kind="extra", start="13:00", end="15:00")

    assert await affected_ids(db, [appointment]) == {appointment.id}


async def test_a_booking_at_pakistan_midnight_uses_the_pakistan_date(db, clinic):
    # 00:15 on Monday in Pakistan is 19:15 on Sunday in UTC.
    doctor, _, _ = await booking_next_monday(db, clinic)
    night = await add_session(db, doctor, clinic, weekday=MONDAY, start="00:00", end="02:00")
    appointment = await add_appointment(
        db, await person(db, 3), doctor, clinic, night, at(NEXT_MONDAY, "00:15")
    )
    sunday = NEXT_MONDAY - timedelta(days=1)

    await add_away_row(db, night, day=sunday)  # the UTC date: must not flag
    assert await affected_ids(db, [appointment]) == set()

    await add_away_row(db, night, day=NEXT_MONDAY)  # the Pakistan date: flags
    assert await affected_ids(db, [appointment]) == {appointment.id}


# ── Check-in at the desk ─────────────────────────────────────────────────
async def desk(db, clinic):
    doctor, schedule = await todays_session(db, clinic)
    _, admin = await make_admin(db, clinic)
    return doctor, schedule, admin


@pytest.mark.parametrize("leave", [{}, {"start": "13:00", "end": "15:00"}])
async def test_check_in_inside_an_extra_over_away_time_succeeds(db, clinic, leave):
    doctor, schedule, admin = await desk(db, clinic)
    appointment = await booked_today(db, clinic, doctor, schedule, await person(db, 1), "14:00")
    await add_away_row(db, schedule, TODAY, **leave)
    await add_away_row(db, schedule, TODAY, kind="extra", start="13:00", end="15:00")

    await queue_service.check_in(db, admin, appointment.id)

    assert (await entry_of(db, appointment)).state == "waiting"


async def test_check_in_outside_the_extra_on_the_away_day_is_still_refused(db, clinic, monkeypatch):
    doctor, schedule, admin = await desk(db, clinic)
    appointment = await booked_today(db, clinic, doctor, schedule, await person(db, 1), "16:00")
    await add_away_row(db, schedule, TODAY)
    await add_away_row(db, schedule, TODAY, kind="extra", start="13:00", end="15:00")
    freeze(monkeypatch, now=at(TODAY, "15:30"))  # the extra hours have ended

    with pytest.raises(QueueRefused) as exc:
        await queue_service.check_in(db, admin, appointment.id)
    assert exc.value.reason == "doctor_away"
