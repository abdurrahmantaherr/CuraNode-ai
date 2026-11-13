"""S1: a clinic admin records and removes a doctor's away days.

Scope first, always: the caller must be a clinic admin, the hospital must be
one of theirs, and the doctor must have an active link to it. Anything else is
the one uniform `NotFound` (never a different error for "exists but not
yours"), raised before any lock is taken or row is touched. The hospital is
always the admin's, never "all hospitals": rows at the doctor's other
hospitals are neither created nor removed here.

Then the D7 write pattern: lock the named doctor, re-read (`load`), check,
write, audit, commit; all or nothing. The doctor's `begin_write` is not used,
because it resolves the signed-in doctor. Away rows are D7's own `leave` and
`emergency` rows, so the doctor's page shows them and the doctor can remove
them like any other. Audit rows are written with role "admin".
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, time, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..audit import writer as audit
from ..db import types as dbtypes
from ..db.models import (
    Doctor,
    DoctorAffiliation,
    DoctorSchedule,
    ScheduleException,
    ScheduleExceptionType,
    UserRole,
)
from ..deps import Actor
from ..errors import NotFound
from . import engine
from . import service as schedule_service
from .schemas import AwayCreate

AUDIT_ROLE = "admin"
AWAY_KINDS = (ScheduleExceptionType.LEAVE, ScheduleExceptionType.EMERGENCY)


@dataclass(frozen=True)
class AwayResult:
    """What one save did: days with at least one new row, rows written, and
    planned rows skipped because a live away row already covers them."""

    days_saved: int
    rows_saved: int
    rows_skipped: int


# ── Scope ────────────────────────────────────────────────────────────────
async def _require_scope(
    session: AsyncSession, actor: Actor, doctor_id: uuid.UUID, clinic_id: uuid.UUID
) -> Doctor:
    """The named doctor, if the caller may act on them at `clinic_id`."""
    if actor.role != UserRole.CLINIC_ADMIN.value or clinic_id not in actor.clinic_ids:
        raise NotFound()
    doctor = (
        await session.execute(
            select(Doctor)
            .join(DoctorAffiliation, DoctorAffiliation.doctor_id == Doctor.id)
            .where(
                Doctor.id == doctor_id,
                DoctorAffiliation.clinic_id == clinic_id,
                DoctorAffiliation.status == schedule_service.LIVE,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if doctor is None:
        raise NotFound()
    return doctor


async def _lock_and_load(
    session: AsyncSession, doctor: Doctor, clinic_id: uuid.UUID
) -> schedule_service.Loaded:
    """Lock, re-read, and re-check the link under the lock."""
    await schedule_service.lock_doctor(session, doctor.id)
    loaded = await schedule_service.load(session, doctor)
    if not any(
        a.clinic_id == clinic_id and a.status == schedule_service.LIVE
        for a in loaded.affiliations.values()
    ):
        raise NotFound()
    return loaded


# ── Add ──────────────────────────────────────────────────────────────────
def _days(date_from: date, date_to: date) -> list[date]:
    return [date_from + timedelta(days=i) for i in range((date_to - date_from).days + 1)]


def _already_covered(
    loaded: schedule_service.Loaded, day: date, planned: engine.TimeOffRow
) -> bool:
    """True when a live away row on the same session and date already blocks
    every hour the planned row would: a whole-session row, or a window that
    contains the planned one."""
    slot = loaded.slot_rows[planned.schedule_id]
    want_start: time = planned.start or slot.start_time
    want_end: time = planned.end or slot.end_time
    for row in loaded.exception_rows.values():
        if row.schedule_id != planned.schedule_id or row.exception_date != day:
            continue
        if row.kind not in AWAY_KINDS or row.removed_at is not None:
            continue
        have_start = row.start_time or slot.start_time
        have_end = row.end_time or slot.end_time
        if have_start <= want_start and want_end <= have_end:
            return True
    return False


async def add_away(
    session: AsyncSession,
    actor: Actor,
    doctor_id: uuid.UUID,
    clinic_id: uuid.UUID,
    body: AwayCreate,
    *,
    user_agent: str | None = None,
) -> AwayResult:
    """One away row per live session of the doctor at the admin's hospital on
    each day of the range (whole sessions, or the window's intersection with
    each). Rows already covered are skipped, so saving twice adds nothing.
    The body is already valid: dates from today, from <= to, <= 31 days."""
    doctor = await _require_scope(session, actor, doctor_id, clinic_id)
    loaded = await _lock_and_load(session, doctor, clinic_id)

    planned_any = False
    to_add: list[tuple[date, engine.TimeOffRow]] = []
    skipped = 0
    for day in _days(body.date_from, body.date_to):
        for item in engine.time_off_rows(
            day, loaded.slots, clinic_id, body.start_time, body.end_time
        ):
            planned_any = True
            if _already_covered(loaded, day, item):
                skipped += 1
            else:
                to_add.append((day, item))
    if not planned_any:
        raise schedule_service.invalid("__all__", "errors.schedule_nothing_to_block")
    if not to_add:
        return AwayResult(days_saved=0, rows_saved=0, rows_skipped=skipped)
    schedule_service.check_exception_budget(loaded, len(to_add))

    kind = ScheduleExceptionType.EMERGENCY if body.emergency else ScheduleExceptionType.LEAVE
    created = [
        ScheduleException(
            id=dbtypes.uuid7(),
            schedule_id=item.schedule_id,
            exception_date=day,
            kind=kind,
            start_time=item.start,
            end_time=item.end,
            reason=body.reason,
            created_at=dbtypes.utcnow(),
        )
        for day, item in to_add
    ]
    session.add_all(created)
    await session.flush()
    for row in created:
        await schedule_service.write_audit(
            session,
            actor,
            action=audit.SCHEDULE_EXCEPTION_ADD,
            resource_type="schedule_exception",
            resource_id=row.id,
            detail=schedule_service.exception_detail(loaded, row),
            user_agent=user_agent,
            role=AUDIT_ROLE,
        )
    await session.commit()
    return AwayResult(
        days_saved=len({day for day, _ in to_add}),
        rows_saved=len(created),
        rows_skipped=skipped,
    )


# ── Remove ───────────────────────────────────────────────────────────────
async def remove_away(
    session: AsyncSession,
    actor: Actor,
    doctor_id: uuid.UUID,
    clinic_id: uuid.UUID,
    exception_ids: Sequence[uuid.UUID],
    *,
    user_agent: str | None = None,
) -> int:
    """Soft-remove the rows of one away entry; returns how many. Every id must
    be live away time of this doctor on a session at the admin's hospital
    (else `NotFound`), none may be dated in the past (R5), and R4b applies as
    in the doctor's flow. All or nothing."""
    doctor = await _require_scope(session, actor, doctor_id, clinic_id)
    ids = list(exception_ids)
    if not ids or len(set(ids)) != len(ids):
        raise NotFound()
    loaded = await _lock_and_load(session, doctor, clinic_id)

    # Read directly, not from `loaded.exception_rows`, which leaves out past rows.
    rows = list(
        (
            await session.execute(
                select(ScheduleException)
                .join(DoctorSchedule, DoctorSchedule.id == ScheduleException.schedule_id)
                .join(DoctorAffiliation, DoctorAffiliation.id == DoctorSchedule.affiliation_id)
                .where(
                    ScheduleException.id.in_(ids),
                    DoctorAffiliation.doctor_id == doctor.id,
                    DoctorAffiliation.clinic_id == clinic_id,
                    ScheduleException.kind.in_(AWAY_KINDS),
                    ScheduleException.removed_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if len(rows) != len(ids):
        raise NotFound()  # foreign, nonexistent, removed or not away time look the same
    if any(row.exception_date < loaded.today for row in rows):
        raise schedule_service.invalid("__all__", "errors.schedule_past_date")

    # R4b, as if the rows were removed one after another: each check sees the
    # rows before it already gone, so removing them together cannot expose a
    # slot under extra hours that removing one alone would not.
    rows.sort(key=lambda r: (r.exception_date, r.start_time or time.min, str(r.id)))
    gone: set[uuid.UUID] = set()
    for row in rows:
        remaining = [e for e in loaded.exceptions if e.id not in gone]
        schedule_service.raise_first(
            loaded, engine.time_off_removal_conflicts(row.id, loaded.slots, remaining)
        )
        gone.add(row.id)

    now = dbtypes.utcnow()
    for row in rows:
        row.removed_at = now
    await session.flush()
    for row in rows:
        await schedule_service.write_audit(
            session,
            actor,
            action=audit.SCHEDULE_EXCEPTION_REMOVE,
            resource_type="schedule_exception",
            resource_id=row.id,
            detail=schedule_service.exception_detail(loaded, row),
            user_agent=user_agent,
            role=AUDIT_ROLE,
        )
    await session.commit()
    return len(rows)
