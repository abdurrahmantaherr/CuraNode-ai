"""Server-rendered pages for S1: the clinic admin records a doctor's away days.

Every rule lives in `schedule/admin_service.py`; this module only turns forms
into service calls and results into pages, mirroring `web/queue.py`. Every
action works without JavaScript: a POST acts and redirects, and a refused action
shows the same page again with the reason. Weekly hours are shown read only:
there is no route here that changes them.

Scope is the service's job and has one answer, `NotFound`, for an unknown id, a
foreign hospital or doctor, or a malformed id: the admin is sent to the list.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from ..db import types as dbtypes
from ..deps import Actor, OptionalActorDep, SessionDep, check_schedule_write_rate
from ..errors import (
    ListFull,
    NotFound,
    RateLimited,
    ScheduleConflict,
    ValidationFailed,
    message_params,
)
from ..i18n.catalogue import normalise_locale, translate
from ..schedule import admin_service
from ..schedule import service as schedule_service
from ..schedule.schemas import AwayCreate
from .router import _admin_nav, _admin_page_guard, _conflict_message, _field_errors, _render

router = APIRouter(tags=["web-admin-schedule"])

# `?saved=` values the doctor page understands (anything else is ignored).
_SAVED = {
    "away_added": "adminsched.saved.away_added",
    "away_exists": "adminsched.saved.away_exists",
    "away_removed": "adminsched.saved.away_removed",
}

_AWAY_FIELDS = ("date_from", "date_to", "start_time", "end_time", "emergency", "reason")

# The shared schedule messages speak to the doctor ("You have no hours..."), or name
# the doctor's 30-day view; on the desk's page they are said the desk's way.
_DESK_WORDING = {
    "errors.schedule_nothing_to_block": "adminsched.error.nothing_to_block",
    "errors.schedule_range_invalid": "adminsched.error.range_order",
}


def _guard(request: Request, locale: str, actor: Actor | None) -> Response | None:
    """The admin pages' redirects, plus: an admin with no clinic yet goes to their dashboard."""
    if (redirect := _admin_page_guard(request, locale, actor)) is not None:
        return redirect
    assert actor is not None
    if not actor.clinic_ids:
        return RedirectResponse(f"/{normalise_locale(locale)}/admin", status_code=303)
    return None


def _parse_id(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None


def _to_list(loc: str) -> Response:
    return RedirectResponse(f"/{loc}/admin/schedules", status_code=303)


def _doctor_path(loc: str, clinic_id: uuid.UUID, doctor_id: uuid.UUID) -> str:
    return f"/{loc}/admin/schedules/{clinic_id}/{doctor_id}"


def _agent(request: Request) -> str | None:
    return request.headers.get("user-agent")


def _hhmm(value: Any) -> str:
    return value.strftime("%H:%M")


def _day(loc: str, value: date | datetime) -> dict[str, str]:
    """A date as a weekday name and an ISO date (shown left to right). A
    datetime (already Pakistan time) gives its date only; the caller shows the
    time separately, so the page never prints a raw timestamp."""
    day = value.date() if isinstance(value, datetime) else value
    return {"day": translate(f"weekday.{day.weekday()}", loc), "date": day.isoformat()}


def _desk_text(key: str, loc: str, **params: Any) -> str:
    return translate(_DESK_WORDING.get(key, key), loc, **params)


# ── The list ─────────────────────────────────────────────────────────────
@router.get("/{locale}/admin/schedules", response_class=HTMLResponse)
async def schedules_page(
    request: Request, locale: str, session: SessionDep, actor: OptionalActorDep
) -> Response:
    if (redirect := _guard(request, locale, actor)) is not None:
        return redirect
    assert actor is not None
    loc = normalise_locale(locale)
    doctors = await admin_service.list_doctors(session, actor)
    return _render(
        request,
        "admin/schedules.html",
        loc,
        path_suffix="/admin/schedules",
        crumb=translate("admin.dashboard.title", loc),
        page_title=translate("adminsched.title", loc),
        nav_items=_admin_nav(loc, current="schedules"),
        doctors=doctors,
    )


# ── One doctor at one hospital ───────────────────────────────────────────
async def _render_doctor(
    request: Request,
    loc: str,
    session: SessionDep,
    actor: Actor,
    clinic_id: uuid.UUID,
    doctor_id: uuid.UUID,
    *,
    status_code: int = 200,
    saved: str = "",
    form_state: dict[str, Any] | None = None,
    page_error: str | None = None,
) -> Response:
    try:
        view = await admin_service.overview(session, actor, doctor_id, clinic_id)
    except NotFound:
        return _to_list(loc)
    weekly = [
        {
            "day": translate(f"weekday.{w.weekday}", loc),
            "window": f"{_hhmm(w.start)}-{_hhmm(w.end)}",
            "per_patient": translate("adminsched.weekly.per_patient", loc, minutes=w.slot_minutes),
        }
        for w in view.weekly
    ]
    entries = [
        {
            **_day(loc, e.day),
            "kind": translate(f"adminsched.kind.{e.kind}", loc),
            "window": (
                f"{_hhmm(e.start)}-{_hhmm(e.end)}"
                if e.start and e.end
                else translate("adminsched.whole_day", loc)
            ),
            "reason": e.reason,
            "ids": [str(i) for i in e.exception_ids],
        }
        for e in view.entries
    ]

    def lines(found: list[admin_service.AffectedLine]) -> list[dict[str, str]]:
        return [
            {"name": line.patient_name, **_day(loc, line.starts_at), "time": _hhmm(line.starts_at)}
            for line in found
        ]

    key = _SAVED.get(saved)
    path = _doctor_path(loc, clinic_id, doctor_id)
    return _render(
        request,
        "admin/schedule_doctor.html",
        loc,
        status_code=status_code,
        path_suffix=path[len(f"/{loc}") :],
        crumb=translate("admin.dashboard.title", loc),
        page_title=translate("adminsched.title", loc),
        nav_items=_admin_nav(loc, current="schedules"),
        view=view,
        page_path=path,
        today=dbtypes.today_pk().isoformat(),
        weekly=weekly,
        entries=entries,
        need_new_time=lines(view.need_new_time),
        at_clinic=lines(view.at_clinic),
        form_state=form_state,
        saved=translate(key, loc) if key else None,
        page_error=page_error,
    )


@router.get("/{locale}/admin/schedules/{clinic_id}/{doctor_id}", response_class=HTMLResponse)
async def schedule_doctor_page(
    request: Request,
    locale: str,
    clinic_id: str,
    doctor_id: str,
    session: SessionDep,
    actor: OptionalActorDep,
    saved: str = "",
) -> Response:
    if (redirect := _guard(request, locale, actor)) is not None:
        return redirect
    assert actor is not None
    loc = normalise_locale(locale)
    clinic, doctor = _parse_id(clinic_id), _parse_id(doctor_id)
    if clinic is None or doctor is None:
        return _to_list(loc)
    return await _render_doctor(request, loc, session, actor, clinic, doctor, saved=saved)


async def _failure(
    request: Request,
    loc: str,
    session: SessionDep,
    actor: Actor,
    clinic_id: uuid.UUID,
    doctor_id: uuid.UUID,
    exc: Exception,
    *,
    form: str,
    values: dict[str, Any],
) -> Response:
    """Map a failed write onto the re-rendered doctor page (as `_schedule_failure`)."""
    await session.rollback()  # let go of the doctor lock before drawing the page

    def state(errors: dict[str, str], banner: str | None = None) -> dict[str, Any]:
        return {"form": form, "values": values, "errors": errors, "banner": banner}

    async def page(code: int, **kw: Any) -> Response:
        return await _render_doctor(
            request, loc, session, actor, clinic_id, doctor_id, status_code=code, **kw
        )

    if isinstance(exc, ValidationError):
        errors = _field_errors(exc, loc)
        for err in exc.errors():
            field = str(err["loc"][0]) if err["loc"] else "__all__"
            if err["msg"] in _DESK_WORDING:
                errors[field] = _desk_text(err["msg"], loc)
        return await page(422, form_state=state(errors, errors.pop("__all__", None)))
    if isinstance(exc, ValidationFailed):
        fields = {k: _desk_text(v, loc) for k, v in exc.details.get("fields", {}).items()}
        banner = fields.pop("__all__", None)
        return await page(422, form_state=state(fields, banner))
    if isinstance(exc, ScheduleConflict):
        return await page(409, form_state=state({}, _conflict_message(loc, exc)))
    if isinstance(exc, ListFull):
        banner = translate(exc.message_key, loc, **message_params(exc))
        return await page(422, form_state=state({}, banner))
    if isinstance(exc, NotFound):
        return _to_list(loc)
    if isinstance(exc, RateLimited):
        return await page(429, page_error=translate("errors.rate_limited", loc))
    return await page(500, page_error=translate("errors.internal", loc))


@router.post("/{locale}/admin/schedules/{clinic_id}/{doctor_id}/away")
async def add_away(
    request: Request,
    locale: str,
    clinic_id: str,
    doctor_id: str,
    session: SessionDep,
    actor: OptionalActorDep,
) -> Response:
    """Mark the doctor away. "Whole days" (the default) sends no times, whatever the
    time boxes hold, so the choice works without JavaScript; "Some hours" needs both."""
    if (redirect := _guard(request, locale, actor)) is not None:
        return redirect
    assert actor is not None
    loc = normalise_locale(locale)
    clinic, doctor = _parse_id(clinic_id), _parse_id(doctor_id)
    if clinic is None or doctor is None:
        return _to_list(loc)
    form = await request.form()
    span = "hours" if form.get("span") == "hours" else "days"
    shown: dict[str, Any] = {f: str(form.get(f, "")) for f in _AWAY_FIELDS}
    shown["span"] = span
    values = {f: shown[f] for f in _AWAY_FIELDS}
    if span == "days":
        values["start_time"] = values["end_time"] = ""
    try:
        await check_schedule_write_rate(actor)
        if span == "hours" and not (values["start_time"].strip() or values["end_time"].strip()):
            raise schedule_service.invalid("start_time", "adminsched.error.hours_needed")
        body = AwayCreate.model_validate(values)
        result = await admin_service.add_away(
            session, actor, doctor, clinic, body, user_agent=_agent(request)
        )
    except Exception as exc:  # noqa: BLE001 - every outcome is mapped onto the page
        return await _failure(
            request, loc, session, actor, clinic, doctor, exc, form="away", values=shown
        )
    saved = "away_exists" if result.rows_saved == 0 and result.rows_skipped > 0 else "away_added"
    return RedirectResponse(f"{_doctor_path(loc, clinic, doctor)}?saved={saved}", status_code=303)


@router.post("/{locale}/admin/schedules/{clinic_id}/{doctor_id}/away/remove")
async def remove_away(
    request: Request,
    locale: str,
    clinic_id: str,
    doctor_id: str,
    session: SessionDep,
    actor: OptionalActorDep,
) -> Response:
    """Remove one away entry: its rows arrive as repeated `exception_id` fields."""
    if (redirect := _guard(request, locale, actor)) is not None:
        return redirect
    assert actor is not None
    loc = normalise_locale(locale)
    clinic, doctor = _parse_id(clinic_id), _parse_id(doctor_id)
    if clinic is None or doctor is None:
        return _to_list(loc)
    raw = (await request.form()).getlist("exception_id")
    ids = [_parse_id(str(value)) for value in raw]
    try:
        if not ids or any(i is None for i in ids):
            raise NotFound()
        await check_schedule_write_rate(actor)
        await admin_service.remove_away(
            session,
            actor,
            doctor,
            clinic,
            [i for i in ids if i is not None],
            user_agent=_agent(request),
        )
    except Exception as exc:  # noqa: BLE001 - every outcome is mapped onto the page
        return await _failure(
            request, loc, session, actor, clinic, doctor, exc, form="remove", values={}
        )
    return RedirectResponse(
        f"{_doctor_path(loc, clinic, doctor)}?saved=away_removed", status_code=303
    )
