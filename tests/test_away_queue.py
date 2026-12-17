"""S1 (task 6): the front desk's Check in refuses a booking whose doctor is away.

"Now" is Monday 12 October 2026, 13:00 in Pakistan, and the bookings are today's:
the doctor's Monday session runs 12:00-18:00 in 15-minute slots."""

from __future__ import annotations

import pytest
from app.errors import QueueRefused
from app.queueing import service
from app.queueing.schemas import REFUSAL_REASONS

from tests.away_helpers import add_away_row
from tests.booking_helpers import TODAY, at, freeze, login, make_patient
from tests.queue_helpers import booked_today, entry_of, make_admin, todays_session


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    freeze(monkeypatch)


async def person(db, n: int):
    _, patient, _ = await make_patient(db, email=f"away.q{n}@x.com", name=f"Patient {n}")
    return patient


async def desk(db, clinic):
    doctor, schedule = await todays_session(db, clinic)
    _, admin = await make_admin(db, clinic)
    return doctor, schedule, admin


async def reason_of(call) -> str:
    with pytest.raises(QueueRefused) as exc:
        await call
    return exc.value.reason


def test_doctor_away_is_one_of_the_refusal_reasons():
    assert "doctor_away" in REFUSAL_REASONS


async def test_check_in_of_a_booking_under_an_away_day_is_refused_with_doctor_away(db, clinic):
    doctor, schedule, admin = await desk(db, clinic)
    appointment = await booked_today(db, clinic, doctor, schedule, await person(db, 1))
    await add_away_row(db, schedule, TODAY)

    assert await reason_of(service.check_in(db, admin, appointment.id)) == "doctor_away"

    await db.refresh(appointment)
    assert appointment.status == "booked"
    assert await entry_of(db, appointment) is None


async def test_a_window_away_day_refuses_only_overlapping_bookings(db, clinic):
    doctor, schedule, admin = await desk(db, clinic)
    inside = await booked_today(db, clinic, doctor, schedule, await person(db, 1), "14:00")
    outside = await booked_today(db, clinic, doctor, schedule, await person(db, 2), "16:00")
    await add_away_row(db, schedule, TODAY, kind="emergency", start="13:00", end="15:00")

    assert await reason_of(service.check_in(db, admin, inside.id)) == "doctor_away"
    assert await entry_of(db, inside) is None

    await service.check_in(db, admin, outside.id)
    assert (await entry_of(db, outside)).state == "waiting"


async def test_the_refusal_is_checked_before_session_over(db, clinic, monkeypatch):
    doctor, schedule, admin = await desk(db, clinic)
    appointment = await booked_today(db, clinic, doctor, schedule, await person(db, 1))
    await add_away_row(db, schedule, TODAY)
    freeze(monkeypatch, now=at(TODAY, "18:30"))  # the session has ended

    assert await reason_of(service.check_in(db, admin, appointment.id)) == "doctor_away"


async def test_a_removed_away_day_no_longer_refuses(db, clinic):
    doctor, schedule, admin = await desk(db, clinic)
    appointment = await booked_today(db, clinic, doctor, schedule, await person(db, 1))
    await add_away_row(db, schedule, TODAY, removed=True)

    await service.check_in(db, admin, appointment.id)
    assert (await entry_of(db, appointment)).state == "waiting"


async def test_the_earlier_refusals_still_come_first(db, clinic):
    doctor, schedule, admin = await desk(db, clinic)
    cancelled = await booked_today(
        db, clinic, doctor, schedule, await person(db, 1), status="cancelled"
    )
    await add_away_row(db, schedule, TODAY)

    assert await reason_of(service.check_in(db, admin, cancelled.id)) == "not_booked"


async def test_a_patient_already_in_the_queue_is_not_refused_when_the_doctor_goes_away(db, clinic):
    # Checking in twice does nothing; the idempotent return still comes first.
    doctor, schedule, admin = await desk(db, clinic)
    appointment = await booked_today(db, clinic, doctor, schedule, await person(db, 1))
    await service.check_in(db, admin, appointment.id)
    await add_away_row(db, schedule, TODAY)

    await service.check_in(db, admin, appointment.id)
    assert (await entry_of(db, appointment)).state == "waiting"


async def test_the_desk_page_says_the_doctor_is_away(client, db, clinic):
    doctor, schedule = await todays_session(db, clinic)
    await make_admin(db, clinic)
    await login(client, "queue.admin@x.com")
    appointment = await booked_today(db, clinic, doctor, schedule, await person(db, 1))
    await add_away_row(db, schedule, TODAY)

    r = await client.post(f"/en/admin/queue/check-in/{appointment.id}")

    assert r.status_code == 409 and "The doctor is away that day." in r.text
    assert await entry_of(db, appointment) is None
