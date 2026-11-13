"""S1 T2: which bookings an away day affects, read from the database.

The rule itself is covered in `test_away_rule.py`; here the rows come from the
database: the booking's own session, a live away row of the right kind on the
booking's Pakistan date, and the hours that row blocks.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from app.deps import Actor
from app.schedule import service as schedule_service
from app.schedule.away import affected_ids, booking_is_affected
from app.schedule.schemas import TimeOffCreate
from sqlalchemy import event

from tests.away_helpers import NEXT_MONDAY, add_away_row, booking_next_monday
from tests.booking_helpers import MONDAY, add_appointment, add_session, at, freeze, make_patient


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    freeze(monkeypatch)


async def book_also(db, clinic, doctor, schedule, hhmm: str, n: int = 2, status: str = "booked"):
    """One more booking on `NEXT_MONDAY` for a fresh patient."""
    _, patient, _ = await make_patient(db, email=f"away.pat{n}@x.com", name=f"Patient {n}")
    return await add_appointment(
        db, patient, doctor, clinic, schedule, at(NEXT_MONDAY, hhmm), status=status
    )


async def statements_during(db, call) -> int:
    """How many SQL statements `call()` sends (the pattern of `test_consent.py`)."""
    seen: list[str] = []
    sync = db.sync_session.get_bind()

    def spy(conn, cursor, statement, *a):
        seen.append(statement.lower())

    event.listen(sync, "before_cursor_execute", spy)
    try:
        await call()
    finally:
        event.remove(sync, "before_cursor_execute", spy)
    return len(seen)


async def test_a_booked_patient_under_a_whole_day_away_row_is_affected(db, clinic):
    _, schedule, appointment = await booking_next_monday(db, clinic)
    await add_away_row(db, schedule)

    assert await affected_ids(db, [appointment]) == {appointment.id}
    assert await booking_is_affected(db, appointment) is True


async def test_no_away_row_means_nothing_is_affected(db, clinic):
    _, _, appointment = await booking_next_monday(db, clinic)

    assert await affected_ids(db, [appointment]) == set()
    assert await booking_is_affected(db, appointment) is False


async def test_a_checked_in_booking_is_affected_too(db, clinic):
    _, schedule, appointment = await booking_next_monday(db, clinic, status="checked_in")
    await add_away_row(db, schedule)

    assert await affected_ids(db, [appointment]) == {appointment.id}


async def test_cancelled_and_done_bookings_are_never_affected(db, clinic):
    doctor, schedule, cancelled = await booking_next_monday(db, clinic, status="cancelled")
    done = await book_also(db, clinic, doctor, schedule, "15:00", status="done")
    await add_away_row(db, schedule)

    assert await affected_ids(db, [cancelled, done]) == set()


async def test_a_removed_away_row_no_longer_flags(db, clinic):
    _, schedule, appointment = await booking_next_monday(db, clinic)
    await add_away_row(db, schedule, removed=True)

    assert await affected_ids(db, [appointment]) == set()


async def test_extra_kind_rows_never_flag(db, clinic):
    _, schedule, appointment = await booking_next_monday(db, clinic)
    await add_away_row(db, schedule, kind="extra", start="12:00", end="18:00")

    assert await affected_ids(db, [appointment]) == set()


async def test_an_emergency_row_flags_like_leave(db, clinic):
    _, schedule, appointment = await booking_next_monday(db, clinic)
    await add_away_row(db, schedule, kind="emergency")

    assert await affected_ids(db, [appointment]) == {appointment.id}


async def test_a_window_row_flags_only_the_overlapping_booking(db, clinic):
    doctor, schedule, inside = await booking_next_monday(db, clinic, hhmm="14:00")
    # 14:30 starts exactly when the window ends: back-to-back is not an overlap.
    after = await book_also(db, clinic, doctor, schedule, "14:30")
    await add_away_row(db, schedule, start="14:00", end="14:30")

    assert await affected_ids(db, [inside, after]) == {inside.id}


async def test_an_away_row_on_another_day_does_not_flag(db, clinic):
    _, schedule, appointment = await booking_next_monday(db, clinic)
    await add_away_row(db, schedule, day=NEXT_MONDAY + timedelta(days=7))

    assert await affected_ids(db, [appointment]) == set()


async def test_an_away_row_on_another_session_does_not_flag(db, clinic):
    doctor, _, appointment = await booking_next_monday(db, clinic)
    morning = await add_session(db, doctor, clinic, weekday=MONDAY, start="08:00", end="11:00")
    await add_away_row(db, morning)

    assert await affected_ids(db, [appointment]) == set()


async def test_a_booking_in_extra_hours_on_an_away_day_is_not_flagged(db, clinic):
    # The booking at 19:30 hangs off the 12:00-18:00 session row (extra hours),
    # so the whole-session away row blocks 12:00-18:00 and never reaches it.
    doctor, schedule, inside = await booking_next_monday(db, clinic, hhmm="14:00")
    extra = await book_also(db, clinic, doctor, schedule, "19:30")
    await add_away_row(db, schedule)

    assert await affected_ids(db, [extra]) == set()
    assert await affected_ids(db, [inside, extra]) == {inside.id}


async def test_the_doctors_own_all_hospitals_leave_flags_bookings(db, clinic):
    doctor, _, appointment = await booking_next_monday(db, clinic)
    me = Actor(user_id=doctor.user_id, role="doctor", is_verified_doctor=True)

    await schedule_service.add_time_off(db, me, TimeOffCreate(exception_date=NEXT_MONDAY))

    assert await affected_ids(db, [appointment]) == {appointment.id}


async def test_a_booking_without_a_session_is_never_affected(db, clinic):
    _, schedule, appointment = await booking_next_monday(db, clinic)
    await add_away_row(db, schedule)
    appointment.schedule_id = None
    await db.commit()

    assert await affected_ids(db, [appointment]) == set()


async def test_nothing_is_queried_when_there_is_nothing_to_check(db, clinic):
    doctor, schedule, cancelled = await booking_next_monday(db, clinic, status="cancelled")
    done = await book_also(db, clinic, doctor, schedule, "15:00", status="done")

    assert await statements_during(db, lambda: affected_ids(db, [])) == 0
    assert await statements_during(db, lambda: affected_ids(db, [cancelled, done])) == 0


async def test_one_query_however_many_bookings(db, clinic):
    doctor, schedule, first = await booking_next_monday(db, clinic)
    second = await book_also(db, clinic, doctor, schedule, "14:15", n=2)
    third = await book_also(db, clinic, doctor, schedule, "14:30", n=3)
    await add_away_row(db, schedule)

    one = await statements_during(db, lambda: affected_ids(db, [first]))
    three = await statements_during(db, lambda: affected_ids(db, [first, second, third]))

    assert one == three == 1
