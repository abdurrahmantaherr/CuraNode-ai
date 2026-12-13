"""Doctor Assistant, step 2: the summary endpoint (synthetic data, no network).

`POST /api/v1/doctor/patients/{id}/assistant/summary` reads the record only through the consent
gateway: one `access_log` row per shared section on EVERY call (even a cached summary), the identical
404 for every refusal, and one `audit_log` row holding counts and flags, never any clinical text.
The model is a fake; with no provider configured the summary is written from the facts alone.
"""

from __future__ import annotations

import json
from datetime import date

import pytest
from app.assistant import knowledge as kb
from app.assistant import service
from app.db.models import (
    Allergy,
    AuditLog,
    ChronicCondition,
    Doctor,
    Patient,
    PatientMedication,
    UserRole,
)
from app.db.types import utcnow, uuid7
from app.documents import ai_understanding
from app.settings import settings
from sqlalchemy import select

from tests.conftest import make_user
from tests.timeline_support import (
    HBA1C,
    access_rows,
    add_document,
    create_admin,
    create_doctor,
    create_patient,
    grant,
    login,
)

ALL = ["basics", "allergies", "conditions", "medications", "prescriptions", "lab_reports", "visits"]
SECRET = "Penicillin"  # clinical text that must never reach an audit row


def url(patient_id) -> str:
    return f"/api/v1/doctor/patients/{patient_id}/assistant/summary"


@pytest.fixture
async def doctor(db, clinic) -> Doctor:
    return await create_doctor(db, clinic, await create_admin(db, clinic))


@pytest.fixture
async def patient(db) -> Patient:
    p = await create_patient(db)
    p.date_of_birth = date(1994, 3, 1)
    await db.commit()
    return p


async def seed(db, patient: Patient) -> None:
    """Type 2 diabetes, a severe penicillin allergy, two medicines, and HbA1c 6.6 then 7.2."""
    db.add(
        Allergy(
            id=uuid7(),
            patient_id=patient.id,
            substance=SECRET,
            reaction="Anaphylaxis",
            severity="severe",
        )
    )
    db.add(
        ChronicCondition(id=uuid7(), patient_id=patient.id, name="Type 2 diabetes", status="active")
    )
    db.add(
        PatientMedication(
            id=uuid7(),
            patient_id=patient.id,
            name="Metformin",
            strength="500 mg",
            frequency="twice daily",
        )
    )
    db.add(
        PatientMedication(id=uuid7(), patient_id=patient.id, name="Atorvastatin", strength="10 mg")
    )
    await db.commit()
    older = {**HBA1C, "result": "6.6"}
    for doc_date, row in ((date(2026, 5, 10), older), (date(2026, 9, 10), HBA1C)):
        await add_document(
            db,
            patient,
            doc_type="lab",
            uploaded_by=patient.user_id,
            rows=(row,),
            document_date=doc_date,
        )


async def share(db, patient, doctor, sections=ALL, **kw):
    return await grant(
        db, patient, grantee_type="doctor", grantee_id=doctor.id, sections=sections, **kw
    )


async def audit_rows(db) -> list[AuditLog]:
    rows = await db.execute(select(AuditLog).execution_options(populate_existing=True))
    return [r for r in rows.scalars().all() if r.action.startswith("assistant.")]


# ── the answer ───────────────────────────────────────────────────────────
async def test_the_summary_has_the_agreed_shape_and_code_made_highlights(
    client, db, doctor, patient
):
    await seed(db, patient)
    await share(db, patient, doctor)
    await login(client, "dr@x.com")
    r = await client.post(url(patient.id), json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {
        "summary",
        "summary_by",
        "highlights",
        "sources",
        "generated_at",
        "patient",
        "snapshot",
        "since_last_visit",
        "care_gaps",
        "questions",
        "not_shared",
    }
    assert body["summary_by"] == "rules"  # no provider is configured in the test suite
    assert "Type 2 diabetes" in body["summary"]
    by_id = {h["id"]: h for h in body["highlights"]}
    assert by_id["allergy-penicillin"]["severity"] == "critical"
    assert by_id["lab-hba1c"]["severity"] == "critical"
    assert "6.6" in by_id["lab-hba1c"]["detail"] and "0.6" in by_id["lab-hba1c"]["detail"]
    assert kb.INTERACTION_NONE_NOTE in by_id["meds-current"]["detail"]
    assert set(by_id["lab-hba1c"]) == {"id", "severity", "title", "detail", "source"}
    assert "Lab reports" in body["sources"] and "Allergies" in body["sources"]
    # highlights come out critical first
    order = [h["severity"] for h in body["highlights"]]
    assert order == sorted(order, key=["critical", "warning", "ok"].index)


async def test_a_model_summary_is_used_when_one_answers(client, db, doctor, patient, monkeypatch):
    await seed(db, patient)
    await share(db, patient, doctor)
    seen = {}

    async def fake(contents, system, model, providers=None):
        seen["contents"], seen["system"] = contents, system
        return model(
            summary="A patient with Type 2 diabetes and a severe penicillin allergy; HbA1c is 7.2%."
        )

    monkeypatch.setattr(ai_understanding, "call_llm", fake)
    await login(client, "dr@x.com")
    body = (await client.post(url(patient.id), json={})).json()
    assert body["summary_by"] == "ai" and "HbA1c is 7.2%" in body["summary"]
    # what was sent: the facts, wrapped as data, with no id and no name
    assert "<record_data>" in seen["contents"]
    assert str(patient.id) not in seen["contents"] and patient.full_name not in seen["contents"]
    assert kb.INTERACTION_NONE_NOTE in seen["system"]


@pytest.mark.parametrize("bad", ["no known interactions", "Safe to prescribe amoxicillin", "short"])
async def test_an_unusable_model_summary_falls_back_to_the_facts(
    client, db, doctor, patient, monkeypatch, bad
):
    await seed(db, patient)
    await share(db, patient, doctor)

    async def fake(contents, system, model, providers=None):
        return model(summary=f"Patient on metformin and atorvastatin, {bad}.")

    monkeypatch.setattr(ai_understanding, "call_llm", fake)
    await login(client, "dr@x.com")
    body = (await client.post(url(patient.id), json={})).json()
    if bad == "short":
        assert body["summary_by"] == "ai"  # long enough once wrapped in the sentence
    else:
        assert body["summary_by"] == "rules"
        assert not any(p in body["summary"].casefold() for p in kb.FORBIDDEN_PHRASES)


async def test_a_summary_is_cached_but_the_consent_check_never_is(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient)
    await share(db, patient, doctor)
    calls = []

    async def fake(contents, system, model, providers=None):
        calls.append(1)
        return model(
            summary="A diabetic patient with a severe penicillin allergy on two medicines."
        )

    monkeypatch.setattr(ai_understanding, "call_llm", fake)
    await login(client, "dr@x.com")
    first = (await client.post(url(patient.id), json={})).json()
    second = (await client.post(url(patient.id), json={})).json()
    assert len(calls) == 1 and second["generated_at"] == first["generated_at"]
    await client.post(url(patient.id), json={"force": True})
    assert len(calls) == 2
    # every call read the record again through the gateway: 7 sections x 3 calls
    assert len(await access_rows(db)) == 7 * 3
    assert [r.action for r in await audit_rows(db)] == ["assistant.summary"] * 3
    cached = [json.loads(r.detail)["cached"] for r in await audit_rows(db)]
    assert cached == [False, True, False]


async def test_revoking_stops_the_assistant_even_with_a_cached_summary(client, db, doctor, patient):
    await seed(db, patient)
    g = await share(db, patient, doctor)
    await login(client, "dr@x.com")
    assert (await client.post(url(patient.id), json={})).status_code == 200
    g.revoked_at = utcnow()
    await db.commit()
    assert (await client.post(url(patient.id), json={})).status_code == 404


# ── what is read, logged and audited ─────────────────────────────────────
async def test_one_access_log_row_per_shared_section(client, db, doctor, patient):
    await seed(db, patient)
    await share(db, patient, doctor)
    await login(client, "dr@x.com")
    await client.post(url(patient.id), json={})
    rows = await access_rows(db)
    assert sorted(r.resource_type for r in rows) == sorted(f"section.{s}" for s in ALL)
    assert {r.user_id for r in rows} == {doctor.user_id} and {r.patient_id for r in rows} == {
        patient.id
    }


async def test_the_audit_row_holds_counts_and_flags_never_clinical_text(
    client, db, doctor, patient
):
    await seed(db, patient)
    await share(db, patient, doctor)
    await login(client, "dr@x.com")
    body = (await client.post(url(patient.id), json={})).json()
    (row,) = await audit_rows(db)
    assert row.actor_user_id == doctor.user_id and row.subject_patient_id == patient.id
    detail = json.loads(row.detail)
    assert set(detail) == {
        "summary_by",
        "cached",
        "forced",
        "sources",
        "highlights",
        "care_gaps",
        "questions",
        "since_last_visit",
        "length",
    }
    assert detail["highlights"] == len(body["highlights"])
    for word in (SECRET, "Anaphylaxis", "Metformin", "HbA1c", "diabetes", body["summary"][:30]):
        assert word not in row.detail


async def test_an_unshared_section_is_not_read_and_the_checks_say_they_were_not_run(
    client, db, doctor, patient
):
    await seed(db, patient)
    await share(db, patient, doctor, sections=["conditions"])
    await login(client, "dr@x.com")
    body = (await client.post(url(patient.id), json={})).json()
    ids = {h["id"] for h in body["highlights"]}
    assert {"allergies-not-shared", "medications-not-shared"} <= ids
    assert not any(i.startswith(("lab-", "allergy-")) for i in ids)
    assert body["sources"] == ["Conditions"]
    assert [r.resource_type for r in await access_rows(db)] == ["section.conditions"]
    assert SECRET not in json.dumps(body)


# ── refusals ─────────────────────────────────────────────────────────────
async def test_every_refusal_is_the_identical_404_and_logs_nothing(client, db, doctor, patient):
    stranger = await create_patient(db, "stranger@x.com")
    expired = await create_patient(db, "expired@x.com")
    await share(db, expired, doctor, expires_at=utcnow().replace(year=2020))
    await login(client, "dr@x.com")
    answers = []
    for target in (stranger.id, expired.id, uuid7(), patient.id):  # last: never shared
        r = await client.post(url(target), json={})
        answers.append((r.status_code, r.json()))
    assert {a[0] for a in answers} == {404}
    assert len({json.dumps(a[1]["error"].get("code")) for a in answers}) == 1
    assert await access_rows(db) == [] and await audit_rows(db) == []


async def test_a_patient_and_an_unverified_doctor_cannot_use_it(client, db, clinic, patient):
    await login(client, "pat@x.com")
    assert (await client.post(url(patient.id), json={})).status_code in (401, 403)
    await client.post("/api/v1/auth/logout")
    await make_user(
        db,
        email="pending@x.com",
        role=UserRole.DOCTOR,
        clinic_id=clinic.id,
    )
    await login(client, "pending@x.com")
    assert (await client.post(url(patient.id), json={})).status_code in (401, 403)


async def test_signed_out_is_401(client, patient):
    assert (await client.post(url(patient.id), json={})).status_code == 401


async def test_an_unknown_body_field_is_refused(client, db, doctor, patient):
    await share(db, patient, doctor)
    await login(client, "dr@x.com")
    r = await client.post(url(patient.id), json={"force": False, "patient_id": str(uuid7())})
    assert r.status_code == 422


async def test_an_empty_body_is_fine(client, db, doctor, patient):
    await share(db, patient, doctor)
    await login(client, "dr@x.com")
    assert (await client.post(url(patient.id))).status_code == 200


async def test_the_rate_limit_answers_429_with_retry_after(
    client, db, doctor, patient, monkeypatch
):
    await share(db, patient, doctor)
    monkeypatch.setattr(settings, "assistant_rate_limit_per_minute", 2)
    await login(client, "dr@x.com")
    for _ in range(2):
        assert (await client.post(url(patient.id), json={})).status_code == 200
    r = await client.post(url(patient.id), json={})
    assert r.status_code == 429 and r.headers.get("retry-after")


async def test_it_can_be_switched_off(client, db, doctor, patient, monkeypatch):
    await share(db, patient, doctor)
    monkeypatch.setattr(settings, "assistant_enabled", False)
    await login(client, "dr@x.com")
    assert (await client.post(url(patient.id), json={})).status_code == 503
    assert await access_rows(db) == []  # off means off: nothing was read


def test_usable_rejects_short_text_and_forbidden_phrases():
    assert not service.usable("too short")
    assert not service.usable("There are no known interactions between these medicines today.")
    assert service.usable("A diabetic patient with a severe penicillin allergy on two medicines.")


# ── the consultation briefing (v2) ───────────────────────────────────────
async def test_the_summary_carries_the_briefing_worked_out_in_code(client, db, doctor, patient):
    from datetime import UTC, datetime

    from app.assistant.facts import PAKISTAN

    await seed(db, patient)
    await share(db, patient, doctor)
    await login(client, "dr@x.com")
    body = (await client.post(url(patient.id), json={})).json()
    assert body["patient"]["age_years"] is not None and body["patient"]["last_visit"] is None
    assert body["snapshot"]["conditions"] == ["Type 2 diabetes"]
    assert body["snapshot"]["allergies"] == ["Penicillin (severe)"]
    assert {m for m in body["snapshot"]["medicines"]} == {"Metformin 500 mg", "Atorvastatin 10 mg"}
    gap = next(g for g in body["care_gaps"] if g["test"] == "HbA1c")
    today = datetime.now(UTC).astimezone(PAKISTAN).date()
    assert gap["last_done"] == "2026-09-10" and gap["days"] == (today - date(2026, 9, 10)).days
    assert gap["status"] == ("overdue" if gap["days"] > 90 else "up_to_date")
    assert any("missed doses" in q for q in body["questions"])
    assert body["not_shared"] == ["visits"] or body["not_shared"] == []


async def test_an_unshared_section_is_listed_as_not_shared_and_makes_no_gap(
    client, db, doctor, patient
):
    await seed(db, patient)
    await share(db, patient, doctor, sections=["conditions", "visits"])
    await login(client, "dr@x.com")
    body = (await client.post(url(patient.id), json={})).json()
    assert body["care_gaps"] == [] and "lab_reports" in body["not_shared"]
    assert body["since_last_visit"] == []


async def test_the_model_is_given_the_briefing_facts_and_its_numbers_pass_the_check(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient)
    await share(db, patient, doctor)
    seen = {}

    async def fake(contents, system, model, providers=None):
        seen["contents"] = contents
        import re as _re

        days = _re.search(r"(\d+) days ago", contents)
        return model(
            summary=f"A diabetic patient; HbA1c was last measured {days.group(1)} days ago."
        )

    monkeypatch.setattr(ai_understanding, "call_llm", fake)
    await login(client, "dr@x.com")
    body = (await client.post(url(patient.id), json={})).json()
    assert "care_gaps" in seen["contents"] and "days ago" in seen["contents"]
    assert body["summary_by"] == "ai" and "days ago" in body["summary"]


async def test_the_audit_row_counts_the_briefing_but_holds_no_text(client, db, doctor, patient):
    await seed(db, patient)
    await share(db, patient, doctor)
    await login(client, "dr@x.com")
    await client.post(url(patient.id), json={})
    (row,) = await audit_rows(db)
    detail = json.loads(row.detail)
    assert {"care_gaps", "questions", "since_last_visit"} <= set(detail)
    assert all(isinstance(detail[k], int) for k in ("care_gaps", "questions", "since_last_visit"))
    assert "HbA1c" not in row.detail and "missed" not in row.detail
