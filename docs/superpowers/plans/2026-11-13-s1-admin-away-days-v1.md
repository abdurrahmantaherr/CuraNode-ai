# S1 Admin Away Days Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A clinic admin records and removes away days (leave and emergency) for their hospital's doctors; every booking inside a live away day is flagged; the patient sees a reschedule notice; the desk sees affected bookings by name and time.

**Architecture:** "Affected" is derived on read: a booking is affected when a live away row (`schedule_exception`, kind leave or emergency) on its own session row covers its time, so there is no migration and nothing to keep in sync. A new `schedule/away.py` holds the pure rule and the reads; a new `schedule/admin_service.py` holds the admin's scoped writes and desk data, reusing the doctor schedule's lock, engine, budget check and audit writer without changing the doctor's functions. Pages live in a new `web/admin_schedule.py`, modelled on `web/queue.py`.

**Tech Stack:** FastAPI, SQLAlchemy 2 async, Jinja2 templates, pytest (in-memory SQLite, frozen clock), ruff, uv.

**Spec:** `docs/superpowers/specs/2026-11-13-s1-admin-away-days-design.md`

## Global Constraints

- **No migration and no new table.** `alembic heads` must not change.
- The app skips row-level security: every query is scoped in code; a foreign or unknown doctor, hospital or row id is one uniform `NotFound` (pages redirect to the list).
- Every write takes `schedule.service.lock_doctor` first, re-reads (`schedule.service.load`), then writes; writes are all-or-nothing (D7 R9); past dates are refused (R5); at most **200** live exception rows per doctor (R7, `check_exception_budget`); overlaps use `engine.overlaps` (half-open; back-to-back is not an overlap).
- A date range is at most **31 days**. The hospital is always the admin's, never "all hospitals". Do not reuse `schedule.service.check_range` or `MAX_RANGE_DAYS` (30): they limit the doctor's availability read, a different thing.
- Input rules follow `schedule/schemas.py`: every failure is `PydanticCustomError(kind, "errors.<kind>")` (helper `_err`), and a cross-field check sits on the later field. Service-level refusals use `schedule.service.invalid(field, key)` (a `ValidationFailed`), `ListFull` for the cap and `NotFound` for scope.
- Times are Pakistan time (`booking.slots.to_local`, `dbtypes.today_pk`); appointments store UTC.
- Audit rows hold ids only; a reason is recorded only by its length. Admin actions are audited with `actor_role = "admin"` (the schedule module's `ACTOR_ROLE` constant is `"doctor"` and must stay the default for the doctor).
- The desk sees names and times only: never a phone number or any record data. The patient never sees the reason.
- Pages are server-rendered, post then redirect, work without JavaScript, English and Urdu with the existing parity tests, no JSON API. Write limit: `deps.check_schedule_write_rate`.
- Pull requests go to `dev`, never `main`. Do not change any existing D7, booking or queue test except where a task says so.

## Review Focus

1. A booking made in **extra hours** on a day whose regular session is away must NOT be flagged. (Tasks 1 and 2)
2. Saving the **same range twice** must not create twin rows and must say it was already recorded. (Task 3)
3. A doctor at **two hospitals**: the admin of one touches only that hospital's rows; an admin of a third hospital, and any non-admin, get nothing. (Tasks 3, 4 and 7)
4. A range that includes a past day, runs past 31 days, or would exceed the 200-row cap **saves nothing**. (Task 3)
5. The patient's list must not gain a query per booking, and gains none when the patient has no booked upcoming bookings; removing the away day clears the notice. (Task 5)

---

## File structure

| File | Responsibility |
|---|---|
| `backend/app/schedule/away.py` (create) | The pure rule and the reads: `AwayBlock`, `blocked_hours`, `is_affected`, `affected_ids`, `booking_is_affected` |
| `backend/app/schedule/admin_service.py` (create) | Admin writes and desk reads: `add_away`, `remove_away`, `list_doctors`, `overview` and their result types |
| `backend/app/schedule/schemas.py` (modify) | `AwayCreate`, `MAX_AWAY_DAYS` |
| `backend/app/schedule/service.py` (modify) | `write_audit` gets `role` (default `ACTOR_ROLE`) |
| `backend/app/booking/schemas.py`, `service.py` (modify) | `AppointmentRow.needs_new_time`, set in `_patient_rows` |
| `backend/app/queueing/schemas.py`, `service.py` (modify) | `doctor_away` refusal in `check_in` |
| `backend/app/web/admin_schedule.py` (create), `web/router.py` (modify `_admin_nav`), `main.py` (include router) | The admin pages |
| `frontend/templates/admin/schedules.html`, `schedule_doctor.html` (create); `booking/_row.html`, `booking/appointment.html` (modify) | Screens |
| `backend/app/i18n/messages/en.json`, `ur.json` (modify) | `nav.schedules`, `adminsched.*`, `booking.away.*`, `errors.queue_doctor_away`, `errors.away_span_too_long` |
| `tests/away_helpers.py` (create) and `tests/test_away_*.py` (create) | Tests |

Work on branch `feature/s1-admin-away` (worktree `D:\GitHub\CuraNodeAI-s1`). Run `uv sync` once there. Test commands use `uv run pytest ... -q -p no:cacheprovider`; lint with `uv run ruff check backend tests` and `uv run ruff format backend tests`.

---

### Task 1: The rule (pure)

**Files:**
- Create: `backend/app/schedule/away.py` (pure part only)
- Test: `tests/test_away_rule.py`

**Interfaces:**
- Consumes: `app.schedule.engine.overlaps(a_start: time, a_end: time, b_start: time, b_end: time) -> bool`.
- Produces: `@dataclass(frozen=True) class AwayBlock: day: date; start: time; end: time` (the hours one away row blocks); `blocked_hours(row_start: time | None, row_end: time | None, session_start: time, session_end: time) -> tuple[time, time]`; `is_affected(day: date, start: time, minutes: int, blocks: Iterable[AwayBlock]) -> bool`.

- [ ] **Step 1: Write `tests/test_away_rule.py`.** Use `MON = date(2026, 10, 19)`. Tests and assertions:
  - `test_a_whole_session_row_blocks_the_sessions_own_hours`: `blocked_hours(None, None, time(12), time(18)) == (time(12), time(18))`; a window row returns its own `(time(13), time(14))`.
  - `test_a_booking_inside_a_whole_session_block_is_affected`: `is_affected(MON, time(14), 15, [AwayBlock(MON, time(12), time(18))]) is True`.
  - `test_a_window_flags_only_overlapping_bookings`: block 13:00-14:00; a 13:45 booking of 15 min is affected; 14:00 is not (back-to-back); 12:45 (ends 13:00) is not.
  - `test_a_block_on_another_day_does_not_flag`.
  - `test_extra_hours_outside_the_sessions_own_hours_are_not_flagged`: block `AwayBlock(MON, time(9), time(13))`, booking at 15:00 is **not** affected (Review Focus 1).
  - `test_no_blocks_means_not_affected`.
  - `test_a_booking_ending_at_the_last_minute_of_the_day_works`: a 23:50 booking of 15 minutes against a block 23:00-23:59 is affected, and nothing raises.
- [ ] **Step 2: Run** `uv run pytest tests/test_away_rule.py -q -p no:cacheprovider`. Expected: FAIL (import error).
- [ ] **Step 3: Implement** the three names in `backend/app/schedule/away.py` with module docstring "Away days: which bookings are affected (S1)". `is_affected` compares the booking's `[start, start + minutes)` with each block on the same `day` using `engine.overlaps`; compute the booking end from minutes of the day and clip it at 23:59 so `time` never wraps.
- [ ] **Step 4: Run** the same command. Expected: all pass.
- [ ] **Step 5: Commit** `git add backend/app/schedule/away.py tests/test_away_rule.py && git commit -m "feat(s1): the away-day rule, pure"` (end the message with the attribution line).

### Task 2: Reads against the database

**Files:**
- Modify: `backend/app/schedule/away.py`
- Create: `tests/away_helpers.py`
- Test: `tests/test_away_reads.py`

**Interfaces:**
- Consumes: Task 1; models `Appointment`, `DoctorSchedule`, `ScheduleException`, `ScheduleExceptionType`; `booking.slots.as_utc` and `to_local`.
- Produces: `async affected_ids(session: AsyncSession, appointments: Sequence[Appointment]) -> set[uuid.UUID]`; `async booking_is_affected(session: AsyncSession, appointment: Appointment) -> bool`.
- Produces (tests): `tests/away_helpers.py` with `NEXT_MONDAY = date(2026, 10, 19)`, `async add_away_row(db, schedule, day=NEXT_MONDAY, *, kind="leave", start=None, end=None, reason=None, removed=False) -> ScheduleException`, and `async booking_next_monday(db, clinic, *, hhmm="14:00", status="booked", email="away.dr@x.com", name="Dr Away") -> tuple[Doctor, DoctorSchedule, Appointment]` (a verified doctor with a Monday 12:00-18:00 session via `tests.queue_helpers.todays_session`, and one booking for a fresh patient on `NEXT_MONDAY`).

- [ ] **Step 1: Write the helpers and `tests/test_away_reads.py`** (autouse fixture calls `freeze(monkeypatch)`). Tests, each asserting on `affected_ids(db, [appointment])`:
  - `test_a_booked_patient_under_a_whole_day_away_row_is_affected` (equals `{appointment.id}`).
  - `test_a_checked_in_booking_is_affected_too`.
  - `test_cancelled_and_done_bookings_are_never_affected`.
  - `test_a_removed_away_row_no_longer_flags` (`removed=True`).
  - `test_extra_kind_rows_never_flag` (`kind="extra"`).
  - `test_a_window_row_flags_only_the_overlapping_booking` (two bookings, window 14:00-14:30).
  - `test_an_away_row_on_another_session_does_not_flag` (the doctor has a second Monday session 08:00-11:00; the away row sits on it).
  - `test_a_booking_in_extra_hours_on_an_away_day_is_not_flagged`: whole-day away row on the 12:00-18:00 session, plus a booking at 19:30 under the same `schedule_id` (extra hours): result is empty (Review Focus 1).
  - `test_the_doctors_own_all_hospitals_leave_flags_bookings`: build the doctor `Actor(user_id=doctor.user_id, role="doctor", is_verified_doctor=True)` and call `schedule.service.add_time_off(db, actor, TimeOffCreate(exception_date=NEXT_MONDAY))`; the booking is affected.
  - `test_nothing_is_queried_when_there_is_nothing_to_check`: count statements with the `event.listen(db.sync_session.get_bind(), "before_cursor_execute", spy)` pattern used in `tests/test_consent.py`; an empty list and a list of only cancelled bookings produce **0** statements.
  - `test_one_query_however_many_bookings`: statements for 3 bookings equals statements for 1.
- [ ] **Step 2: Run** `uv run pytest tests/test_away_reads.py -q -p no:cacheprovider`. Expected: FAIL (names missing).
- [ ] **Step 3: Implement `affected_ids` and `booking_is_affected`** in `away.py`. Consider only `booked` and `checked_in` rows that have a `schedule_id`; convert `slot_start` to Pakistan date and time; one query joining `ScheduleException` to `DoctorSchedule` (for the session's own hours and `slot_minutes`) filtered by `schedule_id IN`, `exception_date IN`, `removed_at IS NULL`, kind in (leave, emergency); build `AwayBlock`s with `blocked_hours` and test each booking with `is_affected`. `booking_is_affected` delegates to `affected_ids`.
- [ ] **Step 4: Run** the tests and `uv run pytest tests/test_away_rule.py -q -p no:cacheprovider`. Expected: all pass.
- [ ] **Step 5: Commit** `feat(s1): which bookings an away day affects`.

### Task 3: The admin's writes

**Files:**
- Modify: `backend/app/schedule/schemas.py`, `backend/app/schedule/service.py` (`write_audit` only)
- Create: `backend/app/schedule/admin_service.py` (writes)
- Test: `tests/test_away_admin_service.py`

**Interfaces:**
- Consumes: from `schedule.service`: `lock_doctor(session, doctor_id)`, `load(session, doctor) -> Loaded` (has `.doctor`, `.today`, `.slots`, `.exceptions`, `.exception_rows`, `.slot_rows`, `.affiliations`), `check_exception_budget(loaded, adding)` (raises `ListFull`), `exception_detail(loaded, row)`, `write_audit`, `invalid`, `raise_first`, `LIVE`; from `schedule.engine`: `time_off_rows(day, slots, clinic_id, start, end)` and `time_off_removal_conflicts(row_id, slots, exceptions)`; `errors.NotFound`, `ValidationFailed`, `ListFull`. The doctor's `begin_write` is not used (it loads the signed-in doctor); the admin path locks and loads the named doctor itself.
- Produces: `schemas.AwayCreate(BaseModel)` with `extra="forbid"` and fields in this order `date_from: date`, `date_to: date`, `start_time: time | None`, `end_time: time | None`, `emergency: bool = False`, `reason: str | None = None`, and `MAX_AWAY_DAYS = 31`; `write_audit(..., role: str = ACTOR_ROLE)`; `@dataclass(frozen=True) class AwayResult: days_saved: int; rows_saved: int; rows_skipped: int`; `async add_away(session, actor: Actor, doctor_id: uuid.UUID, clinic_id: uuid.UUID, body: AwayCreate, *, user_agent: str | None = None) -> AwayResult`; `async remove_away(session, actor, doctor_id, clinic_id, exception_ids: Sequence[uuid.UUID], *, user_agent=None) -> int` (rows removed).

- [ ] **Step 1: Write `tests/test_away_admin_service.py`.** Fixtures: frozen clock; `make_admin(db, clinic)` for the admin; `booking_next_monday` for the doctor, session and booking. Tests:
  - `test_an_admin_saves_away_days_for_a_doctor_at_their_hospital`: range Mon 19 to Wed 21 Oct; `AwayResult(days_saved=1, rows_saved=1, rows_skipped=0)`; one `ScheduleException` of kind leave on the session for `NEXT_MONDAY`; one `AuditLog` row with action `schedule.exception.add` and `actor_role == "admin"`.
  - `test_emergency_and_a_time_window_are_saved_as_given` (kind emergency; start and end stored as the window's intersection).
  - `test_a_range_with_no_session_refuses_nothing_to_block` (Tue to Thu): `ValidationFailed` carrying `errors.schedule_nothing_to_block`.
  - `test_saving_the_same_range_twice_adds_no_rows`: second result `rows_saved == 0` and `rows_skipped == 1`; the table still has one row (Review Focus 2).
  - `test_only_the_admins_hospital_is_blocked_for_a_doctor_at_two_hospitals`: with `second_clinic` and `conftest.add_affiliation`, give the doctor a Monday session there too; after `add_away` at the first hospital only that session has a row (Review Focus 3).
  - `test_another_hospitals_admin_and_non_admins_get_not_found`: for both `add_away` and `remove_away`, an admin of `second_clinic` (use `make_admin(db, second_clinic, email="other.admin@x.com")`), a doctor actor and a patient actor raise `NotFound`.
  - `test_past_dates_and_bad_ranges_are_refused_by_the_schema` (no database): `AwayCreate(date_from=<yesterday>, ...)` raises `pydantic.ValidationError` whose first error `msg` is `errors.schedule_past_date`; `date_to` before `date_from` gives `errors.schedule_range_invalid`; exactly 31 days is accepted and 32 days gives `errors.away_span_too_long`; only one of `start_time`/`end_time` gives `errors.schedule_time_invalid`; an end before the start gives `errors.schedule_time_order`; a field named `clinic_id` is refused (`extra="forbid"`). This is why the service can trust a valid body (Review Focus 4).
  - `test_the_200_row_cap_saves_nothing`: insert 199 live exception rows for the doctor first (extra-kind rows on the session, dated well ahead), then a two-Monday range that would add 2 raises `ListFull` and the row count stays 199 (Review Focus 4).
  - `test_removing_an_entry_removes_all_its_rows_and_audits_them`: two sessions on the same Monday give two rows; `remove_away` with both ids returns 2, both have `removed_at`, and two `schedule.exception.remove` audit rows exist with role `admin`.
  - `test_rows_of_another_hospital_or_the_past_cannot_be_removed`: ids from the second hospital raise `NotFound`; a row dated before the frozen today raises `ValidationFailed` (`errors.schedule_past_date`); nothing changes.
  - `test_the_doctors_own_time_off_still_audits_as_doctor`: `schedule.service.add_time_off` still writes `actor_role == "doctor"`.
  - `test_the_doctor_sees_and_can_remove_an_admin_recorded_away_day`: after `add_away`, `schedule.service.load(db, doctor)` contains the row in `exception_rows`; `schedule.service.remove_exception(db, doctor_actor, row.id)` (doctor actor `Actor(user_id=doctor.user_id, role="doctor", is_verified_doctor=True)`) then succeeds and sets `removed_at`.
- [ ] **Step 2: Run** `uv run pytest tests/test_away_admin_service.py -q -p no:cacheprovider`. Expected: FAIL (names missing).
- [ ] **Step 3: Implement `AwayCreate`** next to `TimeOffCreate` in `schedule/schemas.py`, with the same validators as `TimeOffCreate` for the times, `emergency` and `reason` (`_optional_time`, `_check_end`, the both-or-neither rule, the checkbox rule, `_reason`) and `_future_date` for both dates. The `date_to` validator also reads `date_from` from `info.data` (when present): before it raises `_err("schedule_range_invalid")`; more than `MAX_AWAY_DAYS` days inclusive raises a new `_err("away_span_too_long")`.
- [ ] **Step 4: Implement `write_audit(..., role: str = ACTOR_ROLE)`** in `schedule/service.py` (a one-line change; every existing caller is untouched).
- [ ] **Step 5: Implement `add_away` and `remove_away`** in `schedule/admin_service.py`. A private `_require_scope(session, actor, doctor_id, clinic_id) -> Doctor` raises `NotFound` unless `actor.role` is clinic admin, `clinic_id in actor.clinic_ids`, and the doctor has an active affiliation at that clinic. `add_away`: scope, `lock_doctor`, `load`; for each day in the range call `engine.time_off_rows(day, loaded.slots, clinic_id, start, end)`; skip a planned row when a live leave or emergency row on the same session and date already covers it (a whole-session row, or a window that contains it) and count it in `rows_skipped`; if no day planned any row at all raise `invalid("__all__", "errors.schedule_nothing_to_block")`; `check_exception_budget` for the rows to add; insert them as kind leave or emergency; one `write_audit(..., role="admin")` per row using `exception_detail`; commit. `remove_away`: scope; lock and load; select the rows by id directly (as `schedule.service.remove_exception` does, because `loaded.exception_rows` leaves out past rows), joined to `DoctorSchedule` and `DoctorAffiliation` and filtered to this doctor, `clinic_id`, kind leave or emergency and `removed_at IS NULL`; any id not found (or a duplicate id in the call) is `NotFound`; a row dated before `loaded.today` is `invalid("__all__", "errors.schedule_past_date")`; apply `raise_first(loaded, engine.time_off_removal_conflicts(row.id, loaded.slots, loaded.exceptions))` for each row; set `removed_at`; one audit row each with role `admin`; commit.
- [ ] **Step 6: Run** the test file, then `uv run pytest tests/test_schedule_*.py -q -p no:cacheprovider`. Expected: all pass (the doctor's D7 tests unchanged).
- [ ] **Step 7: Commit** `feat(s1): admin records and removes away days`.

### Task 4: The desk's reads

**Files:**
- Modify: `backend/app/schedule/admin_service.py`
- Test: `tests/test_away_admin_reads.py`

**Interfaces:**
- Consumes: Tasks 2 and 3 (`_require_scope`, `affected_ids`).
- Produces: `@dataclass(frozen=True) DoctorAtClinic: doctor_id, clinic_id, doctor_name, specialty, clinic_name, status`; `async list_doctors(session, actor) -> list[DoctorAtClinic]`; `@dataclass(frozen=True) AwayEntry: day: date; kind: str; start: time | None; end: time | None; reason: str | None; exception_ids: tuple[uuid.UUID, ...]`; `@dataclass(frozen=True) AffectedLine: appointment_id: uuid.UUID; patient_name: str; starts_at: datetime; status: str` (exactly these four fields); `@dataclass(frozen=True) WeeklyHours: weekday: int; start: time; end: time; slot_minutes: int`; `@dataclass(frozen=True) DoctorAwayView: doctor_name, specialty, clinic_name, weekly: list[WeeklyHours], entries: list[AwayEntry], need_new_time: list[AffectedLine], at_clinic: list[AffectedLine]`; `async overview(session, actor, doctor_id, clinic_id) -> DoctorAwayView`.

- [ ] **Step 1: Write `tests/test_away_admin_reads.py`.** Tests:
  - `test_list_doctors_shows_active_affiliations_at_the_admins_hospitals_only`: the doctor (verified) and a pending doctor at the admin's hospital appear with their status, sorted by name; a doctor only at `second_clinic` does not; a doctor with an inactive affiliation does not.
  - `test_overview_groups_rows_into_one_entry_per_day`: two sessions on the same Monday, both with whole-day rows, give one `AwayEntry` with two ids.
  - `test_overview_lists_affected_bookings_in_two_groups_with_names_and_times`: a booked patient is in `need_new_time`; a checked-in patient in `at_clinic`; a booked patient whose time has already passed (today, before the frozen now) and another doctor's patient appear in neither; `set(AffectedLine.__dataclass_fields__) == {"appointment_id", "patient_name", "starts_at", "status"}`.
  - `test_overview_shows_only_the_hospitals_weekly_hours`: the doctor's session at `second_clinic` is absent.
  - `test_overview_for_another_hospitals_admin_is_not_found`.
  - `test_coming_up_lists_only_today_or_later_live_rows`.
- [ ] **Step 2: Run** the file. Expected: FAIL.
- [ ] **Step 3: Implement `list_doctors` and `overview`** in `admin_service.py` (names via the `patient` table; weekly hours from `loaded.slot_rows` whose affiliation is at `clinic_id` and status live; entries grouped by `(day, kind, start, end, reason)`; affected bookings = upcoming appointments at that clinic and doctor on the dates of the entries, filtered through `affected_ids`, split by status; ordered by time).
- [ ] **Step 4: Run** the file and Tasks 1 to 3 tests. Expected: all pass.
- [ ] **Step 5: Commit** `feat(s1): the desk's view of a doctor's away days`.

### Task 5: The patient's notice

**Files:**
- Modify: `backend/app/booking/schemas.py`, `backend/app/booking/service.py`, `frontend/templates/booking/_row.html`, `frontend/templates/booking/appointment.html`, both i18n files
- Test: `tests/test_away_patient.py`

**Interfaces:**
- Consumes: `away.affected_ids`.
- Produces: `AppointmentRow.needs_new_time: bool = False` (last field, default False); `_row(appointment, doctor, clinic, now, *, needs_new_time: bool = False)`; i18n keys `booking.away.badge` ("Doctor away: please reschedule"), `booking.away.banner` with `{doctor}` and `{day}`.

- [ ] **Step 1: Write `tests/test_away_patient.py`** (client tests use `login`, `make_patient`; the patient owns the booking). Tests:
  - `test_a_booked_patient_is_flagged_in_the_list_and_the_page`: `my_appointments` and `appointment_for_patient` return `needs_new_time is True`; the list page shows the badge text; the appointment page shows the banner with the doctor's name and a link to the existing reschedule route.
  - `test_the_notice_disappears_after_cancelling_rescheduling_or_removing_the_away_day`: cancel makes the row not upcoming and no banner; `remove_away` clears the badge.
  - `test_checked_in_and_past_bookings_get_no_notice`.
  - `test_the_reason_never_reaches_the_patient`: an away row with reason `"private illness"`; the string is absent from both pages.
  - `test_emergency_and_normal_away_look_the_same_to_the_patient`.
  - `test_an_away_day_the_doctor_recorded_flags_the_booking_too`: `schedule.service.add_time_off` as the doctor (all hospitals) gives the same badge and banner (Acceptance 9).
  - `test_no_extra_query_when_nothing_is_booked_and_upcoming`: statements for a patient with no rows equal those for a patient with only cancelled rows.
  - `test_no_growth_per_booking`: statements for 3 booked upcoming bookings equal those for 1 (Review Focus 5).
- [ ] **Step 2: Run** the file. Expected: FAIL.
- [ ] **Step 3: Implement** the field. In `_patient_rows` (`booking/service.py:544`, used by both `my_appointments` and `appointment_for_patient`) keep the single existing SELECT, then call `affected_ids` once for just those `Appointment` objects with status `booked` and a start in the future (skip the call when there are none) and pass `needs_new_time=appointment.id in affected` into `_row`. Leave `next_appointments` unchanged (the dashboard is out of scope).
- [ ] **Step 4: Edit the templates:** in `_row.html` a badge using `booking.away.badge` when `r.needs_new_time`; in `appointment.html` a banner above the facts panel using `booking.away.banner` with `doctor=row.doctor_name` and the weekday and date, shown only when `row.needs_new_time`; no reason anywhere. Add English and Urdu text for both keys.
- [ ] **Step 5: Run** the file plus `uv run pytest tests/test_booking_*.py tests/test_queue_web_patient.py -q -p no:cacheprovider`. Expected: all pass.
- [ ] **Step 6: Commit** `feat(s1): patients see when their doctor is away`.

### Task 6: The queue refusal

**Files:**
- Modify: `backend/app/queueing/schemas.py` (`REFUSAL_REASONS`), `backend/app/queueing/service.py` (`check_in`), both i18n files (`errors.queue_doctor_away`: "The doctor is away that day."), `tests/test_queue_schemas.py` (the expected set)
- Test: `tests/test_away_queue.py`

**Interfaces:**
- Consumes: `away.booking_is_affected`.
- Produces: refusal reason `"doctor_away"`.

- [ ] **Step 1: Write `tests/test_away_queue.py`** (frozen clock; the booking is today, Monday 14:00). Tests:
  - `test_check_in_of_a_booking_under_an_away_day_is_refused_with_doctor_away`: a whole-day away row on today's session; `queueing.service.check_in` raises `QueueRefused` with reason `"doctor_away"`, and the appointment stays `booked` with no queue entry.
  - `test_a_window_away_day_refuses_only_overlapping_bookings`: the 14:00 booking is refused; a 16:00 booking checks in normally.
  - `test_the_refusal_is_checked_before_session_over`: with the clock after the session's end and an away row, the reason is `doctor_away`, not `session_over`.
  - Also update `tests/test_queue_schemas.py` so the expected refusal set includes `"doctor_away"`.
- [ ] **Step 2: Run** the new file and `tests/test_queue_schemas.py`. Expected: FAIL.
- [ ] **Step 3: Implement:** add the reason to `REFUSAL_REASONS`; in `check_in` (`queueing/service.py:371`), after the `doctor_unavailable` check and before `_window_of`, raise `QueueRefused("doctor_away")` when `await away.booking_is_affected(session, appointment)`. The earlier checks (`not_booked`, `not_today`, `doctor_unavailable`) keep their order. Add the English and Urdu message.
- [ ] **Step 4: Run** `uv run pytest tests/test_queue_*.py tests/test_away_queue.py -q -p no:cacheprovider`. Expected: all pass (including the i18n scan, which builds `errors.queue_<reason>` keys from `REFUSAL_REASONS`).
- [ ] **Step 5: Commit** `feat(s1): check-in says the doctor is away`.

### Task 7: The admin pages

**Files:**
- Create: `backend/app/web/admin_schedule.py`, `frontend/templates/admin/schedules.html`, `frontend/templates/admin/schedule_doctor.html`
- Modify: `backend/app/web/router.py` (`_admin_nav`), `backend/app/main.py` (include the router), both i18n files
- Test: `tests/test_away_web_admin.py`

**Interfaces:**
- Consumes: Tasks 3 and 4; `web.router._admin_nav`, `_admin_page_guard`, `_render`; `web/queue.py` as the pattern (guard, `_render_...`, post then redirect, refusal re-render with `exc.http_status`).
- Produces: routes `GET /{locale}/admin/schedules`; `GET /{locale}/admin/schedules/{clinic_id}/{doctor_id}`; `POST /{locale}/admin/schedules/{clinic_id}/{doctor_id}/away` (form fields `date_from`, `date_to`, `start_time`, `end_time`, `emergency`, `reason`); `POST .../away/remove` (repeated field `exception_id`). `?saved=` values `away_added`, `away_exists`, `away_removed`. Menu item `nav.schedules` after Queue. i18n namespace `adminsched.*` for titles, labels, group headings, empty states and banners.

- [ ] **Step 1: Write `tests/test_away_web_admin.py`** (client signed in as the admin; the booking from `booking_next_monday`). Tests:
  - `test_the_admin_menu_has_a_schedules_item` (`href="/en/admin/schedules"` on `/en/admin`).
  - `test_the_list_shows_doctors_at_the_admins_hospitals`.
  - `test_the_doctor_page_shows_weekly_hours_read_only_with_no_edit_controls`: weekly hours text present; no form posting to a slot, no `name="weekdays"` field; the only forms post to `/away` and `/away/remove`.
  - `test_saving_away_days_redirects_with_a_banner_and_lists_the_entry_and_the_affected_booking`: POST range Mon 19 Oct; 303 to the doctor page with `?saved=away_added`; the page lists the entry, the patient's name and time under "need a new time".
  - `test_saving_the_same_range_again_says_it_is_already_recorded` (`?saved=away_exists`).
  - `test_removing_an_entry_redirects_and_clears_the_list`.
  - `test_the_page_shows_names_and_times_only`: the patient's phone number string never appears.
  - `test_a_bad_range_re_renders_with_the_reason_and_saves_nothing`: past date gives the doctor page again with an error message and the right 4xx status.
  - `test_other_roles_and_signed_out_visitors_are_redirected` for every route (GET and POST), as `tests/test_queue_web_admin.py` does for the queue.
  - `test_another_hospitals_admin_is_sent_to_the_list` and `test_a_malformed_id_is_sent_to_the_list`.
  - `test_the_forms_are_plain_posts` (`method="post"`, no JavaScript needed).
  - `test_the_page_renders_in_urdu_right_to_left` (`/ur/admin/schedules` returns 200 with `dir="rtl"`).
- [ ] **Step 2: Run** the file. Expected: FAIL (404s).
- [ ] **Step 3: Implement `web/admin_schedule.py`** following `web/queue.py`: a `_guard` like the queue's (admin with at least one hospital), id parsing that redirects to the list on a bad id, write handlers that call `check_schedule_write_rate`, build `AwayCreate.model_validate(values)` and call the service. A private `_failure(...)` maps outcomes like `_schedule_failure` (`web/router.py:2556`): pydantic `ValidationError` to 422 via `_field_errors` (import it from `.router`), `ValidationFailed` to 422 with its `fields` and `__all__` banner, `ScheduleConflict` to 409 via `_conflict_message`, `ListFull` to 422 with `translate(exc.message_key, loc, **message_params(exc))`, `RateLimited` to 429, and `NotFound` to a redirect to the list (not a 404 page); every re-render first calls `await session.rollback()`. Success redirects. Parse `exception_id` as a repeated form field; `emergency` as a checkbox.
- [ ] **Step 4: Implement the templates** for the sketch in the spec (section 5.4), using existing classes and macros from `queue/admin.html` and the redesign; weekly hours as a plain list; the away form as a normal POST; one Remove form per entry posting its `exception_id`s. Add the nav item and `include_router` line, and the English and Urdu text.
- [ ] **Step 5: Run** the file, then `uv run pytest tests/test_web.py tests/test_queue_web_admin.py tests/test_verification.py -q -p no:cacheprovider`. Expected: all pass (known failing `test_design_tokens_match_design_doc` in `tests/test_web.py` is pre-existing on `dev`; ignore only that one).
- [ ] **Step 6: Commit** `feat(s1): the clinic admin's schedules pages`.

### Task 8: Completeness, docs and the whole suite

**Files:**
- Create: `tests/test_away_i18n.py`
- Modify: `CLAUDE.md`

- [ ] **Step 1: Write `tests/test_away_i18n.py`** modelled on `tests/test_queue_i18n.py`: scan `frontend/templates/admin/schedules.html`, `admin/schedule_doctor.html`, `booking/_row.html`, `booking/appointment.html` for `t('key')` and `web/admin_schedule.py` for `"adminsched.…"`, `"errors.…"`, `"nav.…"` keys; assert every key exists in both languages, `nav.schedules` and `errors.away_span_too_long` are included explicitly, and `missing_keys()["ur"] == []`.
- [ ] **Step 2: Run** it, fix any missing key. Expected: pass.
- [ ] **Step 3: Update `CLAUDE.md`:** a block "5d. Admin away days (S1)" after 5c (files, the rule in one sentence, that the admin never edits weekly hours in v1, no migration, names and times only), a reading-list entry, and the test command line.
- [ ] **Step 4: Run the full suite** `uv run pytest -q -p no:cacheprovider` (about 11 minutes) and lint (`uv run ruff check backend tests` and `uv run ruff format --check backend tests`). Confirm no migration was added: `git diff --name-only origin/dev...HEAD -- alembic` prints nothing. Expected: everything passes except the single pre-existing `test_design_tokens_match_design_doc`; report the exact counts.
- [ ] **Step 5: Real-browser check.** Copy `backend/ops/scripts/queue_demo.py` from the `demo/evaluation` branch into the worktree (do not commit it), run it on another port with its own temp folder, sign in as the patient and book Dr Ayesha for a day next week, sign in as `admin@example.com` and mark that day away, confirm the desk list names the patient, the patient's list and page show the notice, Remove clears it, and the Urdu page is right-to-left at 375 px; then stop the server and delete the copy.
- [ ] **Step 6: Commit** `docs(s1): CLAUDE.md and completeness tests`. Do not push; hand back to the user for the pull request into `dev`.
