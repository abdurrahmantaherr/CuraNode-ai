# S1 follow-up — "Doctor away" box on the live queue — short design

Date: 2026-11-27. Status: draft for approval. Follows
`2026-11-13-s1-admin-away-days-design.md`; same branch (`feature/s1-admin-away`), before the PR.
It replaces that design's "this is the only change to the queue" (5.5) and the "Known limitation
(queue)" note in `CLAUDE.md`.

## 1. Why

The queue lists patients under the doctor's working hours **after** away time is cut out. A doctor
marked away today (whole session, or some hours) therefore takes patients off the desk and doctor
queue, including people already waiting at the clinic, while their own page still says "You're
next".

**Success:** nobody expected or waiting today disappears; staff can see who to speak to; a patient's
page never asks them to get ready while their doctor is away.

## 2. Approaches considered

| | What | Trade-off |
|---|---|---|
| **A (chosen)** | A separate "Doctor away" box on the queue page | One new section; the normal queue works as before |
| B | Keep them in the normal queue with an "away" badge | Cut hours must be rebuilt and positions reworked: more change, more risk |
| C | Refuse an away day for today while patients are checked in | Smallest; blocks real emergencies and misses away days the doctor records |

## 3. How it works

All of this is about **today** and is worked out on read. No migration, nothing new stored.
It applies to away days recorded by the admin and by the doctor.

Two terms:
- **Affected booking:** the S1 rule (`schedule/away.py`), unchanged.
- **Doctor working now:** the current time is inside one of that session's remaining hours today
  (extra hours included).

### 3.1 Who is in the box

One box per doctor and hospital that has at least one of these today:
1. an affected booking that is `booked` or `checked_in` (not arrived, waiting, or in the room);
2. a patient still **waiting** for a session whose away hours are running right now, even if their
   own time was earlier.

A patient in the box is not also listed in the normal queue. A patient who was in the box only by
rule 2 goes back to the normal queue when the away hours end. A walk-in is judged by arrival time,
by the same rules.

### 3.2 The desk

Boxes sit above the normal sessions. The "No doctor sessions today" message does not show while a
box exists.

```
! Dr Ayesha Khan · City Clinic: away time today. Please speak to these patients.
   Hamza   booked 10:00   in the room    [Mark seen] [Put back]
   Bilal   booked 10:20   waiting        [Send in]  <- only while the doctor is working now
   Sana    booked 11:00   not arrived
```

- Names and times only (walk-ins keep their badge). Order: in the room, waiting (queue order), not
  arrived (by time).
- **Send in** shows for a waiting patient only while the doctor is working now. So there is none
  during an absence, and it returns when a doctor comes back after some hours away.
- **Mark seen** and **Put back** work for someone in the room.
- No "Move up" or "Make next" in the box. The normal queue's moves and positions ignore box patients.
- The server refuses a forbidden action sent from an old page, with the existing message
  "The doctor is away that day."

### 3.3 The patient

Appointment page and list:

| Patient is in the box and... | Sees |
|---|---|
| checked in, doctor not working now | "Your doctor is away. Please speak to the front desk." (list badge "Doctor away") |
| checked in, doctor working now | "Please speak to the front desk about your turn." |
| not arrived, booked time still ahead | the existing S1 notice only; no queue card |
| not arrived, booked time passed | "Your doctor is away. Please speak to the front desk." |
| in the room | unchanged |

The card keeps refreshing, so removing the away day puts the normal queue card back. Other
patients' positions and waiting counts leave box patients out.

### 3.4 The doctor, and wording

- The doctor's queue (dashboard and appointments page) shows the same box with no buttons.
- The admin's help line (`adminsched.affected.at_clinic_help`) now says those patients are listed on
  the queue page under the away box. All new and changed text in English and Urdu.

## 4. Not included

- No button to cancel a checked-in or not-arrived visit.
- Check-in stays refused for an affected booking, even after the doctor returns.
- No email or SMS. No change to the dashboards' summary cards.

## 5. Done when

1. Whole session away today: the doctor's in-room, waiting and not-arrived patients are all in the
   box at their hospital, and the "no sessions" message is gone.
2. Some hours away: affected patients are in the box; the others stay in the normal queue.
3. While away hours run, earlier-time waiting patients are in the box; afterwards they are back.
4. No Send in while the doctor is not working now, on the page and on the server; it works for a box
   patient once the doctor is back (still refused if the room is occupied).
5. Mark seen and Put back work for a box patient in the room.
6. No patient appears twice; positions and counts leave box patients out.
7. A waiting patient whose doctor is away never sees "You're next".
8. The patient table in 3.3 holds.
9. Removing the away day restores the normal queue with everyone in their earlier order, and no two
   share a place, including patients checked in during the absence.
10. The doctor sees the box read only; another hospital's admin sees nothing of it.
11. A day with no away time looks and behaves as before, with at most one extra database read per
    queue or appointment page; an away day at most two.
12. No migration; the whole test suite and lint pass.

## 6. Left to the builder

Markup and CSS (follow the queue desk styles), exact Urdu wording, and where the read lives.
