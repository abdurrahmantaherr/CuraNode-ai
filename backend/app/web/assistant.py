"""Doctor Assistant pages.

  /{locale}/doctor/assistant                          the patients who shared with this doctor
  /{locale}/doctor/patient/{patient_id}/assistant     the assistant for one patient

The page is a shell: the summary, the highlights and the chat are fetched by `assistant.js` from the
JSON API (`assistant/router.py`). Access is real: only a verified doctor reaches either page, the patient page
re-checks the patient's live grant on every view, and every refusal (no grant, revoked, expired,
unknown id) is the same "not found" page as an unknown patient (D2). The client reads its words and the
API addresses from a JSON block in the page.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from ..consent import service as consent_service
from ..db import types as dbtypes
from ..deps import OptionalActorDep, SessionDep
from ..doctor.rows import build_rows
from ..errors import NotFound
from ..i18n.catalogue import normalise_locale, translate
from .router import _doctor_nav, _doctor_page_guard, _render, _render_lookup

router = APIRouter(tags=["web-assistant"])

# The words the script needs. `{n}`, `{when}`, `{sources}` and `{seconds}` stay as written: the
# script fills them in, so the page and the script say the same thing in either language.
_CLIENT_KEYS = (
    "assistant.step.retrieve",
    "assistant.step.analyze",
    "assistant.step.ready",
    "assistant.step.failed",
    "assistant.analyzing",
    "assistant.analyzed",
    "assistant.summary.by_rules",
    "assistant.just_now",
    "assistant.seconds_ago",
    "assistant.minutes_ago",
    "assistant.highlights.empty",
    "assistant.severity.critical",
    "assistant.severity.warning",
    "assistant.severity.ok",
    "assistant.ai_generated",
    "assistant.mark_reviewed",
    "assistant.reviewed",
    "assistant.chat.welcome",
    "assistant.chat.thinking",
    "assistant.chat.you",
    "assistant.chat.assistant",
    "assistant.tag.records",
    "assistant.tag.sources",
    "assistant.chat.not_found",
    "assistant.error.generic",
    "assistant.error.rate",
    "assistant.error.gone",
    "assistant.error.unavailable",
    "assistant.banner.age",
    "assistant.banner.last_visit",
    "assistant.banner.no_visit",
    "assistant.snapshot.title",
    "assistant.snapshot.conditions",
    "assistant.snapshot.medicines",
    "assistant.snapshot.allergies",
    "assistant.snapshot.none",
    "assistant.since.title",
    "assistant.since.kind_lab",
    "assistant.since.kind_prescription",
    "assistant.since.empty",
    "assistant.since.unknown",
    "assistant.gaps.title",
    "assistant.gaps.overdue",
    "assistant.gaps.ok",
    "assistant.gaps.empty",
    "assistant.gaps.unknown",
    "assistant.gaps.note",
    "assistant.questions.title",
    "assistant.questions.note",
    "assistant.tag.rules",
    "assistant.tag.partial",
    "assistant.chat.followups_label",
    "assistant.tool.generic",
    "assistant.chat.phase_asking",
    "assistant.chat.phase_rules",
    "assistant.tool.get_labs",
    "assistant.tool.get_medications",
    "assistant.tool.get_allergies",
    "assistant.tool.get_conditions",
    "assistant.tool.get_visits",
    "assistant.tool.get_basics",
    "assistant.tool.get_prescriptions",
    "assistant.tool.get_timeline",
    "assistant.tool.get_lab_series",
    "assistant.tool.get_care_gaps",
    "assistant.tool.get_findings",
    "assistant.tool.get_questions_to_ask",
    "assistant.tool.date_math",
    "assistant.tool.check_allergy_conflict",
    "assistant.tool.check_interactions",
    "assistant.tool.search_documents",
    "assistant.tool.search_faq",
    "gender.female",
    "gender.male",
    "gender.other",
)


def _parse_id(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _client_config(loc: str, patient_id: uuid.UUID) -> dict[str, Any]:
    return {
        "patientId": str(patient_id),
        "locale": loc,
        # "assistant.step.retrieve" reaches the script as `step_retrieve`.
        "strings": {
            key.removeprefix("assistant.").replace(".", "_"): translate(key, loc)
            for key in _CLIENT_KEYS
        },
        # The patient is the one in this page's address; the script never names another.
        "api": {
            "summary": f"/api/v1/doctor/patients/{patient_id}/assistant/summary",
            "chat": f"/api/v1/doctor/patients/{patient_id}/assistant/chat",
            "chatStream": f"/api/v1/doctor/patients/{patient_id}/assistant/chat/stream",
        },
    }


@router.get("/{locale}/doctor/assistant", response_class=HTMLResponse)
async def assistant_index(
    request: Request, locale: str, session: SessionDep, actor: OptionalActorDep
) -> Response:
    if (redirect := _doctor_page_guard(request, locale, actor)) is not None:
        return redirect
    assert actor is not None
    loc = normalise_locale(locale)
    try:
        # The same live-checked list as the dashboard: who may be seen is decided there.
        granted = await consent_service.list_patients_for_doctor(session, actor)
    except NotFound:
        return _render_lookup(
            request, loc, status_code=404, error=translate("lookup.not_found", loc)
        )
    rows = build_rows(granted, locale=loc, today=dbtypes.today_pk())
    patients = [
        {"name": row.name, "age": row.age, "gender": row.gender, "href": f"{row.href}/assistant"}
        for row in rows
    ]
    return _render(
        request,
        "doctor/assistant_index.html",
        loc,
        crumb=translate("auth.role.doctor", loc),
        page_title=translate("assistant.title", loc),
        nav_items=_doctor_nav(loc, current="assistant"),
        path_suffix="/doctor/assistant",
        patients=patients,
    )


@router.get("/{locale}/doctor/patient/{patient_id}/assistant", response_class=HTMLResponse)
async def assistant_page(
    request: Request, locale: str, patient_id: str, session: SessionDep, actor: OptionalActorDep
) -> Response:
    if (redirect := _doctor_page_guard(request, locale, actor)) is not None:
        return redirect
    assert actor is not None
    loc = normalise_locale(locale)
    parsed = _parse_id(patient_id)
    try:
        if parsed is None:
            raise NotFound()
        # The live grant, re-checked on every view (BL-07). Any refusal is the same page.
        patient = await consent_service.patient_for_doctor(session, actor, parsed)
    except NotFound:  # includes ConsentDenied
        return _render_lookup(
            request, loc, status_code=404, error=translate("lookup.not_found", loc)
        )
    return _render(
        request,
        "doctor/assistant.html",
        loc,
        crumb=translate("auth.role.doctor", loc),
        page_title=translate("assistant.title", loc),
        nav_items=_doctor_nav(loc, current="assistant"),
        path_suffix=f"/doctor/patient/{parsed}/assistant",
        patient_id=parsed,
        patient_name=patient.full_name,
        record_href=f"/{loc}/doctor/patient/{parsed}",
        config=_client_config(loc, parsed),
    )
