# S1 "Doctor Away" Queue Box Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A doctor marked away today never makes patients vanish from the queue: they move to a "Doctor away" box, can still be served if the doctor comes back, and are never told to get ready while the doctor is away.

**Architecture:** One read per page (`away.day_sessions`) loads today's away and extra rows with their session hours into a pure value, `DaySession`, which answers "is this booking affected?" and "is the doctor there now?". The queue service derives box membership from that on every read; nothing is stored. A day without away rows takes the existing code paths.

**Tech Stack:** FastAPI, SQLAlchemy 2 async, Jinja2 templates, pytest (in-memory SQLite, frozen clock), ruff, uv.

**Spec:** `docs/superpowers/specs/2026-11-27-s1-queue-away-box-design.md`

## Global Constraints

- **No migration.** `uv run alembic heads` stays `c8e5a41f9b27 (head)`.
- The app skips row-level security: reuse the existing scope (`_staff`, own doctor, own patient). A box is only built for a (doctor, hospital) pair the page already lists.
- The affected rule stays `away.is_affected`; do not write a second overlap or extra-hours test. Overlaps use `engine.overlaps`.
- "Now" is `booking_service.now()` in Pakistan time; "today" is `booking_service.current_day()`.
- **Doctor is there:** of the session's stretches today (working time including extras; away time with extras cut out), the latest one to have started is working time.
- Refusals reuse `doctor_away` ("The doctor is away that day.") and `session_over`; no new refusal reason.
- A box check-in at or after the session's last working minute is refused `session_over`.
- Names and times only; never contact details; the patient never sees the reason.
- A day with no away rows behaves as before and adds at most **one** database read per queue or appointment page (an away day at most two).
- English and Urdu for every new string; **no apostrophe** in the new English strings (tests compare them against escaped HTML).
- Pages stay server-rendered, post then redirect, working without JavaScript.
- Change an existing test only where a task says so. No push, no merge.

## Review Focus

1. A later-window patient is sent in while a box patient is in the room: refused `room_occupied`, and the normal card does not call the room free. (Tasks 2 and 3)
2. A patient whose own time was before the absence arrives late: refused during the absence with `doctor_away`, checked in once the doctor is back. (Task 3)
3. Extra hours over a whole-day absence: Check in and Send in exist only during the extra. (Tasks 1 and 2)
4. Two sessions on one day, one away: the other session's patients stay in its normal queue. (Task 2)
5. A walk-in added to a later window during an absence sits in the box, then returns to that window, with a place nobody else holds. (Task 3)

---

## File structure

| File | Responsibility |
|---|---|
| `backend/app/schedule/away.py` (modify) | `DaySession` (pure) and `day_sessions` (one read) |
| `backend/app/queueing/schemas.py` (modify) | `AwayLine`, `AwayBox`, `QueueBoard`, `SessionView.room_taken_elsewhere`, `QueueStatus` states |
| `backend/app/queueing/service.py` (modify) | Box membership, boards, actions, patient status |
| `backend/app/web/queue.py`, `booking.py`, `router.py` (modify) | Pass boards to pages |
| `frontend/templates/queue/_away_boxes.html` (create); `queue/admin.html`, `queue/_doctor_queue.html`, `queue/_card.html`, `booking/_row.html`, `shell.html` (modify) | Screens |
| `backend/app/i18n/messages/en.json`, `ur.json` (modify) | Strings |
| `tests/away_helpers.py` (modify); `tests/test_away_day.py`, `test_away_board.py`, `test_away_actions.py`, `test_away_queue_patient.py`, `test_away_queue_web.py` (create) | Tests |

Work on branch `feature/s1-admin-away` in `D:\GitHub\CuraNodeAI-s1`. Test: `uv run pytest <files> -q -p no:cacheprovider`. Lint: `uv run ruff check backend tests` and `uv run ruff format backend tests`.

---

### Task 1: Today's away picture

**Files:**
- Modify: `backend/app/schedule/away.py`
- Test: `tests/test_away_day.py`

**Interfaces:**
- Consumes: `AwayBlock`, `blocked_hours`, `is_affected`, `engine.subtract`, `_READ_KINDS`.
- Produces:
  - `DaySession(schedule_id, doctor_id, clinic_id: uuid.UUID, day: date, start: time, end: time, slot_minutes: int, blocks: tuple[AwayBlock, ...], extras: tuple[AwayBlock, ...] = ())`, frozen dataclass
  - methods `affects(start: time) -> bool`, `doctor_is_there(at: time) -> bool`, `absence_in_force(at: time) -> bool`, `working_ends() -> time | None`
  - `async day_sessions(session, day: date, *, doctor_ids: Iterable[uuid.UUID] | None = None, schedule_ids: Iterable[uuid.UUID] | None = None) -> dict[uuid.UUID, DaySession]`

- [ ] **Step 1: Write the failing tests** in `tests/test_away_day.py`

```python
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
    doctor, schedule = await todays_session(db, clinic)
    doctor_id = doctor.id
    seen.clear()
    assert await away.day_sessions(db, TODAY, doctor_ids=[]) == {}
    assert await away.day_sessions(db, TODAY, schedule_ids=[]) == {}
    assert seen == []
    await away.day_sessions(db, TODAY, doctor_ids=[doctor_id])
    assert len(seen) == 1
```

- [ ] **Step 2:** `uv run pytest tests/test_away_day.py -q -p no:cacheprovider` — FAIL: cannot import `DaySession`.

- [ ] **Step 3: Implement** in `schedule/away.py`. `affects` calls `is_affected(self.day, start, self.slot_minutes, self.blocks, extras=self.extras)`. `day_sessions` is one select of the live rows (`_READ_KINDS`, `removed_at` null, `exception_date == day`) joined `DoctorSchedule` and `DoctorAffiliation` (for `doctor_id`, `clinic_id`), filtered by whichever ids are given; return only sessions with at least one away row; a whole-session row becomes the session hours via `blocked_hours`. The stretches:

```python
    def _stretches(self) -> list[tuple[time, bool]]:
        """(start, working) of every stretch today. Away time has the extras cut out of it."""
        cuts = [(b.start, b.end) for b in self.blocks]
        extras = [(e.start, e.end) for e in self.extras]
        work = subtract(self.start, self.end, cuts) + extras
        gone = [piece for start, end in cuts for piece in subtract(start, end, extras)]
        return [(start, True) for start, _ in work] + [(start, False) for start, _ in gone]

    def _latest(self, at: time) -> bool | None:
        """True: the doctor is there. False: away. None: nothing has started yet."""
        started = [s for s in self._stretches() if s[0] <= at]
        return max(started, key=lambda s: s[0])[1] if started else None
```

`doctor_is_there` is `_latest(at) is True`; `absence_in_force` is `_latest(at) is False`; `working_ends` is the latest end among the working stretches, or `None`.

- [ ] **Step 4:** the same command — all pass. `uv run pytest tests/test_away_*.py -q -p no:cacheprovider` still passes.

- [ ] **Step 5:** `git add` both files; commit `feat(s1): today's away picture for the queue`.

---

### Task 2: The board (who is in the box)

**Files:**
- Modify: `backend/app/queueing/schemas.py`, `backend/app/queueing/service.py`, `tests/away_helpers.py`
- Test: `tests/test_away_board.py`

**Interfaces:**
- Consumes: `away.DaySession`, `away.day_sessions`.
- Produces:
  - schemas: `AwayLine(line: Line, can_check_in: bool = False, can_send_in: bool = False)`; `AwayBox(doctor_name: str, clinic_name: str, lines: tuple[AwayLine, ...])`; `QueueBoard(sessions: list[SessionView], away: tuple[AwayBox, ...] = ())`; `SessionView.room_taken_elsewhere: bool = False` (last field)
  - service: `async admin_board(session, actor) -> QueueBoard`; `async doctor_board(session, actor) -> QueueBoard`; `admin_sessions` and `doctor_queue` keep their signatures and return `.sessions`
  - private, used by Tasks 3 and 4: `_clock() -> time`; `async _away_for(session, appointments: Sequence[Appointment]) -> dict[uuid.UUID, away.DaySession]` (only today's, not cancelled, with a `schedule_id`; no query when none); `_boxed(appointment, entry: QueueEntry | None, found: away.DaySession | None, at: time) -> bool`
  - helpers: `clock(monkeypatch, hhmm)`, `desk_today(db, clinic) -> (doctor, schedule, admin)`, `arrival(db, clinic, doctor, schedule, n, hhmm, *, token=None, state="waiting") -> (appointment, patient_actor)`

- [ ] **Step 1: Add the helpers** to `tests/away_helpers.py` (import `TODAY`, `freeze`, `add_entry`, `booked_today`, `make_admin`):

```python
def clock(monkeypatch, hhmm: str) -> None:
    """Freeze "now" at today's `hhmm` (Pakistan)."""
    freeze(monkeypatch, now=at(TODAY, hhmm))


async def desk_today(db, clinic):
    doctor, schedule = await todays_session(db, clinic)
    _, admin = await make_admin(db, clinic)
    return doctor, schedule, admin


async def arrival(db, clinic, doctor, schedule, n, hhmm, *, token=None, state="waiting"):
    """Patient `n` (away.b{n}@x.com) booked today at `hhmm`; with a `token`, already queued."""
    _, patient, actor = await make_patient(db, email=f"away.b{n}@x.com", name=f"Patient {n}")
    appointment = await booked_today(db, clinic, doctor, schedule, patient, hhmm)
    if token is not None:
        await add_entry(db, appointment, token, state)
    return appointment, actor
```

- [ ] **Step 2: Write the failing tests** in `tests/test_away_board.py`

```python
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


async def test_the_doctor_sees_the_box_and_another_hospital_sees_nothing(
    db, clinic, second_clinic
):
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
```

- [ ] **Step 3:** `uv run pytest tests/test_away_board.py -q -p no:cacheprovider` — FAIL: no `admin_board`.

- [ ] **Step 4: Implement.**
  - `_boxed`: False when `found` is None or `appointment.status` is not in `HELD_STATUSES`; True when `found.affects(<Pakistan start time>)`; otherwise True only for a `waiting` entry while `found.absence_in_force(at)`.
  - `_board(session, pairs)` replaces `_views`: one `away.day_sessions(doctor_ids=...)` call; per pair, the existing windows and rows read; for **all** pairs that have no window but have away sessions, **one** shared rows read filtered by those `schedule_id`s. A pair with neither is skipped.
  - Box lines come from the rows of the pair's away sessions: in room (by token), waiting (by token), expected (by booked time). `can_check_in` = expected, doctor there, and `at < working_ends()`; `can_send_in` = waiting and doctor there. No lines means no box. Boxes sort by (doctor, hospital).
  - Window lists leave box patients out; `used` still counts every active row of the window; `room_taken_elsewhere` is True when the window shows no one in the room and a box line of the same `schedule_id` is in the room.

- [ ] **Step 5:** the new file and `uv run pytest tests/test_queue_*.py tests/test_away_*.py -q -p no:cacheprovider` pass.

- [ ] **Step 6:** commit `feat(s1): doctor-away box in the queue board`.

---

### Task 3: Desk actions

**Files:**
- Modify: `backend/app/queueing/service.py` (`check_in`, `send_in`, `_move`, `add_walk_in`)
- Modify test: `tests/test_away_extra_hours.py` (one test, below)
- Test: `tests/test_away_actions.py`

**Interfaces:**
- Consumes: `_clock`, `_away_for`, `_boxed`, `admin_board`, the Task 2 helpers.
- Produces: no new public names; private `_room_peers(session, appointment, found)` returning every entry of the session's whole day when `found`, else `_peers(...)`.

- [ ] **Step 1: Update one existing test** — the approved design now lets a flagged patient check in while the doctor is there, so `test_check_in_outside_the_extra_on_the_away_day_is_still_refused` must ask after the extra ends. Add the `monkeypatch` argument and, before the check-in, `freeze(monkeypatch, now=at(TODAY, "15:30"))  # the extra hours have ended`.

- [ ] **Step 2: Write the failing tests** in `tests/test_away_actions.py`

```python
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
        db, schedule, TODAY, **(dict(start=away_hours[0], end=away_hours[1]) if away_hours else {})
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
```

- [ ] **Step 3:** run `tests/test_away_actions.py` — FAIL (flagged check-in refused, wrong room, wrong places).

- [ ] **Step 4: Implement.** `found = (await _away_for(session, [appointment])).get(appointment.schedule_id)` and `at = _clock()` in each action.
  - `check_in`: replaces the `away.booking_is_affected` line and the `session_over` test, in this order:

```python
    start = slots.to_local(appointment.slot_start).time()
    flagged = found is not None and found.affects(start)
    window = None if flagged else await _window_of(session, appointment)
    own_window_open = window is not None and booking_service.now() < slots.window_bounds(window)[1]
    if not own_window_open:
        if found is None:
            raise QueueRefused("session_over")
        if not found.doctor_is_there(at):
            away_now = flagged or found.absence_in_force(at)
            raise QueueRefused("doctor_away" if away_now else "session_over")
        ends = found.working_ends()
        if ends is None or at >= ends:
            raise QueueRefused("session_over")
```

    The next place is taken from the whole day's entries of the session when `found`, else from the window as now.
  - `send_in`: refuse `doctor_away` when `_boxed(...)` and not `found.doctor_is_there(at)`; the room check uses `_room_peers`.
  - `_move`: a boxed patient is refused `doctor_away`; boxed entries are left out of the reorder.
  - `add_walk_in`: the next place is taken from the whole day's entries when the session has away time.
  - `mark_seen` and `put_back` do not change.

- [ ] **Step 5:** `uv run pytest tests/test_queue_*.py tests/test_away_*.py -q -p no:cacheprovider` — all pass.

- [ ] **Step 6:** commit `feat(s1): desk actions follow the doctor being away or back`.

---

### Task 4: What the patient reads

**Files:**
- Modify: `backend/app/queueing/service.py` (`_status`, `patient_status`, `patient_badges`), `queueing/schemas.py` (`QueueStatus` docstring), `frontend/templates/queue/_card.html`, `booking/_row.html`, both message files
- Test: `tests/test_away_queue_patient.py`

**Interfaces:**
- Consumes: `_away_for`, `_boxed`, `_clock`.
- Produces: `QueueStatus.state` values `"away"` and `"see_desk"` (position and wait `None`, `waiting_total` 0, `live` True). `_status(session, appointment, entry, away_today: dict)`.

| Key | English | Urdu |
|---|---|---|
| `queue.card.away` | Your doctor is away. Please speak to the front desk. | آپ کے ڈاکٹر اس وقت موجود نہیں ہیں۔ براہ کرم فرنٹ ڈیسک سے بات کریں۔ |
| `queue.card.see_desk` | Please speak to the front desk about your turn. | اپنی باری کے بارے میں براہ کرم فرنٹ ڈیسک سے بات کریں۔ |
| `queue.badge.away` | Doctor away | ڈاکٹر موجود نہیں |

- [ ] **Step 1: Write the failing tests** in `tests/test_away_queue_patient.py`

```python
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
    doctor, schedule, admin = await desk_today(db, clinic)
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


async def test_not_arrived_with_the_time_ahead_sees_only_the_reschedule_notice(
    client, db, clinic
):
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
```

- [ ] **Step 2:** run the file — FAIL (`"next"` instead of `"away"`).

- [ ] **Step 3: Implement.** The callers load `away_today = await _away_for(...)` once (all of today's appointments in `patient_badges`) and pass it to `_status`. In `_status`, after the existing today/cancelled test:
  - if boxed and (no entry or the entry is waiting): return `None` for no entry with `slot_start` still ahead of `now()`; else `"see_desk"` if the doctor is there, else `"away"`.
  - otherwise as now, except that on a day with away time one read of the whole day's session entries replaces the peers read: `peers` is those inside `_range_of(appointment, window)`, the room is any in-room entry of the whole day, and boxed patients are left out of `waiting`.
  - `_card.html`: branches for `away` and `see_desk` before the final `else`; `_row.html`: an `away` badge (`badge--warn`, `queue.badge.away`).

- [ ] **Step 4:** `uv run pytest tests/test_queue_*.py tests/test_away_*.py -q -p no:cacheprovider` — all pass.

- [ ] **Step 5:** commit `feat(s1): patient queue card while the doctor is away`.

---

### Task 5: The desk and doctor screens, help text, notes

**Files:**
- Create: `frontend/templates/queue/_away_boxes.html`
- Modify: `queue/admin.html`, `queue/_doctor_queue.html`, `shell.html`, `web/queue.py` (`_render_queue`), `web/booking.py` (doctor appointments page), `web/router.py` (doctor dashboard), both message files, `CLAUDE.md`, `docs/superpowers/specs/2026-11-13-s1-admin-away-days-design.md`
- Modify test: `tests/test_dashboards.py` — in `test_a_doctor_block_that_cannot_load_is_named_and_the_rest_shows` patch `"doctor_board"` instead of `"doctor_queue"`
- Test: `tests/test_away_queue_web.py`

**Interfaces:**
- Consumes: `admin_board`, `doctor_board`, `QueueBoard`.
- Produces: `_away_boxes.html` reads `away_boxes` (default empty) and `box_actions` (bool).

| Key | English | Urdu |
|---|---|---|
| `queue.away.title` | {doctor} · {clinic}: away time today. Please speak to these patients. | {doctor} · {clinic}: آج ڈاکٹر کی غیر موجودگی کا وقت ہے۔ براہ کرم ان مریضوں سے بات کریں۔ |
| `queue.away.not_arrived` | Not arrived | ابھی نہیں پہنچے |
| `queue.away.room_taken` | Someone listed in the away box is in the room. | غیر موجودگی والے خانے میں درج ایک مریض کمرے میں ہے۔ |
| `adminsched.affected.at_clinic_help` (changed) | These patients are already here. The queue page lists them in the away box for this doctor. Please speak to them. | یہ مریض کلینک میں پہلے سے موجود ہیں۔ قطار کے صفحے پر یہ اس ڈاکٹر کے غیر موجودگی والے خانے میں درج ہیں۔ براہ کرم ان سے بات کریں۔ |

- [ ] **Step 1: Write the failing tests** in `tests/test_away_queue_web.py`

```python
"""S1 follow-up: the away box on the desk's and the doctor's pages."""

from __future__ import annotations

import pytest
from app.i18n.catalogue import translate

from tests.away_helpers import add_away_row, arrival, clock, desk_today
from tests.booking_helpers import TODAY, freeze, login
from tests.queue_helpers import entry_of, make_admin

TITLE = "Dr Queue · Shifa International: away time today. Please speak to these patients."
EMPTY = "No doctor sessions today at your clinic."
TAKEN = "Someone listed in the away box is in the room."


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    freeze(monkeypatch)


async def setup(client, db, clinic, start=None, end=None):
    doctor, schedule, _ = await desk_today(db, clinic)
    await add_away_row(db, schedule, TODAY, start=start, end=end)

    async def patient(n, hhmm, **kwargs):
        return (await arrival(db, clinic, doctor, schedule, n, hhmm, **kwargs))[0]

    await login(client, "queue.admin@x.com")
    return patient


async def test_the_desk_lists_a_whole_day_absence_without_send_in(client, db, clinic):
    patient = await setup(client, db, clinic)
    waiting = await patient(1, "14:00", token=1)
    inside = await patient(2, "14:15", token=2, state="in_room")
    await patient(3, "14:30")
    waiting_id = (await entry_of(db, waiting)).id
    inside_id = (await entry_of(db, inside)).id

    page = (await client.get("/en/admin/queue")).text

    assert TITLE in page and EMPTY not in page and "Not arrived" in page
    for name in ("Patient 1", "Patient 2", "Patient 3"):
        assert name in page
    assert f"/admin/queue/{waiting_id}/send-in" not in page
    assert f"/admin/queue/{inside_id}/seen" in page
    assert f"/admin/queue/{inside_id}/put-back" in page
    assert "/admin/queue/check-in/" not in page and "move-up" not in page


async def test_check_in_and_send_in_appear_while_the_doctor_is_there(client, db, clinic):
    patient = await setup(client, db, clinic, "14:00", "15:00")
    a = await patient(1, "14:15")
    path = f"/en/admin/queue/check-in/{a.id}"
    assert f'action="{path}"' in (await client.get("/en/admin/queue")).text

    r = await client.post(path)

    assert r.status_code == 303 and r.headers["location"].endswith("?saved=checked_in")
    entry = await entry_of(db, a)
    assert f"/admin/queue/{entry.id}/send-in" in (await client.get("/en/admin/queue")).text


async def test_a_stale_send_in_is_refused(client, db, clinic):
    patient = await setup(client, db, clinic)
    a = await patient(1, "14:00", token=1)
    entry_id = (await entry_of(db, a)).id
    r = await client.post(f"/en/admin/queue/{entry_id}/send-in")
    assert r.status_code == 409 and "The doctor is away that day." in r.text


async def test_the_normal_card_does_not_call_a_taken_room_free(client, db, clinic, monkeypatch):
    patient = await setup(client, db, clinic, "14:00", "15:00")
    await patient(1, "14:15", token=1, state="in_room")
    clock(monkeypatch, "15:30")
    page = (await client.get("/en/admin/queue")).text
    assert TAKEN in page and "Room is free" not in page


async def test_the_box_is_in_urdu_too(client, db, clinic):
    patient = await setup(client, db, clinic)
    await patient(1, "14:00")
    page = (await client.get("/ur/admin/queue")).text
    title = translate(
        "queue.away.title", "ur", doctor="Dr Queue", clinic="Shifa International"
    )
    assert title in page and translate("queue.away.not_arrived", "ur") in page


@pytest.mark.parametrize("path", ["/en/doctor", "/en/doctor/appointments"])
async def test_the_doctor_sees_the_box_without_buttons(client, db, clinic, path):
    patient = await setup(client, db, clinic)
    await patient(1, "14:00", token=1, state="in_room")
    client.cookies.clear()
    await login(client, "queue.dr@x.com")

    page = (await client.get(path)).text

    assert TITLE in page and "Patient 1" in page
    assert "/admin/queue/" not in page
    assert translate("queue.doctor.empty", "en") not in page


async def test_another_hospital_sees_nothing(client, db, clinic, second_clinic):
    patient = await setup(client, db, clinic)
    await patient(1, "14:00")
    await make_admin(db, second_clinic, email="other.admin@x.com")
    client.cookies.clear()
    await login(client, "other.admin@x.com")
    page = (await client.get("/en/admin/queue")).text
    assert EMPTY in page and "Patient 1" not in page


def test_the_admin_help_points_to_the_box():
    assert translate("adminsched.affected.at_clinic_help", "en") == (
        "These patients are already here. The queue page lists them in the away box for this "
        "doctor. Please speak to them."
    )
```

- [ ] **Step 2:** run the file — FAIL (no box on the page).

- [ ] **Step 3: Implement.**
  - `_away_boxes.html`: one `<section class="panel stack">` per box, `h2.panel__label` with `queue.away.title`; an `ul.entry-list` of `li.entry-row`: name (walk-in badge), a `p.field-help` with the state (`queue.in_room` / `queue.waiting` / `queue.away.not_arrived`) and `queue.booked_at` or `queue.arrived_at`; when `box_actions`, forms as in `admin.html`'s `act`: in room → seen (primary) and put-back; `can_send_in` → send-in; `can_check_in` → `check-in/{appointment_id}`.
  - `admin.html`: include the boxes (actions on) above the sessions; the empty panel needs no sessions **and** no boxes; "In the room" shows `queue.away.room_taken` when `v.room_taken_elsewhere`.
  - `_doctor_queue.html`: include the boxes (actions off) above the board; leave the board out when there are boxes and no sessions; the same room text in `qroom` (with the busy style).
  - Routes: the desk and the doctor's appointments page pass the board's sessions under their existing names (`views`, `queue_views`) and `away_boxes=board.away`; the dashboard loads `doctor_board` inside the same `dashboard.section`, gives `doctor_next_step` and `queue_today` the board's sessions, and passes the boxes to `shell.html` as `queue_away`, which sets `away_boxes` before its include.
  - `CLAUDE.md` block 5d: remove "(the only queue change)", and replace the "Known limitation (queue)" bullet with one describing the box, `away.DaySession` / `day_sessions`, the rules for Send in and Check in, the one room and unique places on an away day, the one extra read, and the design file.
  - S1 design 5.5: add "Superseded for the live queue by `2026-11-27-s1-queue-away-box-design.md`."

- [ ] **Step 4: Verify everything.**
  - `uv run pytest -q -p no:cacheprovider` — 0 failed (the last run had 2854 passed, 3 skipped, before the new tests).
  - `uv run ruff check backend tests` — "All checks passed!"; `uv run ruff format --check backend tests` — nothing to change.
  - `uv run alembic heads` — `c8e5a41f9b27 (head)`.

- [ ] **Step 5:** commit `feat(s1): doctor-away box on the desk and doctor pages`.

- [ ] **Step 6:** check the desk queue, the doctor dashboard and the patient appointment page in a browser at 375 px, English and Urdu, on a local demo with synthetic data: no sideways scroll, buttons reachable, text aligned.
