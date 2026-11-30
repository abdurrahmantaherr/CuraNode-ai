# S1 — Clinic admin records away days; affected bookings are flagged — design (v1)

Date: 2026-11-13. Status: draft for approval. Story: S1 "Doctor Schedule Management"
(`CuraNode-AI_D1_UserStories.docx`). Builds on D7 (doctor schedule), P5 booking and the live queue.

## 1. Intent and why

The story: a clinic staff member manages a doctor's schedule and records emergency leave, so that
patients "never book a slot the doctor cannot attend" and affected patients are told. It is a
High-priority story and one of the four that are only partly built.

**The gap today.** Away days (D7 "time off", kinds `leave` and `emergency`) can only be saved by the
doctor, on their own page. Saving one never looks at existing bookings: they stay `booked`, nobody is
told, and later the desk's Check in is refused with "That session has ended". So the real failure is
silent.

**What we build:** (1) a clinic admin can record and remove away days for the doctors at their
hospital; (2) every booking that falls inside a live away day is *flagged*; (3) the patient sees a
notice with the way to reschedule or cancel; (4) the front desk sees who is affected, by name and time.

## 2. Goals, non-goals, anti-goals

**Goals**
- G1. The admin records away days for a doctor at *their* hospital: a date range (at most 31 days),
  whole days or a time window, normal or emergency, with an optional reason.
- G2. The admin can remove an away day they (or the doctor) recorded for that hospital.
- G3. A booking is *affected* whenever a live away row covers its time. This holds for away days
  recorded by anyone, including the doctor on their own page.
- G4. The patient sees the notice on the appointments list and the appointment page, with the
  existing reschedule and cancel actions. It disappears by itself.
- G5. The desk sees the doctor's weekly hours (read only), the coming away days, and the affected
  bookings in two groups: "need a new time" (booked) and "already at the clinic" (checked in).
- G6. No migration and no new table. English and Urdu. Audited. Rate limited.

**Non-goals (version 1)**
- Editing weekly hours or extra hours from the admin side ("Version B": same mechanism, later).
- Cancelling or moving a booking on the patient's behalf.
- Email, SMS or push (task F7). The notice is in the app only.
- Contact details: the desk sees names and times only, never a phone number (decided).
- Showing the reason to the patient. The reason is visible to the admin and the doctor only.
- Notices for patients who are already checked in (the staff tell them in person).
- Away days across all hospitals from an admin (an admin only acts on their own hospital).

**Anti-goals (a failure even if it "works")**
- An admin seeing or changing anything of another hospital's sessions.
- Any booking cancelled or moved silently.
- Any change to how the doctor's own schedule rules behave, or any D7 test changing.

## 3. Constraints

- The database is shared and the schema owner is busy: **no migration, no new table**.
- The app skips row-level security: every query filters by the caller's scope in code; a foreign or
  unknown id is one uniform `NotFound`.
- Every schedule write takes the per-doctor lock first (`schedule.service.lock_doctor`), then
  re-reads, then writes. Writes are all-or-nothing (D7 R9). Past dates are refused (R5). At most 200
  live exception rows per doctor (R7). One overlap definition lives in `schedule/engine.py`.
- Times are Pakistan time; `exception_date` is a Pakistan date; appointments store UTC.
- Audit rows hold ids only; a reason is recorded only by its length.
- The audit writer in `schedule/service.py` writes `actor_role = "doctor"` as a constant: the admin
  path must write `admin` (see 5.6).
- Existing page conventions: server-rendered, post then redirect, works without JavaScript, EN/UR with
  parity tests, no JSON API for schedule features.

## 4. Approaches considered

| | 1. Derive, small new module (chosen) | 2. Store a flag and notification rows | 3. Reuse the doctor functions |
|---|---|---|---|
| "Affected" | Worked out when a page loads from one lookup | Saved per booking at write time | As 1 |
| Database change | None | New column or table; schema owner approval | None |
| Can go stale | No | Yes, must sync on cancel, reschedule, leave removal | No |
| Risk to D7 | Low (doctor paths untouched) | Medium | Higher (33 acceptance criteria) |
| Size | ~5 days | ~7-8 days | ~4 days plus regression risk |

**Chosen: 1** (agreed in conversation). Reasons: no schema-owner dependency, nothing to keep in sync,
the doctor's code stays as it is. A notification table is only needed for real email/SMS later (F7).
Approach 3 would be chosen only if Version B were certain soon; the new module is written so that
Version B can reuse it.

## 5. Design

### 5.1 The rule: what "affected" means (pure)

An appointment is **affected** when all of these hold:
- its status is `booked` or `checked_in` (never `cancelled` or `done`), and its `schedule_id` is set;
- let `D` be its Pakistan date, `t` its Pakistan start time and `m` its session's `slot_minutes`;
- some live away row `E` exists with `E.schedule_id == appointment.schedule_id`, `E.exception_date == D`,
  `E.kind in (leave, emergency)` and `E.removed_at IS NULL`, whose **blocked hours** overlap the booking:
  `engine.overlaps(t, t + m, B_start, B_end)` (half-open; back-to-back is not an overlap), where the
  blocked hours are `E.start_time` to `E.end_time` for a window, and the **session row's own**
  `start_time` to `end_time` when the row has no times (a whole-session away day).

Why this is exact: D7 writes one away row per live session row it touches, and a booking carries its
own session row id. The test uses the session's own hours, not "the whole day": a booking made in *extra
hours* hangs off the same session row (the anchor), but its time lies outside that session's hours, so it
is correctly **not** flagged (D7's time-off-plus-extra-hours case). Away days recorded by the doctor across all hospitals produce the same rows, so
they flag bookings too (G3). The rule is a pure function in `schedule/away.py` (`is_affected(...)`),
taking plain values, with no database and no clock.

**Amendment 2026-11-27 (final review):** extra hours may be added over away time (D7 R4), and the
extra row hangs off a session row, often the very one that is away. A booking whose start lies inside a
live extra window (`kind = extra`, `removed_at IS NULL`) on its **own** `schedule_id` and the same
Pakistan date is **not** affected. "Inside" is the booking system's test (`booking.slots.in_window`:
`extra.start <= t < extra.end`, by the start alone). The extra rows are read in the same single query.

Groups: **need a new time** = status `booked` and start not in the past. **Already at the clinic** =
status `checked_in`. A `booked` appointment whose time has passed is not flagged (no-show).

### 5.2 Reads (`schedule/away.py`, database part)

- `affected_ids(session, rows)`: given a patient's own upcoming appointment rows, returns the set of
  ids that are affected. One query for the away rows joined to their session rows
  (`schedule_id IN (...)`, dates `IN (...)`, `removed_at IS NULL`, kind leave or emergency), then the
  rule in Python. No query at all when the patient has no upcoming booked rows. Python, not SQL, does
  the time-of-day test, so it is the same on SQLite and PostgreSQL. This adds at most **one** query to
  the patient's list and detail pages.
- `overview(session, actor, doctor_id, clinic_id)`: the desk's data for one doctor at one hospital:
  the weekly slots at that hospital (read only), the coming away entries, and the affected bookings
  (patient name, time, status) grouped as in 5.1. Names come from `patient.full_name`; nothing else.

An away *entry* groups away rows with the same date, kind, window and reason across that hospital's
sessions (one entry per day, however many sessions the day has).

### 5.3 Writes (`schedule/admin_service.py`)

All functions take the admin `Actor`, require `role == clinic_admin`, and check the scope live:
`clinic_id in actor.clinic_ids` and the doctor has an **active** affiliation at that clinic. Anything
else raises the uniform `NotFound`.

- `add_away(session, actor, doctor_id, clinic_id, body)`: `body` = `date_from`, `date_to`,
  `start_time?`, `end_time?` (both or neither), `emergency`, `reason?`.
  1. Validate: from <= to; from >= today (R5); span <= 31 days; times as in `TimeOffCreate`.
  2. `lock_doctor(doctor_id)`, then `load(session, doctor)` (existing).
  3. For each day, `engine.time_off_rows(day, loaded.slots, clinic_id, start, end)`: **the clinic is
     always the admin's, never "all"**. Days with nothing to block are skipped; if no day blocks
     anything, refuse with `errors.schedule_nothing_to_block`.
  4. **Skip duplicates:** a planned row is skipped when a live away row already covers it (same
     session and date, whole-session or a window that contains it), so saving the same range twice
     does not create twin rows.
  5. `check_exception_budget` for the rows to add (R7), then insert all rows in one transaction.
  6. One audit row per row written (`schedule.exception.add`), written as role `admin`.
  7. Return the number of days and of rows saved, so the page can say "Saved: 3 days. 2 bookings need a
     new time."
- `remove_away(session, actor, doctor_id, clinic_id, exception_ids)`: removes the rows of one entry.
  Every id must belong to the doctor and to a session at the admin's hospital, must be live away time,
  and must not be dated in the past (R5); `engine.time_off_removal_conflicts` (R4b) is applied exactly
  as in the doctor's flow. All or nothing; soft remove (`removed_at`); audit `schedule.exception.remove`.
- `list_doctors(session, actor)`: doctors with an active affiliation at any of the admin's hospitals
  (verified or pending; the page shows the status), one row per doctor and hospital, by name.

### 5.4 Pages (`web/admin_schedule.py`, templates under `frontend/templates/admin/`)

New admin menu item **Schedules** (`nav.schedules`, after Queue in `_admin_nav`). Guard: same pattern as
the queue desk (signed in, clinic admin, has a clinic).

- `GET /{locale}/admin/schedules`: doctors at my hospitals.
- `GET /{locale}/admin/schedules/{clinic_id}/{doctor_id}`: the doctor at that hospital: weekly hours
  (read only), the "Mark away" form, coming away days with Remove, and the affected bookings.
- `POST .../away` (add) and `POST .../away/remove`: rate limited with `check_schedule_write_rate`;
  success redirects with a banner (`?saved=away_added|away_removed`); a refusal re-renders the page
  with the reason and the right status code. Unknown or foreign ids redirect to the list.

```
Dr Ayesha Khan, Shifa Clinic
Weekly hours (read only)   Mon 09:00-13:00 (15 min per patient)
Mark away   From [17 Nov] To [19 Nov]  (o) whole days ( ) hours [__:__]-[__:__]
            [ ] Emergency   Reason (optional) [__________]   [Save]
Coming up   17-19 Nov  Emergency   [Remove]
Affected bookings
  Need a new time:      Zainab Demo  Mon 17 Nov 10:00 | Omar Demo  Mon 17 Nov 10:15
  Already at the clinic: Hira Noor   Mon 17 Nov 10:30
```

### 5.5 Patient notice and the queue

> Superseded for the live queue by `2026-11-27-s1-queue-away-box-design.md`.

- `booking.service.my_appointments` and `appointment_for_patient` set a new `AppointmentRow` field
  `needs_new_time: bool` (default False) from `affected_ids`, only for `booked` upcoming rows.
- `booking/_row.html`: a badge "Doctor away: please reschedule". `booking/appointment.html`: a banner,
  "{doctor} is away on {day}. Please choose a new time or cancel.", above the existing actions, which
  already include Reschedule and Cancel. No reason is shown. Emergency and normal away look the same
  to the patient.
- **Queue:** `queueing.service.check_in` refuses a booking that is affected with a new reason
  `doctor_away` ("The doctor is away that day."), checked before `session_over`, so the message is
  true. This is the only change to the queue.

### 5.6 The audit role

- `schedule.service.write_audit` gets an optional keyword `role` (default `ACTOR_ROLE`, unchanged for
  the doctor); the admin path passes `"admin"`.
- The doctor sees an admin-recorded away day in their normal "coming up" list on their own page, as any
  away day. The page does **not** label who recorded it in version 1 (see section 11).

### 5.7 Language, audit, limits

- English and Urdu keys: `nav.schedules`, `adminsched.*`, `booking.away.*`, `errors.queue_doctor_away`
  (and any new `errors.*` for range limits). The existing catalogue parity tests must pass.
- Audit actions are the existing `schedule.exception.add` and `.remove`, with the actor role `admin`.
  A reason is recorded only by its length.
- Write limit: the existing schedule write budget (30 a minute per user).

## 6. Edge cases

| Case | Behaviour |
|---|---|
| Admin saves the same range twice | Second save adds no rows (duplicate skip); says "already recorded". |
| Day with no session at that hospital | Skipped; if every day is skipped: "Nothing to block". |
| Whole range in the past, or from > to, or > 31 days | Refused with a specific message, nothing saved. |
| Would push past 200 rows | Refused (R7), nothing saved. |
| Doctor also works at another hospital the same day | That hospital is untouched. |
| Doctor recorded all-hospitals leave himself | Bookings at this hospital are flagged too. |
| Window away covers only part of a session | Only bookings overlapping the window are flagged. |
| Away day removed | Flags and notices disappear at once (derived). |
| Admin of two hospitals | The hospital is part of the URL; each act is scoped to it. |
| Booked time already passed today | Not flagged. |
| Patient reschedules to a time that is also away | Not possible: away time is not offered. |
| Admin removes a day the doctor recorded for all hospitals | Only this hospital's rows are removed; the doctor's other hospitals keep theirs. |
| A booking made in extra hours on an away day | Not flagged (the rule uses the session's own hours). |
| Admin or doctor id that is not theirs | One uniform NotFound / redirect. |

## 7. Acceptance criteria

1. An admin saves away days for a doctor at their hospital; one away row per session and day exists,
   and one `schedule.exception.add` audit row each, with role `admin`.
2. Bookings in the window appear under "need a new time" (booked) or "already at the clinic" (checked
   in), showing names and times only.
3. The patient sees the badge and the banner; both vanish after rescheduling, cancelling, or removal
   of the away day.
4. An admin of another hospital, or a patient, doctor or signed-out visitor, cannot use the pages or
   see the data (redirects or NotFound).
5. Weekly hours are read only; there is no way to edit them from the admin pages.
6. Range rules (31 days, past, from > to, nothing to block, 200 cap) refuse cleanly and save nothing.
7. Saving twice creates no duplicate rows.
8. `check_in` of an affected booking is refused with `doctor_away`.
9. Away days recorded by the doctor also flag bookings and show the patient notice.
10. A booking made in extra hours on a day whose regular session is away is **not** flagged.
    (Amended 2026-11-27: this includes extra hours that lie over the away time itself: a booking that
    starts inside a live extra window on its session and date is not flagged.)
11. The doctor's own page lists an admin-recorded away day (and can remove it, as any away day).
12. No migration; `alembic heads` unchanged; every existing D7, booking and queue test passes unchanged.
13. English and Urdu parity tests pass; the pages work without JavaScript and at 375 px.

## 8. Testing plan (shape)

Pure rule tests (whole session, window, back-to-back, statuses, other dates), service tests on SQLite
with the frozen clock and the existing booking helpers, web tests per role, patient-page tests, the
queue refusal, an audit-role test, a query-count test (the patient list adds at most one query), and a
regression guard that the doctor's schedule functions are unchanged.

## 9. Left to the builder

Exact CSS and markup (follow the redesign tokens and the queue desk templates); wording of the Urdu
text; names of internal helpers; the Remove control's confirmation (a plain form is enough); how the
entry grouping is keyed.

## 10. Calls made without asking (check these)

- A date range of at most **31 days** per entry.
- Duplicate away rows are **skipped**, not refused.
- Pending doctors are listed for the admin too (a status badge shows it).
- The doctor's page does **not** say who recorded an away day (changed from the conversation, see 11).
- The patient never sees the reason, and emergency looks the same as normal away.
- Away days recorded by the **doctor** flag bookings too (a free consequence of the derived rule).
- `check_in` gets the `doctor_away` refusal (the only queue change).

## 11. Not in this version (Version B and beyond)

- Labelling an away day "recorded by the clinic admin" on the doctor's page: `schedule_exception` has no
  author column and the audit log keeps the row id only inside a JSON text field, so a cheap, correct
  lookup needs a column (a migration) or an indexed audit field. Left for later.
The admin editing weekly hours and extra hours (reuse `admin_service`, add `add_slots`,
`update_slot`, `remove_slot`, `add_extra` with the same scope check); email/SMS/push notices (F7);
cancelling on the patient's behalf; away days across several hospitals from an admin.
