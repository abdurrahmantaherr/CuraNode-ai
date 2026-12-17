"""S1 T5: the patient's notice when their doctor is away.

A booked, upcoming appointment under a live away row carries `needs_new_time`:
the list shows a badge and the appointment page a banner with a link to
Reschedule. The patient never sees the reason, and an emergency reads exactly
like any other away day. Time is frozen at Monday 12 October 2026, 13:00 in
Pakistan; the away day is the Monday after.
"""

from __future__ import annotations

import pytest
from app.booking import service
from app.db.models import Patient
from app.db.types import utcnow
from app.deps import Actor
from app.schedule import admin_service
from app.schedule import service as schedule_service
from app.schedule.schemas import TimeOffCreate
from sqlalchemy import event

from tests.away_helpers import NEXT_MONDAY, add_away_row, booking_next_monday
from tests.booking_helpers import TODAY, add_appointment, at, freeze, login, make_patient
from tests.queue_helpers import make_admin

LIST = "/en/patient/appointments"
UR_LIST = "/ur/patient/appointments"
BADGE = "Doctor away: please reschedule"
BANNER = "Dr Away is away on Monday 2026-10-19. Please choose a new time or cancel."
URDU_BADGE = "ڈاکٹر دستیاب نہیں: براہ کرم وقت بدلیں"


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    freeze(monkeypatch)


@pytest.fixture
async def world(db, clinic):
    """Dr Away's Monday session, and one booked appointment on `NEXT_MONDAY` at 14:00
    for the patient `booking.pat@x.com`."""
    doctor, schedule, appointment = await booking_next_monday(db, clinic)
    patient = await db.get(Patient, appointment.patient_id)
    actor = Actor(user_id=patient.user_id, role="patient")
    return doctor, schedule, appointment, patient, actor


async def sign_in(client) -> None:
    await login(client, "booking.pat@x.com")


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


def banner_of(text: str, marker: str = "is away on") -> str:
    """The away banner's own markup (from its opening tag to its closing one)."""
    start = text.index(marker)
    start = text.rindex('<div class="banner', 0, start)
    return text[start : text.index("</div>", start)]


# ── The flag ─────────────────────────────────────────────────────────────
async def test_a_booking_with_no_away_day_gets_no_notice(client, db, world):
    _, _, appointment, _, actor = world

    upcoming, past = await service.my_appointments(db, actor)
    assert [r.needs_new_time for r in upcoming] == [False] and past == []
    assert (
        await service.appointment_for_patient(db, actor, appointment.id)
    ).needs_new_time is False

    await sign_in(client)
    assert BADGE not in (await client.get(LIST)).text
    assert "is away on" not in (await client.get(f"{LIST}/{appointment.id}")).text


async def test_a_booked_patient_is_flagged_in_the_list_and_the_page(client, db, world):
    _, schedule, appointment, _, actor = world
    await add_away_row(db, schedule)

    [row], _ = await service.my_appointments(db, actor)
    assert row.id == appointment.id and row.needs_new_time is True
    assert (await service.appointment_for_patient(db, actor, appointment.id)).needs_new_time is True

    await sign_in(client)
    listing = await client.get(LIST)
    assert listing.status_code == 200 and listing.text.count(BADGE) == 1

    page = await client.get(f"{LIST}/{appointment.id}")
    assert page.status_code == 200 and BANNER in page.text
    # The banner itself links to the existing reschedule route.
    assert f'href="{LIST}/{appointment.id}/reschedule"' in banner_of(page.text)


async def test_the_notice_reads_in_urdu(client, db, world):
    _, schedule, appointment, _, _ = world
    await add_away_row(db, schedule)
    await sign_in(client)

    listing = await client.get(UR_LIST)
    assert URDU_BADGE in listing.text and BADGE not in listing.text

    page = await client.get(f"{UR_LIST}/{appointment.id}")
    banner = banner_of(page.text, "کو دستیاب نہیں ہیں")
    assert "Dr Away" in banner and "پیر" in banner and "2026-10-19" in banner  # Monday
    assert "{doctor}" not in page.text and "{day}" not in page.text


@pytest.mark.parametrize("how", ["cancel", "reschedule", "remove"])
async def test_the_notice_disappears_after_cancelling_rescheduling_or_removing_the_away_day(
    client, db, clinic, world, how
):
    doctor, schedule, appointment, _, actor = world
    away = await add_away_row(db, schedule)
    [flagged], _ = await service.my_appointments(db, actor)
    assert flagged.needs_new_time is True

    if how == "cancel":
        await service.cancel(db, actor, appointment.id)
    elif how == "reschedule":
        await service.reschedule(db, actor, appointment.id, clinic.id, at(TODAY, "16:00"))
    else:
        _, admin = await make_admin(db, clinic)
        assert await admin_service.remove_away(db, admin, doctor.id, clinic.id, [away.id]) == 1

    upcoming, past = await service.my_appointments(db, actor)
    assert not any(r.needs_new_time for r in [*upcoming, *past])
    assert (
        await service.appointment_for_patient(db, actor, appointment.id)
    ).needs_new_time is False
    # A cancelled or moved booking leaves the Upcoming list; a removed away day keeps it.
    assert (appointment.id in [r.id for r in upcoming]) is (how == "remove")

    await sign_in(client)
    assert BADGE not in (await client.get(LIST)).text
    assert "is away on" not in (await client.get(f"{LIST}/{appointment.id}")).text


# ── Who gets one ─────────────────────────────────────────────────────────
async def test_checked_in_and_past_bookings_get_no_notice(client, db, clinic, world):
    doctor, schedule, _, patient, actor = world
    await add_away_row(db, schedule)
    await add_away_row(db, schedule, TODAY)

    def book(day, hhmm, status):
        return add_appointment(db, patient, doctor, clinic, schedule, at(day, hhmm), status=status)

    booked = await book(NEXT_MONDAY, "16:00", "booked")  # the control: this one is flagged
    checked_in = await book(NEXT_MONDAY, "15:00", "checked_in")
    cancelled = await book(NEXT_MONDAY, "17:00", "cancelled")
    started = await book(TODAY, "12:30", "booked")  # 13:00 is "now": already past
    done = await book(TODAY, "12:00", "done")

    upcoming, past = await service.my_appointments(db, actor)
    flagged = {r.id for r in [*upcoming, *past] if r.needs_new_time}
    # The seeded 14:00 booking of the fixture is flagged too, so the notice is not vacuous.
    assert booked.id in flagged and len(flagged) == 2
    assert not {checked_in.id, cancelled.id, started.id, done.id} & flagged
    assert checked_in.id in [r.id for r in upcoming]  # upcoming, yet no notice
    assert {started.id, done.id, cancelled.id} <= {r.id for r in past}

    await sign_in(client)
    assert (await client.get(LIST)).text.count(BADGE) == 2
    for appointment in (checked_in, cancelled, started, done):
        page = await client.get(f"{LIST}/{appointment.id}")
        assert page.status_code == 200 and "is away on" not in page.text


# ── Privacy ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("kind", ["leave", "emergency"])
async def test_the_reason_never_reaches_the_patient(client, db, world, kind):
    _, schedule, appointment, _, _ = world
    await add_away_row(db, schedule, kind=kind, reason="private illness")
    await sign_in(client)

    for path in (
        LIST,
        f"{LIST}/{appointment.id}",
        UR_LIST,
        f"{UR_LIST}/{appointment.id}",
    ):
        page = await client.get(path)
        assert page.status_code == 200 and "private illness" not in page.text, path


async def test_emergency_and_normal_away_look_the_same_to_the_patient(client, db, world):
    _, schedule, appointment, _, _ = world
    await sign_in(client)
    paths = (LIST, f"{LIST}/{appointment.id}", UR_LIST, f"{UR_LIST}/{appointment.id}")

    normal = await add_away_row(db, schedule, kind="leave", reason="family matter")
    normal_pages = [(await client.get(path)).text for path in paths]
    normal.removed_at = utcnow()
    await db.commit()

    await add_away_row(db, schedule, kind="emergency", reason="hospital call")
    emergency_pages = [(await client.get(path)).text for path in paths]

    assert BADGE in normal_pages[0] and BANNER in normal_pages[1]
    assert normal_pages == emergency_pages


# ── Away days the doctor recorded ────────────────────────────────────────
async def test_an_away_day_the_doctor_recorded_flags_the_booking_too(client, db, world):
    doctor, _, appointment, _, actor = world
    me = Actor(user_id=doctor.user_id, role="doctor", is_verified_doctor=True)
    await schedule_service.add_time_off(
        db, me, TimeOffCreate(exception_date=NEXT_MONDAY), user_agent=None
    )

    [row], _ = await service.my_appointments(db, actor)
    assert row.needs_new_time is True

    await sign_in(client)
    assert (await client.get(LIST)).text.count(BADGE) == 1
    assert BANNER in (await client.get(f"{LIST}/{appointment.id}")).text


# ── Cost: the list gains at most one query ───────────────────────────────
async def test_no_extra_query_when_nothing_is_booked_and_upcoming(db, clinic, world):
    doctor, schedule, _, _, _ = world
    await add_away_row(db, schedule)
    _, _, nothing = await make_patient(db, email="none@x.com", name="None")
    _, only_cancelled, cancel_actor = await make_patient(db, email="c@x.com", name="Cancelled")
    await add_appointment(
        db, only_cancelled, doctor, clinic, schedule, at(NEXT_MONDAY, "15:00"), status="cancelled"
    )
    _, held_but_not_booked_ahead, held_actor = await make_patient(db, email="h@x.com", name="Held")
    await add_appointment(
        db,
        held_but_not_booked_ahead,
        doctor,
        clinic,
        schedule,
        at(NEXT_MONDAY, "15:30"),
        "checked_in",
    )
    await add_appointment(  # booked, but 13:00 "now" is already past it
        db, held_but_not_booked_ahead, doctor, clinic, schedule, at(TODAY, "12:30"), "booked"
    )

    async def cost(actor) -> int:
        return await statements_during(db, lambda: service.my_appointments(db, actor))

    baseline = await cost(nothing)
    assert baseline == 2  # the patient row, then the one appointments query
    assert await cost(cancel_actor) == baseline
    assert await cost(held_actor) == baseline


async def test_no_growth_per_booking(db, clinic, world):
    doctor, schedule, _, patient, actor = world
    await add_away_row(db, schedule)

    one = await statements_during(db, lambda: service.my_appointments(db, actor))
    for hhmm in ("15:00", "16:00"):
        await add_appointment(db, patient, doctor, clinic, schedule, at(NEXT_MONDAY, hhmm))
    three = await statements_during(db, lambda: service.my_appointments(db, actor))

    upcoming, _ = await service.my_appointments(db, actor)
    assert len(upcoming) == 3 and all(r.needs_new_time for r in upcoming)
    # The patient row, the appointments, and the single away-day query.
    assert one == three == 3
