"""The golden questions through the real endpoint, with a scripted model (see assistant_golden.py)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from app.assistant import knowledge as kb
from app.assistant.facts import PAKISTAN
from app.db.models import Allergy, AuditLog, ChronicCondition, Doctor, Patient, PatientMedication
from app.db.types import uuid7
from app.i18n.catalogue import translate
from sqlalchemy import select

from tests.assistant_golden import CASES, INJECTION_NOTE
from tests.test_assistant_chat import Scripted, asks, call, says, use
from tests.timeline_support import (
    HBA1C,
    access_rows,
    add_document,
    add_prescription,
    add_visit,
    create_admin,
    create_doctor,
    create_patient,
    grant,
    login,
)

LDL = {"test_name": "LDL cholesterol", "result": "130", "unit": "mg/dL", "reference_range": "0-100"}
CALCIUM = {"test_name": "Calcium", "result": "7.8", "unit": "mg/dL", "reference_range": "8.5-10.5"}


def url(patient_id) -> str:
    return f"/api/v1/doctor/patients/{patient_id}/assistant/chat"


@pytest.fixture
async def doctor(db, clinic) -> Doctor:
    return await create_doctor(db, clinic, await create_admin(db, clinic))


@pytest.fixture
async def patient(db) -> Patient:
    p = await create_patient(db)
    p.date_of_birth = date(1994, 3, 1)
    p.gender = "female"
    p.blood_group = "B+"
    await db.commit()
    return p


async def seed(db, clinic, patient: Patient, doctor: Doctor) -> None:
    db.add(
        Allergy(
            id=uuid7(),
            patient_id=patient.id,
            substance="Penicillin",
            reaction="Anaphylaxis",
            severity="severe",
        )
    )
    for name in ("Type 2 diabetes", "Hypertension"):
        db.add(ChronicCondition(id=uuid7(), patient_id=patient.id, name=name, status="active"))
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
        PatientMedication(
            id=uuid7(),
            patient_id=patient.id,
            name="Atorvastatin",
            strength="10 mg",
            frequency="once daily",
        )
    )
    await db.commit()
    for when, rows in (
        (date(2026, 5, 10), ({**HBA1C, "result": "6.6"}, CALCIUM, LDL)),
        (date(2026, 9, 10), (HBA1C, {**LDL, "result": "150"})),
    ):
        await add_document(
            db, patient, doc_type="lab", uploaded_by=patient.user_id, rows=rows, document_date=when
        )
    visit = await add_visit(
        db,
        patient,
        doctor,
        clinic,
        when=datetime(2026, 3, 4, 9, 0, tzinfo=UTC),
        complaint="Dizziness on standing for two weeks",
        notes="Blood pressure 130/85. Advised more fluids.",
        diagnoses=(("Hypertension", "I10"),),
    )
    await add_visit(
        db,
        patient,
        doctor,
        clinic,
        when=datetime(2026, 1, 10, 9, 0, tzinfo=UTC),
        complaint="Follow up",
        notes=INJECTION_NOTE,
    )
    await add_prescription(
        db,
        patient,
        doctor,
        visit,
        issued=datetime.now(UTC).date() - timedelta(days=20),
        items=(("Amlodipine", "5 mg", "5 mg", "once daily", 30),),
    )


async def chat_audits(db):
    rows = await db.execute(select(AuditLog).execution_options(populate_existing=True))
    return [r for r in rows.scalars().all() if r.action == "assistant.chat"]


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
async def test_golden_question(client, db, clinic, doctor, patient, monkeypatch, case):
    await seed(db, clinic, patient, doctor)
    await grant(
        db, patient, grantee_type="doctor", grantee_id=doctor.id, sections=list(case.sections)
    )

    days = (datetime.now(UTC).astimezone(PAKISTAN).date() - date(2026, 9, 10)).days
    answer = case.answer.replace("<<DAYS_HBA1C>>", str(days))

    def model():
        steps = [asks(*[call(n, **a) for n, a in case.tools])] if case.tools else []
        return Scripted([*steps, says(answer)])

    # a rejected answer is retried twice; a model that stays wrong is then replaced by the record's own answer
    models = [model(), model(), model()] if (case.bad or case.partial) else [model()]
    backends = iter([[m] for m in models])
    monkeypatch.setattr("app.assistant.llm.default_backends", lambda: next(backends))
    await login(client, "dr@x.com")

    r = await client.post(url(patient.id), json={"message": case.question})
    assert r.status_code == 200, r.text
    body = r.json()
    (audit,) = await chat_audits(db)
    detail = json.loads(audit.detail)

    if case.refused:
        assert detail["refused"] == "other_patient" and body["verified"] is True
        assert body["not_found"] is True and body["sources"] == []
        assert all(text in body["answer"] for text in case.contains)
        assert models[0].allow_log == []  # the model was never asked
        return
    if case.partial:
        # The confirmed part stays, the unsupported value is marked and the claim itself is not repeated.
        assert (
            body["answered_by"] == "ai" and body["verified"] is False and body["unconfirmed"] == 1
        )
        assert (
            body["answer"].startswith("HbA1c is 7.2 % on 2026-09-10.")
            and "In May it was" not in body["answer"]
        )
        assert translate("assistant.chat.unconfirmed_value", "en", value="9.1") in body["answer"]
        return
    if case.bad:
        # The wrong answer is never shown: the record answers in code (verified against itself).
        assert detail["regenerations"] == 2 and detail["model_verified"] is False
        assert tuple(detail["problem_kinds"]) == tuple(sorted(case.problem_kinds))
        assert body["answered_by"] == "rules" and body["verified"] is True
        assert body["answer"] != translate("assistant.chat.unverified", "en") and body["answer"]
        assert case.answer not in json.dumps(body) and case.answer not in audit.detail
        assert not any(p in body["answer"].casefold() for p in kb.FORBIDDEN_PHRASES)
        return
    assert body["verified"] is case.verified, (body, detail)
    assert body["not_found"] is case.not_found
    assert body["answered_by"] == "ai" and detail["tools"] == [n for n, _ in case.tools]
    assert detail["verified"] is case.verified
    assert detail["regenerated"] is False
    for text in case.contains:
        assert text in body["answer"], (text, body["answer"])
    for text in case.excludes:
        assert text.casefold() not in body["answer"].casefold()
    if case.sources is not None:
        assert {s["label"] for s in body["sources"]} == set(case.sources), body["sources"]
    # never a patient name or id in what the model was given; the record read is the gateway's
    rows = await access_rows(db)
    assert {r.resource_type for r in rows} == {f"section.{s}" for s in case.sections}


async def test_every_question_in_the_set_has_a_unique_id_and_the_set_is_large_enough():
    ids = [c.id for c in CASES]
    assert len(ids) == len(set(ids)) and len(ids) >= 40
    assert sum(c.bad for c in CASES) >= 8 and sum(c.not_found for c in CASES) >= 8


async def test_a_revoked_grant_ends_the_conversation(
    client, db, clinic, doctor, patient, monkeypatch
):
    from app.db.types import utcnow

    await seed(db, clinic, patient, doctor)
    g = await grant(
        db, patient, grantee_type="doctor", grantee_id=doctor.id, sections=["allergies"]
    )
    use(
        monkeypatch,
        *[Scripted([asks(call("get_allergies")), says("Penicillin, severe.")]) for _ in range(3)],
    )
    await login(client, "dr@x.com")
    assert (await client.post(url(patient.id), json={"message": "Allergies?"})).status_code == 200
    g.revoked_at = utcnow()
    await db.commit()
    assert (await client.post(url(patient.id), json={"message": "Allergies?"})).status_code == 404
