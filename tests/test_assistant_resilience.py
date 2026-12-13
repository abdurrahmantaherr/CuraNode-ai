"""Doctor Assistant v2, task 5 (integration): no dead ends, still correct.

An answer is retried (at most twice, with the specific problems), then kept claim by claim (confirmed
sentences stay, a failing one is marked or removed), then written in code from the tool results. The
doctor is never left with nothing when the AI is down or wrong; a wrong value is never shown as fact;
the fixed warning is only the last resort. Switched off is still a 503 that reads nothing.
"""

from __future__ import annotations

import json
from datetime import date

import pytest
from app.assistant import knowledge as kb
from app.db.models import Allergy, AuditLog, Doctor, Patient, PatientMedication, Profile
from app.db.types import uuid7
from app.i18n.catalogue import translate
from app.settings import settings
from sqlalchemy import select

from tests.test_assistant_chat import Scripted, asks, call, says, use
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


def url(pid) -> str:
    return f"/api/v1/doctor/patients/{pid}/assistant/chat"


@pytest.fixture
async def doctor(db, clinic) -> Doctor:
    return await create_doctor(db, clinic, await create_admin(db, clinic))


@pytest.fixture
async def patient(db) -> Patient:
    return await create_patient(db)


async def seed(db, patient, doctor):
    db.add(Allergy(id=uuid7(), patient_id=patient.id, substance="Penicillin", severity="severe"))
    db.add(
        PatientMedication(id=uuid7(), patient_id=patient.id, name="Metformin", strength="500 mg")
    )
    await db.commit()
    for when, row in ((date(2026, 5, 10), {**HBA1C, "result": "6.6"}), (date(2026, 9, 10), HBA1C)):
        await add_document(
            db,
            patient,
            doc_type="lab",
            uploaded_by=patient.user_id,
            rows=(row,),
            document_date=when,
        )
    await grant(db, patient, grantee_type="doctor", grantee_id=doctor.id, sections=ALL)


def labs_model(text):
    return Scripted([asks(call("get_labs", test_name="HbA1c")), says(text)])


def attempts(monkeypatch, *models):
    """The first call sees models[0], each retry the next one."""
    it = iter([[m] for m in models])
    monkeypatch.setattr("app.assistant.llm.default_backends", lambda: next(it))


async def audits(db):
    rows = await db.execute(select(AuditLog).execution_options(populate_existing=True))
    return [r for r in rows.scalars().all() if r.action == "assistant.chat"]


async def ask(client, patient, text="Latest HbA1c?"):
    return await client.post(url(patient.id), json={"message": text})


# ── a good answer is untouched ───────────────────────────────────────────
async def test_a_confirmed_answer_needs_no_retry_and_is_verified(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    attempts(monkeypatch, labs_model("HbA1c is 7.2 % on 2026-09-10."))
    await login(client, "dr@x.com")
    body = (await ask(client, patient)).json()
    assert body["verified"] is True and body["answered_by"] == "ai" and body["unconfirmed"] == 0
    assert body["answer"] == "HbA1c is 7.2 % on 2026-09-10." and body["note"] == ""
    detail = json.loads((await audits(db))[0].detail)
    assert detail["regenerations"] == 0 and detail["answered_by"] == "ai"


# ── retry, at most twice ─────────────────────────────────────────────────
async def test_a_bad_answer_is_retried_and_the_second_retry_can_win(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    attempts(
        monkeypatch,
        labs_model("HbA1c is 9.1 %."),
        labs_model("HbA1c is 8.8 %."),
        labs_model("HbA1c is 7.2 %."),
    )
    await login(client, "dr@x.com")
    body = (await ask(client, patient)).json()
    assert (
        body["answer"] == "HbA1c is 7.2 %."
        and body["verified"] is True
        and body["answered_by"] == "ai"
    )
    detail = json.loads((await audits(db))[0].detail)
    assert detail["regenerations"] == 2 and detail["regenerated"] is True


async def test_the_retry_budget_is_a_setting(client, db, doctor, patient, monkeypatch):
    await seed(db, patient, doctor)
    monkeypatch.setattr(settings, "assistant_regenerations", 0)
    attempts(monkeypatch, labs_model("HbA1c is 9.1 %."), labs_model("HbA1c is 7.2 %."))
    await login(client, "dr@x.com")
    body = (await ask(client, patient)).json()
    assert "9.1" not in body["answer"]  # never retried, never shown
    assert json.loads((await audits(db))[0].detail)["regenerations"] == 0


# ── claim level ──────────────────────────────────────────────────────────
async def test_the_confirmed_part_stays_and_the_unsupported_value_is_marked(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    same = "HbA1c is 7.2 % on 2026-09-10. In May it was 9.1 %."
    attempts(monkeypatch, labs_model(same), labs_model(same), labs_model(same))
    await login(client, "dr@x.com")
    body = (await ask(client, patient)).json()
    assert body["answer"].startswith("HbA1c is 7.2 % on 2026-09-10.")
    assert translate("assistant.chat.unconfirmed_value", "en", value="9.1") in body["answer"]
    assert "In May it was" not in body["answer"]  # the unsupported claim itself is not repeated
    assert body["verified"] is False and body["unconfirmed"] == 1 and body["answered_by"] == "ai"
    assert body["note"] == translate("assistant.chat.note_partial", "en")
    assert {s["label"] for s in body["sources"]} == {"Lab reports"}


async def test_a_rule_breaking_claim_is_removed_without_repeating_it(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    text = "HbA1c is 7.2 %. There are no known interactions. You should increase the dose."
    attempts(monkeypatch, labs_model(text), labs_model(text), labs_model(text))
    await login(client, "dr@x.com")
    body = (await ask(client, patient)).json()
    assert body["answer"].startswith("HbA1c is 7.2 %.") and body["unconfirmed"] == 2
    for phrase in ("no known interactions", "increase the dose"):
        assert phrase not in body["answer"].casefold()
    assert body["answer"].count(translate("assistant.chat.removed_rule", "en")) == 2


# ── nothing confirmed: written in code ───────────────────────────────────
async def test_when_nothing_in_the_answer_is_confirmed_the_record_answers_in_code(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    attempts(
        monkeypatch,
        labs_model("HbA1c is 9.1 %."),
        labs_model("HbA1c is 9.1 %."),
        labs_model("HbA1c is 9.1 %."),
    )
    await login(client, "dr@x.com")
    body = (await ask(client, patient)).json()
    assert body["answered_by"] == "rules" and body["verified"] is True and body["unconfirmed"] == 0
    assert (
        "7.2" in body["answer"] and "9.1" not in body["answer"] and "2026-09-10" in body["answer"]
    )
    assert body["note"] == translate("assistant.chat.note_rules_unconfirmed", "en")
    assert [s["label"] for s in body["sources"]] == ["Lab reports"] and body["followups"]
    detail = json.loads((await audits(db))[0].detail)
    assert detail["answered_by"] == "rules" and detail["intent"] == "labs_latest"
    assert detail["model_verified"] is False and detail["answered"] is True


async def test_an_answer_with_no_tool_behind_it_is_replaced_by_the_records_answer(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    attempts(monkeypatch, *[Scripted([says("She has diabetes.")]) for _ in range(3)])
    await login(client, "dr@x.com")
    body = (await ask(client, patient, "What conditions does she have?")).json()
    assert body["answered_by"] == "rules" and "diabetes" not in body["answer"].casefold().replace(
        "no conditions", ""
    )
    assert "No conditions or diagnoses are on file." in body["answer"]


# ── the AI is down ───────────────────────────────────────────────────────
async def test_with_no_model_at_all_the_doctor_still_gets_the_answer(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    use(monkeypatch)  # no provider answers
    await login(client, "dr@x.com")
    r = await ask(client, patient, "Any allergies?")
    assert r.status_code == 200
    body = r.json()
    assert (
        body["answered_by"] == "rules"
        and "Penicillin" in body["answer"]
        and body["verified"] is True
    )
    assert body["note"] == translate("assistant.chat.note_rules_outage", "en")
    detail = json.loads((await audits(db))[0].detail)
    assert detail["answered"] is False and detail["answered_by"] == "rules"
    assert (
        "Penicillin" not in (await audits(db))[0].detail
    )  # still no clinical text in the audit row


async def test_the_interaction_check_in_code_uses_the_fixed_wording(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    use(monkeypatch)
    await login(client, "dr@x.com")
    body = (await ask(client, patient, "Any drug interactions?")).json()
    assert kb.INTERACTION_NONE_NOTE in body["answer"]
    assert not any(p in body["answer"].casefold() for p in kb.FORBIDDEN_PHRASES)


async def test_the_note_and_markers_follow_the_doctors_language(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    profile = await db.get(Profile, doctor.user_id)
    profile.preferred_locale = type(profile.preferred_locale)("ur")
    await db.commit()
    use(monkeypatch)
    await login(client, "dr@x.com")
    body = (await ask(client, patient, "Any allergies?")).json()
    assert body["note"] == translate("assistant.chat.note_rules_outage", "ur")
    assert all(
        f
        in {
            translate(k, "ur")
            for k in __import__("app.assistant.followups", fromlist=["x"]).ALL_KEYS
        }
        for f in body["followups"]
    )


async def test_the_stream_ends_with_the_rules_answer_not_an_error_line(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    use(monkeypatch)
    await login(client, "dr@x.com")
    r = await client.post(
        url(patient.id) + "/stream", json={"message": "List her current medicines"}
    )
    events = [json.loads(line) for line in r.text.splitlines() if line.strip()]
    assert events[-1]["event"] == "answer" and events[-1]["answered_by"] == "rules"
    assert "Metformin" in events[-1]["answer"] and all(e["event"] != "error" for e in events)
    assert [e["name"] for e in events if e["event"] == "tool"] == ["get_medications"]
    phases = [e["name"] for e in events if e["event"] == "phase"]
    assert phases == ["asking", "rules"]  # the page can say it is falling back to the record


# ── what stays closed ────────────────────────────────────────────────────
async def test_switched_off_is_still_a_503_that_reads_nothing(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    monkeypatch.setattr(settings, "assistant_enabled", False)
    await login(client, "dr@x.com")
    assert (await ask(client, patient)).status_code == 503
    assert await access_rows(db) == []


async def test_a_refusal_is_still_the_identical_404_even_with_the_code_answerer(
    client, db, doctor, patient, monkeypatch
):
    stranger = await create_patient(db, "stranger@x.com")
    use(monkeypatch)
    await login(client, "dr@x.com")
    assert (await ask(client, stranger)).status_code == 404
    assert await access_rows(db) == []


async def test_the_code_answer_reads_through_the_gateway_and_is_audited(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    use(monkeypatch)
    await login(client, "dr@x.com")
    await ask(client, patient, "Any allergies?")
    assert len(await access_rows(db)) == len(ALL)
    (row,) = await audits(db)
    assert row.actor_user_id == doctor.user_id and row.subject_patient_id == patient.id


# ── notes and documents with no model: searched, not answered with unrelated data ────
async def test_with_no_model_a_notes_question_searches_the_record(
    client, db, clinic, doctor, patient, monkeypatch
):
    from datetime import UTC, datetime

    from tests.timeline_support import add_visit

    await seed(db, patient, doctor)
    await add_visit(
        db,
        patient,
        doctor,
        clinic,
        when=datetime(2026, 8, 1, 9, 0, tzinfo=UTC),
        complaint="Dizziness on standing",
    )
    use(monkeypatch)
    await login(client, "dr@x.com")
    found = (await ask(client, patient, "Any notes about dizziness?")).json()
    assert (
        found["answered_by"] == "rules"
        and "Dizziness on standing" in found["answer"]
        and "2026-08-01" in found["answer"]
    )
    assert found["not_found"] is False and "HbA1c" not in found["answer"]
    missing = (await ask(client, patient, "What did the discharge summary say?")).json()
    assert "No passage in the shared records matches that." in missing["answer"]
    assert (
        missing["not_found"] is True
        and "Penicillin" not in missing["answer"]
        and "HbA1c" not in missing["answer"]
    )
    details = [json.loads(r.detail) for r in await audits(db)]
    assert all(d["intent"] == "documents" and d["tools"] == ["search_documents"] for d in details)
