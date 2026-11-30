"""S1 follow-up: the "Doctor away" box on the desk's and the doctor's queue.

"Now" is Monday 12 October 2026, 13:00 in Pakistan; the session runs 12:00-18:00."""

from __future__ import annotations

from datetime import time

import pytest
from app.db.types import utcnow
from app.deps import Actor
from app.queueing import service
from app.schedule import away
from sqlalchemy import event

from tests.away_helpers import add_away_row, arrival, clock, desk_today
from tests.booking_helpers import MONDAY, TODAY, add_session, freeze
from tests.queue_helpers import make_admin, todays_session


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    freeze(monkeypatch)


def names(lines) -> list[str]:
    return [line.patient_name for line in lines]


def boxed(board) -> dict[str, tuple[str, bool, bool]]:
    """name -> (state, can_check_in, can_send_in)"""
    return {
        a.line.patient_name: (a.line.state, a.can_check_in, a.can_send_in)
        for box in board.away
        for a in box.lines
    }


def listed(board) -> list[str]:
    return [
        name
        for v in board.sessions
        for name in names([*([v.in_room] if v.in_room else []), *v.waiting, *v.expected, *v.seen])
    ]


async def test_a_whole_session_away_puts_everyone_in_one_box(db, clinic):
    doctor, schedule, admin = await desk_today(db, clinic)
    await arrival(db, clinic, doctor, schedule, 1, "14:00", token=1)
    await arrival(db, clinic, doctor, schedule, 2, "14:15", token=2, state="in_room")
    await arrival(db, clinic, doctor, schedule, 3, "14:30")
    await add_away_row(db, schedule, TODAY)

    board = await service.admin_board(db, admin)

    assert board.sessions == []
    [box] = board.away
    assert (box.doctor_name, box.clinic_name) == ("Dr Queue", "Shifa International")
    assert [
        (a.line.patient_name, a.line.state, a.can_check_in, a.can_send_in) for a in box.lines
    ] == [
        ("Patient 2", "in_room", False, False),
        ("Patient 1", "waiting", False, False),
        ("Patient 3", "expected", False, False),
    ]


async def test_some_hours_away_leave_the_others_in_the_normal_queue(db, clinic):
    doctor, schedule, admin = await desk_today(db, clinic)
    await arrival(db, clinic, doctor, schedule, 1, "12:45", token=1)
    await arrival(db, clinic, doctor, schedule, 2, "14:15")
    await arrival(db, clinic, doctor, schedule, 3, "16:00")
    await add_away_row(db, schedule, TODAY, start="14:00", end="15:00")

    board = await service.admin_board(db, admin)

    assert boxed(board) == {"Patient 2": ("expected", True, False)}  # the doctor is still there
    first, second = board.sessions
    assert (first.start, first.end) == (time(12), time(14))
    assert names(first.waiting) == ["Patient 1"]
    assert (second.start, names(second.expected)) == (time(15), ["Patient 3"])
    assert sorted(listed(board)) == ["Patient 1", "Patient 3"]  # nobody twice


async def test_earlier_waiting_patients_join_the_box_only_while_the_doctor_is_away(
    db, clinic, monkeypatch
):
    doctor, schedule, admin = await desk_today(db, clinic)
    await arrival(db, clinic, doctor, schedule, 1, "12:45", token=1)
    await arrival(db, clinic, doctor, schedule, 2, "14:15", token=2)
    await add_away_row(db, schedule, TODAY, start="14:00", end="15:00")

    clock(monkeypatch, "14:30")
    during = await service.admin_board(db, admin)
    assert boxed(during) == {
        "Patient 1": ("waiting", False, False),
        "Patient 2": ("waiting", False, False),
    }
    assert listed(during) == []

    clock(monkeypatch, "15:30")
    after = await service.admin_board(db, admin)
    assert boxed(after) == {"Patient 2": ("waiting", False, True)}
    assert names(after.sessions[0].waiting) == ["Patient 1"]


async def test_an_absence_to_the_end_of_the_session_never_gives_send_in_back(
    db, clinic, monkeypatch
):
    doctor, schedule, admin = await desk_today(db, clinic)
    await arrival(db, clinic, doctor, schedule, 1, "13:00", token=1)
    await arrival(db, clinic, doctor, schedule, 2, "16:15", token=2)
    await add_away_row(db, schedule, TODAY, start="16:00", end="18:00")
    clock(monkeypatch, "19:00")

    assert boxed(await service.admin_board(db, admin)) == {
        "Patient 1": ("waiting", False, False),
        "Patient 2": ("waiting", False, False),
    }


async def test_a_booking_running_into_the_absence_is_in_the_box_only_but_still_counted(db, clinic):
    doctor, schedule, admin = await desk_today(db, clinic)
    await arrival(db, clinic, doctor, schedule, 1, "14:00")
    await add_away_row(db, schedule, TODAY, start="14:10", end="15:00")

    board = await service.admin_board(db, admin)

    assert list(boxed(board)) == ["Patient 1"]
    assert board.sessions[0].expected == () and board.sessions[0].used == 1


async def test_a_box_patient_in_the_room_marks_the_room_as_taken(db, clinic, monkeypatch):
    doctor, schedule, admin = await desk_today(db, clinic)
    await arrival(db, clinic, doctor, schedule, 1, "14:15", token=1, state="in_room")
    await arrival(db, clinic, doctor, schedule, 2, "16:00", token=2)
    await add_away_row(db, schedule, TODAY, start="14:00", end="15:00")
    clock(monkeypatch, "15:30")

    board = await service.admin_board(db, admin)

    assert [v.in_room for v in board.sessions] == [None, None]
    assert [v.room_taken_elsewhere for v in board.sessions] == [True, True]


async def test_extra_hours_over_a_whole_day_absence(db, clinic, monkeypatch):
    doctor, schedule, admin = await desk_today(db, clinic)
    await arrival(db, clinic, doctor, schedule, 1, "16:00")
    await add_away_row(db, schedule, TODAY)
    await add_away_row(db, schedule, TODAY, kind="extra", start="13:00", end="15:00")

    during = await service.admin_board(db, admin)
    assert boxed(during) == {"Patient 1": ("expected", True, False)}
    clock(monkeypatch, "15:30")
    after = await service.admin_board(db, admin)
    assert boxed(after) == {"Patient 1": ("expected", False, False)}


async def test_another_session_the_same_day_is_untouched(db, clinic):
    doctor, schedule, admin = await desk_today(db, clinic)
    morning = await add_session(db, doctor, clinic, weekday=MONDAY, start="08:00", end="11:00")
    await arrival(db, clinic, doctor, morning, 1, "09:00", token=1)
    await arrival(db, clinic, doctor, schedule, 2, "14:00")
    await add_away_row(db, schedule, TODAY)

    board = await service.admin_board(db, admin)

    assert list(boxed(board)) == ["Patient 2"]
    [view] = board.sessions
    assert names(view.waiting) == ["Patient 1"] and not view.room_taken_elsewhere


async def test_the_doctor_sees_the_box_and_another_hospital_sees_nothing(db, clinic, second_clinic):
    doctor, schedule, _ = await desk_today(db, clinic)
    await arrival(db, clinic, doctor, schedule, 1, "14:00")
    await add_away_row(db, schedule, TODAY)
    _, other = await make_admin(db, second_clinic, email="other.admin@x.com")
    me = Actor(user_id=doctor.user_id, role="doctor", is_verified_doctor=True)

    assert list(boxed(await service.doctor_board(db, me))) == ["Patient 1"]
    assert (await service.admin_board(db, other)).away == ()


async def test_a_removed_absence_and_an_absence_with_nobody_make_no_box(db, clinic):
    doctor, schedule, admin = await desk_today(db, clinic)
    row = await add_away_row(db, schedule, TODAY)
    empty = await service.admin_board(db, admin)
    assert (empty.sessions, empty.away) == ([], ())

    await arrival(db, clinic, doctor, schedule, 1, "14:00")
    row.removed_at = utcnow()
    await db.commit()
    board = await service.admin_board(db, admin)
    assert board.away == () and names(board.sessions[0].expected) == ["Patient 1"]


@pytest.fixture
def seen(engine):
    rows: list[str] = []

    def spy(conn, cursor, statement, *args):
        rows.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", spy)
    yield rows
    event.remove(engine.sync_engine, "before_cursor_execute", spy)


async def test_two_doctors_away_cost_one_away_read_and_one_booking_read(
    db, clinic, monkeypatch, seen
):
    doctor, schedule, admin = await desk_today(db, clinic)
    other, other_schedule = await todays_session(db, clinic, email="two.dr@x.com", name="Dr Two")
    await arrival(db, clinic, doctor, schedule, 1, "14:00")
    await arrival(db, clinic, other, other_schedule, 2, "14:00")
    await add_away_row(db, schedule, TODAY)
    await add_away_row(db, other_schedule, TODAY)
    calls = []
    real = away.day_sessions

    async def counting(*args, **kwargs):
        calls.append(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(away, "day_sessions", counting)
    seen.clear()

    board = await service.admin_board(db, admin)

    assert [b.doctor_name for b in board.away] == ["Dr Queue", "Dr Two"]
    assert len(calls) == 1
    assert sum("FROM appointment JOIN patient" in s for s in seen) == 1


async def test_someone_from_another_window_in_the_room_marks_the_room_as_taken(
    db, clinic, monkeypatch
):
    # Final review: the room is one for the whole day, so a window must not call it
    # free while a patient listed in another window is in it.
    doctor, schedule, admin = await desk_today(db, clinic)
    await arrival(db, clinic, doctor, schedule, 1, "13:30", token=1, state="in_room")
    await arrival(db, clinic, doctor, schedule, 2, "15:00", token=2)
    await add_away_row(db, schedule, TODAY, start="14:00", end="15:00")
    clock(monkeypatch, "15:30")

    first, second = (await service.admin_board(db, admin)).sessions

    assert names([first.in_room]) == ["Patient 1"] and not first.room_taken_elsewhere
    assert second.in_room is None and second.room_taken_elsewhere


async def test_places_on_the_cards_count_the_whole_cut_day(db, clinic, monkeypatch):
    # Final review: the cards must number patients as the patients' own pages do.
    doctor, schedule, admin = await desk_today(db, clinic)
    await arrival(db, clinic, doctor, schedule, 1, "13:30", token=1)
    await arrival(db, clinic, doctor, schedule, 2, "15:00", token=2)
    await arrival(db, clinic, doctor, schedule, 3, "14:15", token=3)  # in the box
    await arrival(db, clinic, doctor, schedule, 4, "15:15", token=4)
    await add_away_row(db, schedule, TODAY, start="14:00", end="15:00")
    clock(monkeypatch, "15:30")

    first, second = (await service.admin_board(db, admin)).sessions

    assert [(ln.patient_name, ln.place) for ln in first.waiting] == [("Patient 1", 1)]
    assert [(ln.patient_name, ln.place) for ln in second.waiting] == [
        ("Patient 2", 2),
        ("Patient 4", 3),
    ]


async def test_a_day_without_away_time_leaves_places_to_each_card(db, clinic):
    doctor, schedule, admin = await desk_today(db, clinic)
    await arrival(db, clinic, doctor, schedule, 1, "13:30", token=1)

    [view] = (await service.admin_board(db, admin)).sessions

    assert [ln.place for ln in view.waiting] == [None]
