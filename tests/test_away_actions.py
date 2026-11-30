"""S1 follow-up: what the desk may do while a doctor is away today.

"Now" is Monday 12 October 2026, 13:00 in Pakistan; the session runs 12:00-18:00."""

from __future__ import annotations

import pytest
from app.db.types import utcnow
from app.errors import QueueRefused
from app.queueing import service

from tests.away_helpers import add_away_row, arrival, clock, desk_today
from tests.booking_helpers import TODAY, freeze, make_patient
from tests.queue_helpers import entry_of


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    freeze(monkeypatch)


async def reason(call) -> str:
    with pytest.raises(QueueRefused) as exc:
        await call
    return exc.value.reason


async def setup(db, clinic, *away_hours):
    doctor, schedule, admin = await desk_today(db, clinic)
    row = await add_away_row(
        db,
        schedule,
        TODAY,
        **({"start": away_hours[0], "end": away_hours[1]} if away_hours else {}),
    )

    async def patient(n, hhmm, **kwargs):
        return (await arrival(db, clinic, doctor, schedule, n, hhmm, **kwargs))[0]

    return admin, patient, row


async def places(db, *appointments) -> list[int]:
    return [(await entry_of(db, a)).token_number for a in appointments]


# ── Check in ─────────────────────────────────────────────────────────────
async def test_a_flagged_patient_checks_in_while_the_doctor_is_there(db, clinic):
    admin, patient, _ = await setup(db, clinic, "14:00", "15:00")
    a = await patient(1, "14:15")
    await service.check_in(db, admin, a.id)
    assert (await entry_of(db, a)).state == "waiting"


async def test_a_flagged_patient_checks_in_once_the_doctor_is_back(db, clinic, monkeypatch):
    admin, patient, _ = await setup(db, clinic, "14:00", "15:00")
    a = await patient(1, "14:15")
    clock(monkeypatch, "15:30")
    await service.check_in(db, admin, a.id)
    assert (await entry_of(db, a)).state == "waiting"


@pytest.mark.parametrize(
    ("hours", "booked", "now", "expected"),
    [
        (("14:00", "15:00"), "14:15", "14:30", "doctor_away"),
        (("14:00", "15:00"), "14:15", "18:30", "session_over"),
        (("16:00", "18:00"), "16:15", "19:00", "doctor_away"),
    ],
)
async def test_when_a_flagged_check_in_is_refused(
    db, clinic, monkeypatch, hours, booked, now, expected
):
    admin, patient, _ = await setup(db, clinic, *hours)
    a = await patient(1, booked)
    clock(monkeypatch, now)
    assert await reason(service.check_in(db, admin, a.id)) == expected


async def test_a_late_patient_waits_out_the_absence_and_then_checks_in(db, clinic, monkeypatch):
    admin, patient, _ = await setup(db, clinic, "13:30", "15:00")
    a = await patient(1, "12:45")
    clock(monkeypatch, "14:00")
    assert await reason(service.check_in(db, admin, a.id)) == "doctor_away"
    clock(monkeypatch, "15:30")
    await service.check_in(db, admin, a.id)
    board = await service.admin_board(db, admin)
    assert [line.patient_name for line in board.sessions[0].waiting] == ["Patient 1"]


async def test_places_stay_unique_when_the_absence_is_removed(db, clinic):
    admin, patient, row = await setup(db, clinic, "14:00", "15:00")
    flagged, later = await patient(1, "14:15"), await patient(2, "16:00")
    await service.check_in(db, admin, flagged.id)
    await service.check_in(db, admin, later.id)
    assert await places(db, flagged, later) == [1, 2]

    row.removed_at = utcnow()
    await db.commit()
    [view] = (await service.admin_board(db, admin)).sessions
    assert [line.patient_name for line in view.waiting] == ["Patient 1", "Patient 2"]


# ── Send in, the room, moves ─────────────────────────────────────────────
async def test_send_in_waits_for_the_doctor(db, clinic, monkeypatch):
    admin, patient, _ = await setup(db, clinic, "14:00", "15:00")
    flagged = await patient(1, "14:15", token=1)
    earlier = await patient(2, "12:45", token=2)
    clock(monkeypatch, "14:30")
    for appointment in (flagged, earlier):
        entry = await entry_of(db, appointment)
        assert await reason(service.send_in(db, admin, entry.id)) == "doctor_away"
    clock(monkeypatch, "15:30")
    await service.send_in(db, admin, (await entry_of(db, flagged)).id)
    assert (await entry_of(db, flagged)).state == "in_room"


async def test_one_room_even_across_the_cut_session(db, clinic, monkeypatch):
    admin, patient, _ = await setup(db, clinic, "14:00", "15:00")
    inside = await patient(1, "14:15", token=1, state="in_room")
    later = await patient(2, "16:00", token=2)
    clock(monkeypatch, "15:30")
    entry = await entry_of(db, later)
    assert await reason(service.send_in(db, admin, entry.id)) == "room_occupied"
    await service.mark_seen(db, admin, (await entry_of(db, inside)).id)
    await service.send_in(db, admin, (await entry_of(db, later)).id)
    assert (await entry_of(db, later)).state == "in_room"


async def test_put_back_and_mark_seen_work_in_the_box(db, clinic):
    admin, patient, _ = await setup(db, clinic)  # the whole session
    first = await patient(1, "14:00", token=1, state="in_room")
    await service.put_back(db, admin, (await entry_of(db, first)).id)
    assert (await entry_of(db, first)).state == "waiting"
    entry = await entry_of(db, first)
    assert await reason(service.send_in(db, admin, entry.id)) == "doctor_away"

    second = await patient(2, "14:15", token=2, state="in_room")
    await service.mark_seen(db, admin, (await entry_of(db, second)).id)
    assert (await entry_of(db, second)).state == "served"


async def test_box_patients_cannot_be_moved_and_moves_skip_them(db, clinic, monkeypatch):
    admin, patient, _ = await setup(db, clinic, "14:10", "15:00")
    flagged = await patient(1, "14:00", token=1)  # runs into the absence, inside the first window
    b, c = await patient(2, "13:00", token=2), await patient(3, "13:15", token=3)
    clock(monkeypatch, "15:30")
    entry = await entry_of(db, flagged)
    assert await reason(service.move_up(db, admin, entry.id)) == "doctor_away"
    assert await reason(service.make_next(db, admin, entry.id)) == "doctor_away"
    await service.make_next(db, admin, (await entry_of(db, c)).id)
    assert await places(db, flagged, b, c) == [1, 3, 2]


# ── Walk-ins ─────────────────────────────────────────────────────────────
async def test_a_walk_in_added_during_the_absence(db, clinic, monkeypatch):
    admin, patient, _ = await setup(db, clinic, "14:00", "15:00")
    flagged = await patient(1, "14:15", token=1)
    clock(monkeypatch, "14:30")
    later_window = (await service.admin_board(db, admin)).sessions[1]
    _, walker, _ = await make_patient(db, email="walk@x.com", name="Walk Er")

    await service.add_walk_in(db, admin, later_window.key, walker.id)

    board = await service.admin_board(db, admin)
    lines = {a.line.patient_name: a for box in board.away for a in box.lines}
    walk = lines["Walk Er"]
    assert (walk.line.state, walk.can_send_in, walk.line.token) == ("waiting", False, 2)
    assert (await entry_of(db, flagged)).token_number == 1

    clock(monkeypatch, "15:30")
    board = await service.admin_board(db, admin)
    assert [line.patient_name for line in board.sessions[1].waiting] == ["Walk Er"]


async def test_make_next_works_across_the_cut_day(db, clinic, monkeypatch):
    # Final review: with one line for the day, "next" means next for the room.
    admin, patient, _ = await setup(db, clinic, "14:00", "15:00")
    first, second = await patient(1, "13:30", token=1), await patient(2, "15:00", token=2)
    clock(monkeypatch, "15:30")
    await service.make_next(db, admin, (await entry_of(db, second)).id)
    assert await places(db, first, second) == [2, 1]
