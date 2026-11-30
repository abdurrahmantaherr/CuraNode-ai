"""S1 follow-up: what the queue knows about a session with away time today."""

from __future__ import annotations

import uuid
from datetime import time

import pytest
from app.schedule import away
from app.schedule.away import AwayBlock, DaySession
from sqlalchemy import event

from tests.away_helpers import NEXT_MONDAY, add_away_row
from tests.booking_helpers import MONDAY, TODAY, add_session, freeze
from tests.queue_helpers import todays_session


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    freeze(monkeypatch)


def t(hhmm: str) -> time:
    return time.fromisoformat(hhmm)


def blocks(*hours) -> tuple[AwayBlock, ...]:
    return tuple(AwayBlock(TODAY, t(a), t(b)) for a, b in hours)


def day_of(*away_hours, extras=()) -> DaySession:
    return DaySession(
        uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), TODAY, t("12:00"), t("18:00"), 15,
        blocks(*away_hours), blocks(*extras),
    )  # fmt: skip


WHOLE, MID = ("12:00", "18:00"), ("13:00", "15:00")
LATE, EARLY = ("16:00", "18:00"), ("12:00", "14:00")


@pytest.mark.parametrize(
    ("hours", "at", "there", "in_force"),
    [
        (WHOLE, "11:00", False, False),
        (WHOLE, "13:00", False, True),
        (WHOLE, "18:30", False, True),
        (MID, "11:00", False, False),
        (MID, "12:30", True, False),
        (MID, "13:00", False, True),
        (MID, "15:00", True, False),
        (MID, "19:00", True, False),
        (LATE, "15:00", True, False),
        (LATE, "19:00", False, True),
        (EARLY, "14:00", True, False),
    ],
)
def test_is_the_doctor_there(hours, at, there, in_force):
    day = day_of(hours)
    assert (day.doctor_is_there(t(at)), day.absence_in_force(t(at))) == (there, in_force)


@pytest.mark.parametrize(
    ("at", "there"), [("13:00", False), ("15:30", True), ("16:00", False), ("17:00", False)]
)
def test_extra_hours_over_away_time_bring_the_doctor_back_only_while_they_last(at, there):
    day = day_of(WHOLE, extras=[("15:00", "16:00")])
    assert day.doctor_is_there(t(at)) is there


@pytest.mark.parametrize(
    ("hours", "extras", "ends"),
    [
        (WHOLE, [], None),
        (MID, [], "18:00"),
        (LATE, [], "16:00"),
        (WHOLE, [("15:00", "16:00")], "16:00"),
    ],
)
def test_when_the_working_time_ends(hours, extras, ends):
    assert day_of(hours, extras=extras).working_ends() == (t(ends) if ends else None)


def test_affects_is_the_same_rule_as_everywhere_else():
    day = day_of(MID, extras=[("14:30", "15:00")])
    assert day.affects(t("14:00")) and day.affects(t("12:50"))  # 12:50 runs into the absence
    assert not day.affects(t("16:00")) and not day.affects(t("14:45"))  # outside; inside the extra


# ── The read ─────────────────────────────────────────────────────────────
@pytest.fixture
def seen(engine):
    rows: list[str] = []

    def spy(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            rows.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", spy)
    yield rows
    event.remove(engine.sync_engine, "before_cursor_execute", spy)


async def test_only_sessions_with_live_away_time_that_day_are_returned(db, clinic):
    doctor, schedule = await todays_session(db, clinic)
    quiet = await add_session(db, doctor, clinic, weekday=MONDAY, start="08:00", end="11:00")
    await add_away_row(db, schedule, TODAY, start="13:00", end="15:00")
    await add_away_row(db, schedule, TODAY, kind="extra", start="18:00", end="19:00")
    await add_away_row(db, quiet, TODAY, kind="extra", start="19:00", end="20:00")
    await add_away_row(db, quiet, TODAY, removed=True)
    await add_away_row(db, quiet, NEXT_MONDAY)

    found = await away.day_sessions(db, TODAY, doctor_ids=[doctor.id])

    assert list(found) == [schedule.id]
    day = found[schedule.id]
    assert (day.doctor_id, day.clinic_id, day.day) == (doctor.id, clinic.id, TODAY)
    assert (day.start, day.end, day.slot_minutes) == (t("12:00"), t("18:00"), 15)
    assert day.blocks == blocks(("13:00", "15:00"))
    assert day.extras == blocks(("18:00", "19:00"))
    both = await away.day_sessions(db, TODAY, schedule_ids=[schedule.id, quiet.id])
    assert list(both) == [schedule.id]


async def test_the_read_is_one_query_and_none_when_nothing_is_asked_for(db, clinic, seen):
    doctor, _ = await todays_session(db, clinic)
    doctor_id = doctor.id
    seen.clear()
    assert await away.day_sessions(db, TODAY, doctor_ids=[]) == {}
    assert await away.day_sessions(db, TODAY, schedule_ids=[]) == {}
    assert seen == []
    await away.day_sessions(db, TODAY, doctor_ids=[doctor_id])
    assert len(seen) == 1
