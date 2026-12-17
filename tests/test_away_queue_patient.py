"""S1 follow-up: the patient never reads "get ready" while their doctor is away.

"Now" is Monday 12 October 2026, 13:00 in Pakistan; the session runs 12:00-18:00."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.db.types import utcnow
from app.queueing import service
from app.schedule import away

from tests.away_helpers import add_away_row, arrival, clock, desk_today
from tests.booking_helpers import TODAY, add_appointment, at, freeze, login

AWAY = "Your doctor is away. Please speak to the front desk."
DESK = "Please speak to the front desk about your turn."
NEXT = "You're next. Please be ready."
LIST = "/en/patient/appointments"


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    freeze(monkeypatch)


async def setup(db, clinic, start="14:00", end="15:00"):
    doctor, schedule, _ = await desk_today(db, clinic)
    row = await add_away_row(db, schedule, TODAY, start=start, end=end)

    async def patient(n, hhmm, **kwargs):
        return await arrival(db, clinic, doctor, schedule, n, hhmm, **kwargs)

    return doctor, schedule, patient, row


def text(response) -> str:
    return response.text.replace("&#39;", "'")


async def test_checked_in_while_the_doctor_is_away(client, db, clinic, monkeypatch):
    *_, patient, _ = await setup(db, clinic)
    appointment, actor = await patient(1, "14:15", token=1)
    clock(monkeypatch, "14:30")

    status = await service.patient_status(db, actor, appointment.id)
    assert (status.state, status.position, status.live) == ("away", None, True)

    await login(client, "away.b1@x.com")
    page = text(await client.get(f"{LIST}/{appointment.id}"))
    assert AWAY in page and NEXT not in page and 'data-autorefresh="15000"' in page
    assert ">Doctor away<" in text(await client.get(LIST))


async def test_checked_in_once_the_doctor_is_back(client, db, clinic, monkeypatch):
    *_, patient, _ = await setup(db, clinic)
    appointment, actor = await patient(1, "14:15", token=1)
    clock(monkeypatch, "15:30")

    assert (await service.patient_status(db, actor, appointment.id)).state == "see_desk"
    await login(client, "away.b1@x.com")
    page = text(await client.get(f"{LIST}/{appointment.id}"))
    assert DESK in page and AWAY not in page and NEXT not in page
    assert ">Doctor away<" not in text(await client.get(LIST))


async def test_not_arrived_with_the_time_ahead_sees_only_the_reschedule_notice(client, db, clinic):
    *_, patient, _ = await setup(db, clinic)
    appointment, actor = await patient(1, "14:15")

    assert await service.patient_status(db, actor, appointment.id) is None
    await login(client, "away.b1@x.com")
    page = text(await client.get(f"{LIST}/{appointment.id}"))
    assert "Please choose a new time or cancel." in page
    assert "Your place in the queue" not in page


async def test_not_arrived_with_the_time_passed(db, clinic, monkeypatch):
    *_, patient, _ = await setup(db, clinic)
    appointment, actor = await patient(1, "14:15")
    clock(monkeypatch, "14:30")
    assert (await service.patient_status(db, actor, appointment.id)).state == "away"


async def test_in_the_room_is_unchanged(db, clinic):
    *_, patient, _ = await setup(db, clinic, "12:00", "18:00")
    appointment, actor = await patient(1, "14:00", token=1, state="in_room")
    assert (await service.patient_status(db, actor, appointment.id)).state == "in_room"


async def test_an_earlier_patient_is_never_next_while_the_doctor_is_away(db, clinic, monkeypatch):
    *_, patient, row = await setup(db, clinic)
    appointment, actor = await patient(1, "12:45", token=1)
    clock(monkeypatch, "14:30")
    assert (await service.patient_status(db, actor, appointment.id)).state == "away"
    clock(monkeypatch, "15:30")
    assert (await service.patient_status(db, actor, appointment.id)).state == "next"
    clock(monkeypatch, "14:30")
    row.removed_at = utcnow()
    await db.commit()
    assert (await service.patient_status(db, actor, appointment.id)).state == "next"


async def test_others_positions_skip_box_patients_but_count_the_room(db, clinic, monkeypatch):
    *_, patient, _ = await setup(db, clinic)
    await patient(1, "14:15", token=1)  # in the box
    await patient(2, "16:00", token=2)
    await patient(3, "14:30", token=3, state="in_room")  # a box patient in the room
    mine, actor = await patient(4, "16:15", token=4)
    clock(monkeypatch, "15:30")

    status = await service.patient_status(db, actor, mine.id)

    assert (status.state, status.position, status.waiting_total, status.wait_minutes) == (
        "waiting",
        2,
        2,
        30,
    )


async def test_one_away_read_per_page(db, clinic, monkeypatch):
    doctor, schedule, patient, _ = await setup(db, clinic)
    appointment, actor = await patient(1, "14:15", token=1)
    same_patient = SimpleNamespace(id=appointment.patient_id)
    await add_appointment(db, same_patient, doctor, clinic, schedule, at(TODAY, "16:00"))
    calls = []
    real = away.day_sessions

    async def counting(*args, **kwargs):
        calls.append(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(away, "day_sessions", counting)
    await service.patient_status(db, actor, appointment.id)
    assert len(calls) == 1
    assert len(await service.patient_badges(db, actor)) == 2
    assert len(calls) == 2


async def test_only_one_patient_is_next_across_a_cut_day(db, clinic, monkeypatch):
    # Final review: two windows, one room, one line in arrival order.
    *_, patient, _ = await setup(db, clinic)
    first, first_actor = await patient(1, "13:30", token=1)
    second, second_actor = await patient(2, "15:00", token=2)
    clock(monkeypatch, "15:30")

    ahead = await service.patient_status(db, first_actor, first.id)
    behind = await service.patient_status(db, second_actor, second.id)

    assert (ahead.state, ahead.position, ahead.waiting_total) == ("next", 1, 2)
    assert (behind.state, behind.position, behind.waiting_total, behind.wait_minutes) == (
        "waiting",
        2,
        2,
        15,
    )
