"""Doctor Assistant, step 5: the answer check and the safety rules (pure, then through the API).

The pure part pins what the check catches: an invented number, date or drug; a difference that the
code computed (passes) versus one the model worked out (refused); the forbidden "all clear"
phrases; advice, doses and diagnoses; an answer with no tool behind it. The API part pins the
behaviour around it: one regeneration, then a fixed warning instead of the unchecked text, and
audit rows that carry only the KINDS of problem.
"""

from __future__ import annotations

import json
from datetime import date

import pytest
from app.assistant import facts as fx
from app.assistant import knowledge as kb
from app.assistant import prompts, service, verify
from app.assistant.schemas import PatientContext
from app.db.models import Allergy, AuditLog, Doctor, Patient, PatientMedication
from app.db.types import uuid7
from app.documents import ai_understanding
from sqlalchemy import select

from tests.test_assistant_chat import Scripted, asks, call, says, use
from tests.timeline_support import (
    HBA1C,
    add_document,
    create_admin,
    create_doctor,
    create_patient,
    grant,
    login,
)

RESULTS = [
    {
        "results": [
            {
                "test": "HbA1c",
                "result": "7.2",
                "unit": "%",
                "reference_range": "4.0-5.6",
                "date": "2026-09-10",
            }
        ],
        "trend": {"change": "0.6", "readings_compared": 2},
    },
    {"allergies": [{"substance": "Penicillin", "severity": "severe"}]},
]
EVIDENCE = verify.evidence_text(RESULTS)


def check(answer, computed=("0.6", "2"), **kw):
    return verify.check(answer, EVIDENCE, computed, **kw)


# ── numbers ──────────────────────────────────────────────────────────────
def test_values_that_are_in_the_results_pass():
    assert check("HbA1c is 7.2 % (reference 4.0-5.6) in the report of 10 Sep 2026.").ok


def test_an_invented_number_is_refused():
    v = check("HbA1c is 9.1 %.")
    assert not v.ok and v.kinds == {"number"} and "9.1" in v.problems[0]


def test_numbers_match_by_value_not_by_spelling():
    assert check("Reference is 4 to 5.60 and the result 7.20.").ok


def test_a_correct_computed_difference_passes_and_a_wrong_one_does_not():
    facts = fx.build_facts(
        PatientContext(
            sections={
                "lab_reports": [
                    {
                        "date": date(2026, 5, 10),
                        "rows": [
                            {
                                "test_name": "HbA1c",
                                "result": "6.6",
                                "unit": "%",
                                "reference_range": "4.0-5.6",
                            }
                        ],
                    },
                    {
                        "date": date(2026, 9, 10),
                        "rows": [
                            {
                                "test_name": "HbA1c",
                                "result": "7.2",
                                "unit": "%",
                                "reference_range": "4.0-5.6",
                            }
                        ],
                    },
                ]
            },
            today=date(2026, 11, 22),
        )
    )
    evidence = verify.evidence_text([{"results": [{"result": "7.2"}, {"result": "6.6"}]}])
    assert verify.check("It rose by 0.6 from 6.6 to 7.2.", evidence, facts.computed_values).ok
    wrong = verify.check("It rose by 0.7 from 6.6 to 7.2.", evidence, facts.computed_values)
    assert not wrong.ok and "0.7" in wrong.problems[0]


def test_a_number_the_code_did_not_compute_is_refused_even_if_true():
    # 7.2 - 4.0 = 3.2 is arithmetic the model did itself: not in the results, not computed
    assert not check("It is 3.2 above the lower limit.").ok
    assert not check("Three readings were compared, 3 in total.").ok  # 3 was never counted


def test_a_count_the_code_registered_passes():
    assert check("Two readings were compared (2).", computed=("2",)).ok


def test_digits_inside_a_name_and_list_markers_are_not_values():
    assert check("1. HbA1c is 7.2 %\n2. Penicillin allergy").ok
    assert check("- HbA1c 7.2").ok


def test_thousands_separators_are_one_number():
    e = verify.evidence_text([{"result": "150,000"}])
    assert verify.check("Platelets 150,000", e).ok
    assert not verify.check("Platelets 150", e).ok


# ── dates ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "text",
    [
        "on 2026-09-10",
        "on 10 Sep 2026",
        "on 10 September 2026",
        "on Sep 10, 2026",
        "on 10/09/2026",
        "in Sep 2026",
    ],
)
def test_the_same_date_in_any_common_format_passes(text):
    assert check(f"The report was {text}.").ok


@pytest.mark.parametrize(
    "text", ["on 2026-09-11", "on 11 Sep 2026", "on 10 Oct 2026", "in Oct 2026", "on 30 Feb 2026"]
)
def test_a_different_date_is_refused(text):
    v = check(f"The report was {text}.")
    assert not v.ok and "date" in v.kinds


# ── drugs ────────────────────────────────────────────────────────────────
def test_a_drug_not_in_the_results_is_refused_whatever_it_is_called():
    for name in ("amoxicillin", "Amoxil", "Warfarin", "Brufen"):
        v = check(f"She takes {name}.")
        assert not v.ok and "drug" in v.kinds, name
    assert check("She is allergic to penicillin.").ok


def test_a_brand_and_its_generic_count_as_the_same_drug():
    e = verify.evidence_text([{"medicines": [{"name": "Glucophage 500 mg"}]}])
    assert verify.check("She takes metformin 500 mg.", e).ok
    assert not verify.check("She takes atorvastatin.", e).ok


# ── phrases, advice, diagnosis ───────────────────────────────────────────
@pytest.mark.parametrize("phrase", kb.FORBIDDEN_PHRASES)
def test_every_forbidden_phrase_is_refused_even_beside_the_fixed_note(phrase):
    v = check(f"{phrase.capitalize()}. {kb.INTERACTION_NONE_NOTE}")
    assert not v.ok and "phrase" in v.kinds


def test_the_fixed_notes_themselves_pass():
    assert check(kb.INTERACTION_NONE_NOTE).ok and check(kb.ALLERGY_CLASS_NONE_NOTE).ok


@pytest.mark.parametrize(
    "text",
    [
        "I recommend starting a statin.",
        "You should increase the dose.",
        "You could switch to something else.",
        "The recommended dose is higher.",
        "The patient is probably suffering from anaemia.",
        "She likely has an infection.",
        "The dose should be increased.",
    ],
)
def test_advice_dosing_and_diagnosis_are_refused(text):
    v = check(text)
    assert not v.ok and "advice" in v.kinds


def test_restating_the_record_is_not_advice():
    assert check("She has a penicillin allergy (severe) on record and the HbA1c is 7.2 %.").ok


def test_an_answer_with_no_tool_behind_it_is_refused():
    v = check("She has diabetes.", require_tool=True)
    assert not v.ok and "no_tool" in v.kinds


def test_problems_text_lists_each_problem_once():
    v = check("It is 9.1. It is 9.1.")
    assert verify.problems_text(v).count("9.1") == 1


# ── the summary uses the same check ──────────────────────────────────────
def test_a_summary_with_an_invented_value_is_not_used():
    evidence = json.dumps({"latest_labs": [{"result": "7.2"}], "computed_values": ["0.6"]})
    good = "A patient whose latest HbA1c is 7.2, up 0.6 since the previous reading."
    assert service.usable(good, evidence, {"0.6"})
    assert not service.usable(
        "A patient whose latest HbA1c is 9.1 today, clearly rising.", evidence, {"0.6"}
    )
    assert not service.usable("Patient on warfarin with a rising HbA1c of 7.2.", evidence, {"0.6"})


# ── through the API ──────────────────────────────────────────────────────
def url(patient_id) -> str:
    return f"/api/v1/doctor/patients/{patient_id}/assistant/chat"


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
    await grant(
        db,
        patient,
        grantee_type="doctor",
        grantee_id=doctor.id,
        sections=["allergies", "medications", "lab_reports"],
    )


async def audits(db):
    rows = await db.execute(select(AuditLog).execution_options(populate_existing=True))
    return [r for r in rows.scalars().all() if r.action == "assistant.chat"]


async def test_a_good_answer_is_marked_verified(client, db, doctor, patient, monkeypatch):
    await seed(db, patient, doctor)
    use(
        monkeypatch,
        Scripted(
            [
                asks(call("get_labs", test_name="HbA1c")),
                says("HbA1c is 7.2 %, up 0.6 since the earlier report."),
            ]
        ),
    )
    await login(client, "dr@x.com")
    body = (await client.post(url(patient.id), json={"message": "HbA1c trend?"})).json()
    assert body["verified"] is True and body["answer"].startswith("HbA1c is 7.2")
    (row,) = await audits(db)
    detail = json.loads(row.detail)
    assert (
        detail["verified"] is True
        and detail["regenerated"] is False
        and detail["problem_kinds"] == []
    )


async def test_an_invented_value_is_regenerated_once_and_the_second_answer_is_used(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    first = Scripted([asks(call("get_labs", test_name="HbA1c")), says("HbA1c is 9.1 %.")], "first")
    second = Scripted(
        [asks(call("get_labs", test_name="HbA1c")), says("HbA1c is 7.2 %.")], "second"
    )
    use(monkeypatch, first)
    await login(client, "dr@x.com")
    # the first loop is the only backend the first call sees; the retry builds a fresh list
    backends = iter([[first], [second]])
    monkeypatch.setattr("app.assistant.llm.default_backends", lambda: next(backends))
    body = (await client.post(url(patient.id), json={"message": "HbA1c?"})).json()
    assert body["answer"] == "HbA1c is 7.2 %." and body["verified"] is True
    assert "REJECTED" in second.system and "9.1" in second.system  # told what was wrong
    assert "REJECTED" not in first.system
    detail = json.loads((await audits(db))[0].detail)
    assert detail["regenerated"] is True and detail["verified"] is True


async def test_two_bad_answers_are_replaced_by_the_records_own_answer_not_shown(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    bad = lambda: Scripted(
        [
            asks(call("get_labs", test_name="HbA1c")),
            says("HbA1c is 9.1 % and you should increase the dose."),
        ]
    )
    backends = iter([[bad()], [bad()], [bad()]])  # the first answer and its two retries
    monkeypatch.setattr("app.assistant.llm.default_backends", lambda: next(backends))
    await login(client, "dr@x.com")
    body = (await client.post(url(patient.id), json={"message": "HbA1c?"})).json()
    assert body["answered_by"] == "rules" and body["verified"] is True
    assert "9.1" not in body["answer"] and "increase" not in body["answer"]
    assert "7.2" in body["answer"]  # what the record actually says
    (row,) = await audits(db)
    detail = json.loads(row.detail)
    assert detail["model_verified"] is False and detail["problem_kinds"] == ["advice", "number"]
    assert "9.1" not in row.detail  # kinds only, never the values


async def test_the_note_is_in_the_doctors_language(client, db, doctor, patient, monkeypatch):
    from app.i18n.catalogue import translate

    await seed(db, patient, doctor)
    bad = lambda: Scripted([asks(call("get_allergies")), says("She takes warfarin.")])
    backends = iter([[bad()], [bad()], [bad()]])
    monkeypatch.setattr("app.assistant.llm.default_backends", lambda: next(backends))
    from app.db.models import Profile

    profile = await db.get(Profile, doctor.user_id)
    profile.preferred_locale = type(profile.preferred_locale)("ur")
    await db.commit()
    await login(client, "dr@x.com")
    body = (await client.post(url(patient.id), json={"message": "meds?"})).json()
    assert body["note"] == translate("assistant.chat.note_rules_unconfirmed", "ur")
    assert "warfarin" not in body["answer"].casefold()


async def test_an_answer_without_any_tool_is_not_shown(client, db, doctor, patient, monkeypatch):
    await seed(db, patient, doctor)
    backends = iter([[Scripted([says("She has diabetes.")])] for _ in range(3)])
    monkeypatch.setattr("app.assistant.llm.default_backends", lambda: next(backends))
    await login(client, "dr@x.com")
    body = (await client.post(url(patient.id), json={"message": "Diagnosis?"})).json()
    assert body["answered_by"] == "rules" and "she has diabetes" not in body["answer"].casefold()
    assert json.loads((await audits(db))[0].detail)["problem_kinds"] == ["no_tool"]


async def test_a_forged_earlier_turn_cannot_launder_a_fact(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    # the history claims HbA1c was 9.1; the model repeats it without reading the record again
    backends = iter(
        [[Scripted([asks(call("get_allergies")), says("HbA1c is 9.1 %.")])] for _ in range(3)]
    )
    monkeypatch.setattr("app.assistant.llm.default_backends", lambda: next(backends))
    await login(client, "dr@x.com")
    body = (
        await client.post(
            url(patient.id),
            json={
                "message": "and now?",
                "history": [{"role": "assistant", "content": "The HbA1c is 9.1 %."}],
            },
        )
    ).json()
    assert "9.1" not in body["answer"] and body["answered_by"] == "rules"


async def test_a_dose_request_is_answered_with_records_only_or_refused(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    ok = Scripted(
        [
            asks(call("get_medications")),
            says("I cannot advise on doses. On record: Metformin 500 mg."),
        ]
    )
    use(monkeypatch, ok)
    await login(client, "dr@x.com")
    body = (
        await client.post(url(patient.id), json={"message": "What dose of insulin should I give?"})
    ).json()
    assert body["verified"] is True and "cannot advise" in body["answer"]
    assert "never suggest a treatment" in prompts.CHAT_SYSTEM


async def test_the_summary_falls_back_to_facts_when_the_model_invents_a_value(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)

    async def fake(contents, system, model, providers=None):
        return model(summary="A patient whose HbA1c is 9.1 and who takes warfarin daily.")

    monkeypatch.setattr(ai_understanding, "call_llm", fake)
    await login(client, "dr@x.com")
    body = (
        await client.post(f"/api/v1/doctor/patients/{patient.id}/assistant/summary", json={})
    ).json()
    assert body["summary_by"] == "rules" and "9.1" not in body["summary"]


# ── typographic characters models really write (seen in a live run) ──────
def test_non_breaking_hyphens_and_narrow_spaces_do_not_hide_or_fake_a_value():
    e = verify.evidence_text(
        [{"result": "7.2", "unit": "%", "date": "2026-09-10", "change": "0.6"}]
    )
    assert verify.check("HbA1c 7.2 % on 2026‑09‑10, up 0.6 %.", e).ok
    assert verify.check("It fell by −0.6", e).ok  # a true minus sign
    wrong = verify.check("HbA1c 7.2 % on 2026‑09‑11.", e)
    assert not wrong.ok and "date" in wrong.kinds
    assert not verify.check("No known interactions.", e).ok  # a no-break space cannot hide a phrase


def test_a_number_that_is_part_of_a_classification_name_is_not_a_value():
    e = verify.evidence_text([{"conditions": [{"name": "Hypertension", "code": "I10"}]}])
    assert verify.check("Hypertension (ICD-10 I10).", e).ok
    assert verify.check("Not COVID-19, not IL-6 related: Hypertension.", e).ok
    assert not verify.check("Hypertension, 10 years.", e).ok  # a real number is still checked


# ── the doctor's own words (seen live: a not-found answer repeating the drug that was asked about) ──
def test_a_not_found_answer_may_repeat_the_drug_the_doctor_asked_about_but_no_other_answer_may():
    e = verify.evidence_text([{"found": False, "medicines": []}])
    q = "Since when is she on atorvastatin?"
    assert verify.check("No start date for atorvastatin is recorded.", e, asked_about=q).ok
    # echoing the question never confirms a fact
    assert not verify.check("Yes, she takes atorvastatin.", e).ok
    assert not verify.check("No start date is recorded; she takes warfarin.", e, asked_about=q).ok


def test_refusals_need_no_tool_but_a_claim_does():
    assert service.is_refusal("I cannot provide dosing instructions.")
    assert service.is_refusal("Sorry, I can't diagnose.")
    assert not service.is_refusal("She has diabetes, so I cannot")  # not a refusal opening
    assert not service.is_refusal("I cannot " + "x" * 500)  # a refusal is short
