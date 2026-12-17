"""S1 T3: a clinic admin records and removes a doctor's away days.

Scope is the heart of it: only an admin of the doctor's own hospital may act,
and only on that hospital's sessions; everyone else gets one uniform
`NotFound`. Writes are all or nothing, and saving the same range twice adds no
twin rows. Time is frozen at Monday 12 October 2026, 13:00 in Pakistan.
"""

from __future__ import annotations

import json
from datetime import date, time, timedelta

import pytest
from app.db.models import AuditLog, DoctorAffiliation, ScheduleException, ScheduleExceptionType
from app.deps import Actor
from app.errors import ListFull, NotFound, ScheduleConflict, ValidationFailed
from app.schedule import service as schedule_service
from app.schedule.admin_service import AwayResult, add_away, remove_away
from app.schedule.schemas import MAX_AWAY_DAYS, AwayCreate, TimeOffCreate
from pydantic import ValidationError
from sqlalchemy import func, select

from tests.away_helpers import NEXT_MONDAY, add_away_row, booking_next_monday
from tests.booking_helpers import MONDAY, TODAY, add_session, freeze
from tests.conftest import add_affiliation
from tests.queue_helpers import make_admin

NEXT_WEDNESDAY = NEXT_MONDAY + timedelta(days=2)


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


def away(
    date_from: date = NEXT_MONDAY,
    date_to: date = NEXT_WEDNESDAY,
    start: str = "",
    end: str = "",
    **kw,
) -> AwayCreate:
    return AwayCreate(
        date_from=date_from.isoformat(),
        date_to=date_to.isoformat(),
        start_time=start,
        end_time=end,
        **kw,
    )


async def live_rows(db, *schedules) -> list[ScheduleException]:
    stmt = (
        select(ScheduleException)
        .where(ScheduleException.removed_at.is_(None))
        .execution_options(populate_existing=True)
    )
    if schedules:
        stmt = stmt.where(ScheduleException.schedule_id.in_([s.id for s in schedules]))
    return list((await db.execute(stmt)).scalars().all())


async def audits(db, action: str) -> list[AuditLog]:
    return list(
        (await db.execute(select(AuditLog).where(AuditLog.action == action))).scalars().all()
    )


def doctor_actor(doctor) -> Actor:
    return Actor(user_id=doctor.user_id, role="doctor", is_verified_doctor=True)


# ── Saving ───────────────────────────────────────────────────────────────
async def test_an_admin_saves_away_days_for_a_doctor_at_their_hospital(db, clinic, setup):
    admin, doctor, schedule = setup
    result = await add_away(db, admin, doctor.id, clinic.id, away())

    assert result == AwayResult(days_saved=1, rows_saved=1, rows_skipped=0)
    [row] = await live_rows(db)
    assert (row.schedule_id, row.exception_date, row.kind) == (
        schedule.id,
        NEXT_MONDAY,
        ScheduleExceptionType.LEAVE,
    )
    assert (row.start_time, row.end_time) == (None, None)
    [entry] = await audits(db, "schedule.exception.add")
    assert entry.actor_role == "admin"
    assert entry.actor_user_id == admin.user_id
    assert json.loads(entry.detail)["resource_id"] == str(row.id)


async def test_emergency_and_a_time_window_are_saved_as_given(db, clinic, setup):
    admin, doctor, _ = setup
    body = away(start="10:00", end="14:00", emergency="on", reason="Family matter")
    result = await add_away(db, admin, doctor.id, clinic.id, body)

    assert result.rows_saved == 1
    [row] = await live_rows(db)
    assert row.kind is ScheduleExceptionType.EMERGENCY
    # The window's intersection with the 12:00-18:00 session.
    assert (row.start_time, row.end_time) == (time(12, 0), time(14, 0))
    assert row.reason == "Family matter"
    [entry] = await audits(db, "schedule.exception.add")
    detail = json.loads(entry.detail)
    assert detail["reason_length"] == len("Family matter")
    assert "Family matter" not in entry.detail


async def test_a_range_with_no_session_refuses_nothing_to_block(db, clinic, setup):
    admin, doctor, _ = setup
    tuesday = NEXT_MONDAY + timedelta(days=1)
    with pytest.raises(ValidationFailed) as exc:
        await add_away(db, admin, doctor.id, clinic.id, away(tuesday, tuesday + timedelta(days=2)))
    assert exc.value.details["fields"] == {"__all__": "errors.schedule_nothing_to_block"}
    await db.rollback()
    assert await live_rows(db) == []


async def test_saving_the_same_range_twice_adds_no_rows(db, clinic, setup):
    admin, doctor, _ = setup
    await add_away(db, admin, doctor.id, clinic.id, away())
    second = await add_away(db, admin, doctor.id, clinic.id, away())

    assert second == AwayResult(days_saved=0, rows_saved=0, rows_skipped=1)
    assert len(await live_rows(db)) == 1
    assert len(await audits(db, "schedule.exception.add")) == 1


async def test_a_window_inside_a_whole_day_is_skipped_but_a_wider_one_is_not(db, clinic, setup):
    admin, doctor, _ = setup
    await add_away(db, admin, doctor.id, clinic.id, away(start="13:00", end="15:00"))
    inside = await add_away(db, admin, doctor.id, clinic.id, away(start="13:30", end="14:30"))
    assert (inside.rows_saved, inside.rows_skipped) == (0, 1)
    wider = await add_away(db, admin, doctor.id, clinic.id, away())
    assert (wider.rows_saved, wider.rows_skipped) == (1, 0)
    assert len(await live_rows(db)) == 2


async def test_only_the_admins_hospital_is_blocked_for_a_doctor_at_two_hospitals(
    db, clinic, second_clinic, setup
):
    admin, doctor, schedule = setup
    await add_affiliation(db, doctor.id, second_clinic.id)
    other = await add_session(db, doctor, second_clinic, weekday=MONDAY, start="19:00", end="21:00")

    result = await add_away(db, admin, doctor.id, clinic.id, away())

    assert result.rows_saved == 1
    [row] = await live_rows(db)
    assert row.schedule_id == schedule.id
    assert await live_rows(db, other) == []


async def test_another_hospitals_admin_and_non_admins_get_not_found(
    db, clinic, second_clinic, setup
):
    _, doctor, schedule = setup
    row = await add_away_row(db, schedule)
    _, other_admin = await make_admin(db, second_clinic, email="other.admin@x.com")
    patient = Actor(user_id=doctor.user_id, role="patient")
    # An admin whose token claims the clinic but whose role is not admin is still refused.
    impostor = Actor(user_id=doctor.user_id, role="doctor", clinic_ids=frozenset({clinic.id}))

    for actor in (other_admin, doctor_actor(doctor), patient, impostor):
        with pytest.raises(NotFound):
            await add_away(db, actor, doctor.id, clinic.id, away())
        with pytest.raises(NotFound):
            await remove_away(db, actor, doctor.id, clinic.id, [row.id])
    # The other admin naming their own hospital: the doctor is not linked there.
    with pytest.raises(NotFound):
        await add_away(db, other_admin, doctor.id, second_clinic.id, away())

    await db.rollback()
    assert [r.id for r in await live_rows(db)] == [row.id]
    assert await audits(db, "schedule.exception.add") == []
    assert await audits(db, "schedule.exception.remove") == []


async def test_an_inactive_link_or_an_unknown_doctor_is_not_found(db, clinic, setup):
    admin, doctor, _ = setup
    link = (
        await db.execute(select(DoctorAffiliation).where(DoctorAffiliation.doctor_id == doctor.id))
    ).scalar_one()
    with pytest.raises(NotFound):
        await add_away(db, admin, link.id, clinic.id, away())  # not a doctor id
    link.status = "inactive"
    await db.commit()
    with pytest.raises(NotFound):
        await add_away(db, admin, doctor.id, clinic.id, away())


async def test_scope_is_checked_before_the_lock(db, clinic, second_clinic, setup, monkeypatch):
    _, doctor, schedule = setup
    row = await add_away_row(db, schedule)
    _, other_admin = await make_admin(db, second_clinic, email="other.admin@x.com")
    calls: list[str] = []
    real = schedule_service.lock_doctor

    async def spy(session, doctor_id):
        calls.append("lock")
        await real(session, doctor_id)

    monkeypatch.setattr(schedule_service, "lock_doctor", spy)
    with pytest.raises(NotFound):
        await add_away(db, other_admin, doctor.id, clinic.id, away())
    with pytest.raises(NotFound):
        await remove_away(db, other_admin, doctor.id, clinic.id, [row.id])
    assert calls == []

    admin = setup[0]
    week_later = NEXT_MONDAY + timedelta(days=7)
    await add_away(db, admin, doctor.id, clinic.id, away(week_later, week_later))
    assert calls == ["lock"]


# ── Input rules (the schema; no database) ────────────────────────────────
def first_msg(exc: pytest.ExceptionInfo[ValidationError]) -> str:
    return exc.value.errors()[0]["msg"]


def test_past_dates_and_bad_ranges_are_refused_by_the_schema():
    yesterday = TODAY - timedelta(days=1)
    with pytest.raises(ValidationError) as exc:
        away(yesterday, TODAY)
    assert first_msg(exc) == "errors.schedule_past_date"

    with pytest.raises(ValidationError) as exc:
        away(NEXT_MONDAY, NEXT_MONDAY - timedelta(days=1))
    assert first_msg(exc) == "errors.schedule_range_invalid"

    assert MAX_AWAY_DAYS == 31
    ok = away(TODAY, TODAY + timedelta(days=30))  # 31 days, inclusive
    assert (ok.date_to - ok.date_from).days + 1 == 31
    with pytest.raises(ValidationError) as exc:
        away(TODAY, TODAY + timedelta(days=31))
    assert first_msg(exc) == "errors.away_span_too_long"

    with pytest.raises(ValidationError) as exc:
        away(start="10:00", end="")
    assert first_msg(exc) == "errors.schedule_time_invalid"
    with pytest.raises(ValidationError) as exc:
        AwayCreate(date_from=NEXT_MONDAY, date_to=NEXT_MONDAY, start_time="10:00")
    assert first_msg(exc) == "errors.schedule_time_invalid"
    with pytest.raises(ValidationError) as exc:
        away(start="", end="10:00")
    assert first_msg(exc) == "errors.schedule_time_invalid"

    with pytest.raises(ValidationError) as exc:
        away(start="14:00", end="10:00")
    assert first_msg(exc) == "errors.schedule_time_order"

    with pytest.raises(ValidationError) as exc:
        away(clinic_id="00000000-0000-0000-0000-000000000000")
    assert exc.value.errors()[0]["type"] == "extra_forbidden"

    body = away(emergency="on", reason="  ")
    assert (body.emergency, body.reason, body.start_time, body.end_time) == (
        True,
        None,
        None,
        None,
    )
    assert list(AwayCreate.model_fields) == [
        "date_from",
        "date_to",
        "start_time",
        "end_time",
        "emergency",
        "reason",
    ]


# ── The 200-row cap ──────────────────────────────────────────────────────
async def test_the_200_row_cap_saves_nothing(db, clinic, setup):
    admin, doctor, schedule = setup
    doctor_id, clinic_id = doctor.id, clinic.id  # plain values survive the rollback
    far = date(2027, 6, 1)
    for i in range(199):  # Ruling R2: any live rows that satisfy the table's checks
        db.add(
            ScheduleException(
                schedule_id=schedule.id,
                exception_date=far + timedelta(days=i),
                kind=ScheduleExceptionType.LEAVE,
                start_time=time(12, 0),
                end_time=time(12, 15),
            )
        )
    await db.commit()

    two_mondays = away(NEXT_MONDAY, NEXT_MONDAY + timedelta(days=7))
    with pytest.raises(ListFull):
        await add_away(db, admin, doctor_id, clinic_id, two_mondays)

    await db.rollback()
    count = await db.scalar(select(func.count()).select_from(ScheduleException))
    assert count == 199
    assert await audits(db, "schedule.exception.add") == []

    # One more fits exactly (200).
    one_monday = away(NEXT_MONDAY, NEXT_MONDAY)
    assert (await add_away(db, admin, doctor_id, clinic_id, one_monday)).rows_saved == 1


# ── Removing ─────────────────────────────────────────────────────────────
async def test_removing_an_entry_removes_all_its_rows_and_audits_them(db, clinic, setup):
    admin, doctor, schedule = setup
    morning = await add_session(db, doctor, clinic, weekday=MONDAY, start="08:00", end="11:00")
    result = await add_away(db, admin, doctor.id, clinic.id, away(NEXT_MONDAY, NEXT_MONDAY))
    assert (result.days_saved, result.rows_saved) == (1, 2)
    rows = await live_rows(db, schedule, morning)
    assert len(rows) == 2

    removed = await remove_away(db, admin, doctor.id, clinic.id, [r.id for r in rows])

    assert removed == 2
    assert await live_rows(db) == []
    entries = await audits(db, "schedule.exception.remove")
    assert len(entries) == 2
    assert {e.actor_role for e in entries} == {"admin"}
    assert {json.loads(e.detail)["resource_id"] for e in entries} == {str(r.id) for r in rows}


async def test_rows_of_another_hospital_or_the_past_cannot_be_removed(
    db, clinic, second_clinic, setup
):
    admin, doctor, schedule = setup
    await add_affiliation(db, doctor.id, second_clinic.id)
    other = await add_session(db, doctor, second_clinic, weekday=MONDAY, start="19:00", end="21:00")
    mine = await add_away_row(db, schedule)
    theirs = await add_away_row(db, other)
    past = await add_away_row(db, schedule, TODAY - timedelta(days=7))
    extra = await add_away_row(db, schedule, kind="extra", start="18:00", end="19:00")
    # Plain values survive the rollbacks below.
    doctor_id, clinic_id = doctor.id, clinic.id
    mine, theirs, past, extra = mine.id, theirs.id, past.id, extra.id

    for ids in ([theirs], [mine, theirs], [extra], [mine, mine], []):
        with pytest.raises(NotFound):
            await remove_away(db, admin, doctor_id, clinic_id, ids)
        await db.rollback()
    with pytest.raises(ValidationFailed) as exc:
        await remove_away(db, admin, doctor_id, clinic_id, [mine, past])
    assert exc.value.details["fields"] == {"__all__": "errors.schedule_past_date"}
    await db.rollback()

    assert {r.id for r in await live_rows(db)} == {mine, theirs, past, extra}
    assert await audits(db, "schedule.exception.remove") == []


async def test_removal_that_would_expose_a_session_under_extra_hours_is_refused(db, clinic, setup):
    admin, doctor, schedule = setup
    row = await add_away_row(db, schedule)  # whole session away ...
    await add_away_row(db, schedule, kind="extra", start="13:00", end="14:00")  # ... extra inside
    with pytest.raises(ScheduleConflict):
        await remove_away(db, admin, doctor.id, clinic.id, [row.id])
    assert await audits(db, "schedule.exception.remove") == []


async def test_a_removed_row_cannot_be_removed_again(db, clinic, setup):
    admin, doctor, schedule = setup
    row = await add_away_row(db, schedule)
    assert await remove_away(db, admin, doctor.id, clinic.id, [row.id]) == 1
    with pytest.raises(NotFound):
        await remove_away(db, admin, doctor.id, clinic.id, [row.id])


# ── The doctor's own path is unchanged ───────────────────────────────────
async def test_the_doctors_own_time_off_still_audits_as_doctor(db, clinic, setup):
    _, doctor, _ = setup
    body = TimeOffCreate(exception_date=NEXT_MONDAY.isoformat())
    await schedule_service.add_time_off(db, doctor_actor(doctor), body)
    [entry] = await audits(db, "schedule.exception.add")
    assert entry.actor_role == "doctor"


async def test_the_doctor_sees_and_can_remove_an_admin_recorded_away_day(db, clinic, setup):
    admin, doctor, _ = setup
    await add_away(db, admin, doctor.id, clinic.id, away())
    [row] = await live_rows(db)

    loaded = await schedule_service.load(db, doctor)
    assert row.id in loaded.exception_rows

    await schedule_service.remove_exception(db, doctor_actor(doctor), row.id)
    assert await live_rows(db) == []
    [entry] = await audits(db, "schedule.exception.remove")
    assert entry.actor_role == "doctor"
