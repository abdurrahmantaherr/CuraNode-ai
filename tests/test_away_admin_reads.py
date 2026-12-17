"""S1 T4: what the desk reads about a doctor's away days.

Who the admin may look at is the same scope as the writes (their own hospitals,
active links only). What they see is names and times, never a phone number or any
record data. Time is frozen at Monday 12 October 2026, 13:00 in Pakistan, so a
booking today at 12:30 has already passed.
"""

from __future__ import annotations

from datetime import time, timedelta

import pytest
from app.db.models import DoctorAffiliation, UserRole, VerificationStatus
from app.deps import Actor
from app.errors import NotFound
from app.schedule.admin_service import (
    AffectedLine,
    AwayEntry,
    DoctorAtClinic,
    WeeklyHours,
    list_doctors,
    overview,
)
from sqlalchemy import event, select

from tests.away_helpers import NEXT_MONDAY, add_away_row, booking_next_monday
from tests.booking_helpers import (
    MONDAY,
    TODAY,
    add_appointment,
    add_session,
    at,
    freeze,
    make_patient,
    verified_doctor,
)
from tests.conftest import add_affiliation, doctor_of, make_user
from tests.queue_helpers import make_admin, todays_session

NEXT_NEXT_MONDAY = NEXT_MONDAY + timedelta(days=7)


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    freeze(monkeypatch)


@pytest.fixture
async def setup(db, clinic):
    """An admin of `clinic`, and a doctor there with a Monday 12:00-18:00 session
    and a booking at 14:00 on `NEXT_MONDAY`."""
    _, admin = await make_admin(db, clinic)
    doctor, schedule, _ = await booking_next_monday(db, clinic)
    return admin, doctor, schedule


async def a_doctor(db, clinic, name: str, email: str, *, status: str = "pending"):
    """A doctor at `clinic` with an active link and the given verification status."""
    user = await make_user(db, email=email, role=UserRole.DOCTOR, clinic_id=clinic.id)
    doctor = await doctor_of(db, user)
    doctor.full_name = name
    doctor.verification_status = VerificationStatus(status)
    await db.commit()
    return doctor


async def book(db, clinic, doctor, schedule, day, hhmm, name, email, status="booked"):
    _, patient, _ = await make_patient(db, email=email, name=name)
    return await add_appointment(db, patient, doctor, clinic, schedule, at(day, hhmm), status)


# ── list_doctors ─────────────────────────────────────────────────────────
async def test_list_doctors_shows_active_affiliations_at_the_admins_hospitals_only(
    db, clinic, second_clinic
):
    _, admin = await make_admin(db, clinic)
    verified = await verified_doctor(db, clinic, email="zed.dr@x.com", name="Dr Zed")
    await a_doctor(db, clinic, "Dr Amina", "amina.dr@x.com")  # pending
    await a_doctor(db, second_clinic, "Dr Elsewhere", "elsewhere.dr@x.com")
    await a_doctor(db, clinic, "Dr Rejected", "rejected.dr@x.com", status="rejected")
    left = await a_doctor(db, clinic, "Dr Left", "left.dr@x.com")
    link = (
        await db.execute(select(DoctorAffiliation).where(DoctorAffiliation.doctor_id == left.id))
    ).scalar_one()
    link.status = "inactive"
    await db.commit()

    rows = await list_doctors(db, admin)

    assert [(r.doctor_name, r.status) for r in rows] == [
        ("Dr Amina", "pending"),
        ("Dr Zed", "verified"),
    ]
    assert rows[1] == DoctorAtClinic(
        doctor_id=verified.id,
        clinic_id=clinic.id,
        doctor_name="Dr Zed",
        specialty="Cardiology",
        clinic_name=clinic.name,
        status="verified",
    )


async def test_list_doctors_gives_one_row_per_doctor_and_hospital(db, clinic, second_clinic):
    user, _ = await make_admin(db, clinic)
    both = Actor(
        user_id=user.id,
        role=UserRole.CLINIC_ADMIN.value,
        clinic_ids=frozenset({clinic.id, second_clinic.id}),
    )
    doctor = await verified_doctor(db, clinic, name="Dr Both")
    await add_affiliation(db, doctor.id, second_clinic.id)
    await add_affiliation(db, doctor.id, clinic.id)  # a second active link at the same hospital

    rows = await list_doctors(db, both)

    assert sorted((r.doctor_name, r.clinic_name) for r in rows) == sorted(
        [("Dr Both", clinic.name), ("Dr Both", second_clinic.name)]
    )


async def test_list_doctors_is_for_clinic_admins_only(db, clinic):
    doctor, _, _ = await booking_next_monday(db, clinic)
    impostor = Actor(user_id=doctor.user_id, role="doctor", clinic_ids=frozenset({clinic.id}))
    for actor in (impostor, Actor(user_id=doctor.user_id, role="patient")):
        with pytest.raises(NotFound):
            await list_doctors(db, actor)


# ── overview: the entries ────────────────────────────────────────────────
async def test_overview_groups_rows_into_one_entry_per_day(db, clinic, setup):
    admin, doctor, afternoon = setup
    morning = await add_session(db, doctor, clinic, weekday=MONDAY, start="08:00", end="11:00")
    r_afternoon = await add_away_row(db, afternoon, NEXT_MONDAY)
    r_morning = await add_away_row(db, morning, NEXT_MONDAY)
    window = await add_away_row(
        db, afternoon, NEXT_NEXT_MONDAY, kind="emergency", start="13:00", end="15:00", reason="Sick"
    )

    view = await overview(db, admin, doctor.id, clinic.id)

    first, second = view.entries
    assert (first.day, first.kind, first.start, first.end, first.reason) == (
        NEXT_MONDAY,
        "leave",
        None,
        None,
        None,
    )
    assert len(first.exception_ids) == 2
    assert set(first.exception_ids) == {r_afternoon.id, r_morning.id}
    assert second == AwayEntry(
        day=NEXT_NEXT_MONDAY,
        kind="emergency",
        start=time(13, 0),
        end=time(15, 0),
        reason="Sick",
        exception_ids=(window.id,),
    )


async def test_coming_up_lists_only_today_or_later_live_rows(db, clinic, second_clinic, setup):
    admin, doctor, schedule = setup
    await add_away_row(db, schedule, TODAY - timedelta(days=7))  # past
    today = await add_away_row(db, schedule, TODAY)
    later = await add_away_row(db, schedule, NEXT_MONDAY)
    await add_away_row(db, schedule, NEXT_NEXT_MONDAY, removed=True)  # soft-removed
    await add_away_row(
        db, schedule, NEXT_NEXT_MONDAY + timedelta(days=7), kind="extra", start="19:00", end="20:00"
    )
    # The same doctor's away day at another hospital is not this desk's to show.
    await add_affiliation(db, doctor.id, second_clinic.id)
    other = await add_session(db, doctor, second_clinic, weekday=MONDAY, start="19:00", end="21:00")
    await add_away_row(db, other, NEXT_MONDAY)

    view = await overview(db, admin, doctor.id, clinic.id)

    assert [(e.day, e.exception_ids) for e in view.entries] == [
        (TODAY, (today.id,)),
        (NEXT_MONDAY, (later.id,)),
    ]


# ── overview: weekly hours ───────────────────────────────────────────────
async def test_overview_shows_only_the_hospitals_weekly_hours(db, clinic, second_clinic, setup):
    admin, doctor, _ = setup
    await add_session(db, doctor, clinic, weekday=1, start="09:00", end="13:00", minutes=20)
    gone = await add_session(db, doctor, clinic, weekday=3, start="09:00", end="10:00")
    gone.status = "inactive"
    await add_affiliation(db, doctor.id, second_clinic.id)
    await add_session(db, doctor, second_clinic, weekday=MONDAY, start="19:00", end="21:00")
    await db.commit()

    view = await overview(db, admin, doctor.id, clinic.id)

    assert (view.doctor_name, view.specialty, view.clinic_name) == (
        "Dr Away",
        "Cardiology",
        clinic.name,
    )
    assert view.weekly == [
        WeeklyHours(weekday=0, start=time(12, 0), end=time(18, 0), slot_minutes=15),
        WeeklyHours(weekday=1, start=time(9, 0), end=time(13, 0), slot_minutes=20),
    ]


# ── overview: the affected bookings ──────────────────────────────────────
async def test_overview_lists_affected_bookings_in_two_groups_with_names_and_times(
    db, clinic, second_clinic, setup
):
    admin, doctor, schedule = setup  # setup's own booking: "Pat Booking", NEXT_MONDAY 14:00
    await add_away_row(db, schedule, NEXT_MONDAY)
    await add_away_row(db, schedule, TODAY)
    await book(db, clinic, doctor, schedule, NEXT_MONDAY, "13:00", "Omar Demo", "omar@x.com")
    await book(
        db, clinic, doctor, schedule, NEXT_MONDAY, "14:15", "Hira Noor", "hira@x.com", "checked_in"
    )
    # A patient already waiting at the clinic is still shown after their slot time passed.
    await book(
        db, clinic, doctor, schedule, TODAY, "12:30", "Wali Waiting", "wali@x.com", "checked_in"
    )
    # Not shown: a booked time that has passed, a cancelled booking, a booking in extra
    # hours (outside the session's own hours), and bookings of other doctors or hospitals.
    await book(db, clinic, doctor, schedule, TODAY, "12:15", "Late Lina", "lina@x.com")
    await book(
        db, clinic, doctor, schedule, NEXT_MONDAY, "15:00", "Cancel Cara", "cara@x.com", "cancelled"
    )
    await book(db, clinic, doctor, schedule, NEXT_MONDAY, "18:30", "Extra Eve", "eve@x.com")
    other_doctor, other_schedule = await todays_session(
        db, clinic, email="other.dr@x.com", name="Dr Other"
    )
    await add_away_row(db, other_schedule, NEXT_MONDAY)
    await book(
        db, clinic, other_doctor, other_schedule, NEXT_MONDAY, "14:00", "Other Olu", "olu@x.com"
    )
    await add_affiliation(db, doctor.id, second_clinic.id)
    elsewhere = await add_session(
        db, doctor, second_clinic, weekday=MONDAY, start="19:00", end="21:00"
    )
    await add_away_row(db, elsewhere, NEXT_MONDAY)
    await book(
        db, second_clinic, doctor, elsewhere, NEXT_MONDAY, "20:00", "Foreign Fay", "fay@x.com"
    )

    view = await overview(db, admin, doctor.id, clinic.id)

    assert [(line.patient_name, line.status) for line in view.need_new_time] == [
        ("Omar Demo", "booked"),
        ("Pat Booking", "booked"),
    ]
    assert [line.starts_at for line in view.need_new_time] == [
        at(NEXT_MONDAY, "13:00"),
        at(NEXT_MONDAY, "14:00"),
    ]
    assert view.need_new_time[0].starts_at.hour == 13  # Pakistan wall-clock time, not UTC
    assert [(line.patient_name, line.status) for line in view.at_clinic] == [
        ("Wali Waiting", "checked_in"),
        ("Hira Noor", "checked_in"),
    ]
    # The desk sees a name and a time, nothing else about the patient.
    assert set(AffectedLine.__dataclass_fields__) == {
        "appointment_id",
        "patient_name",
        "starts_at",
        "status",
    }


async def test_a_window_away_flags_only_the_bookings_inside_it(db, clinic, setup):
    admin, doctor, schedule = setup  # Pat Booking at 14:00
    await add_away_row(db, schedule, NEXT_MONDAY, start="13:00", end="14:15")
    await book(db, clinic, doctor, schedule, NEXT_MONDAY, "14:15", "Back To Back", "b2b@x.com")
    await book(db, clinic, doctor, schedule, NEXT_MONDAY, "16:00", "Outside Ola", "ola@x.com")

    view = await overview(db, admin, doctor.id, clinic.id)

    assert [line.patient_name for line in view.need_new_time] == ["Pat Booking"]


async def test_overview_without_an_away_day_has_no_affected_bookings(db, clinic, setup):
    admin, doctor, _ = setup

    view = await overview(db, admin, doctor.id, clinic.id)

    assert (view.entries, view.need_new_time, view.at_clinic) == ([], [], [])


async def test_overview_reads_the_patients_name_and_nothing_else_about_them(db, clinic, setup):
    admin, doctor, schedule = setup
    await add_away_row(db, schedule, NEXT_MONDAY)
    seen: list[str] = []
    sync = db.sync_session.get_bind()

    def spy(conn, cursor, statement, *args):
        seen.append(statement.lower())

    event.listen(sync, "before_cursor_execute", spy)
    try:
        view = await overview(db, admin, doctor.id, clinic.id)
    finally:
        event.remove(sync, "before_cursor_execute", spy)

    assert len(view.need_new_time) == 1
    text = "\n".join(seen)
    assert "patient.full_name" in text
    for forbidden in (
        "passport_uid",
        "date_of_birth",
        "blood_group",
        "emergency_contact",
        "user_profile",
        "phone",
        "email",
    ):
        assert forbidden not in text, forbidden


# ── overview: scope ──────────────────────────────────────────────────────
async def test_overview_for_another_hospitals_admin_is_not_found(db, clinic, second_clinic, setup):
    _, doctor, schedule = setup
    await add_away_row(db, schedule, NEXT_MONDAY)
    _, other_admin = await make_admin(db, second_clinic, email="other.admin@x.com")
    patient = Actor(user_id=doctor.user_id, role="patient")
    impostor = Actor(user_id=doctor.user_id, role="doctor", clinic_ids=frozenset({clinic.id}))

    for actor in (other_admin, patient, impostor):
        with pytest.raises(NotFound):
            await overview(db, actor, doctor.id, clinic.id)
    # The other admin naming their own hospital: the doctor is not linked there.
    with pytest.raises(NotFound):
        await overview(db, other_admin, doctor.id, second_clinic.id)


async def test_overview_of_an_unknown_doctor_or_an_inactive_link_is_not_found(db, clinic, setup):
    admin, doctor, _ = setup
    with pytest.raises(NotFound):
        await overview(db, admin, clinic.id, clinic.id)  # not a doctor id
    link = (
        await db.execute(select(DoctorAffiliation).where(DoctorAffiliation.doctor_id == doctor.id))
    ).scalar_one()
    link.status = "inactive"
    await db.commit()
    with pytest.raises(NotFound):
        await overview(db, admin, doctor.id, clinic.id)
