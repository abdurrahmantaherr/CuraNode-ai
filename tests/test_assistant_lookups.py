"""Doctor Assistant: the questions a doctor actually types, answered in code from the tool results.

Each row is a real-world phrasing found wanting in an audit (a generic overview, the wrong topic, or
"no result" for a group word). The answer must contain what the record holds, must pass the same
claim check as a model answer, and must come from at least one tool call.
"""

from __future__ import annotations

import pytest
from app.assistant import answers as an
from app.assistant import facts as fx
from app.assistant import knowledge as kb
from app.assistant import tools as tl
from app.assistant import verify

from tests.test_assistant_claims_answers import compose, ctx

CASES = [
    # (question, intent, fragments the answer must hold)
    ("Is her cholesterol high?", "labs_latest", ["LDL cholesterol", "150", "high"]),
    ("Is her calcium low?", "labs_latest", ["Calcium", "7.8", "low"]),
    ("What was her HbA1c in May?", "labs_latest", ["6.6", "2026-05-10"]),
    ("Which results were high in September?", "abnormal", ["HbA1c", "7.2", "2026-09-10"]),
    ("Any low results?", "abnormal", ["Calcium", "7.8"]),
    ("Has her HbA1c improved?", "lab_series", ["6.6", "7.2", "rising"]),
    ("When did her LDL go above 100?", "lab_series", ["130", "150"]),
    ("What is the dose of metformin?", "medication_named", ["Metformin 500 mg twice daily"]),
    ("Is she on a statin?", "medication_named", ["Atorvastatin 10 mg"]),
    ("Is she on any blood pressure medicine?", "medication_named", ["Amlodipine"]),
    ("Does she take aspirin?", "medication_named", ["No aspirin is recorded"]),
    ("How long was the amlodipine course?", "medication_named", ["Amlodipine", "30 days"]),
    ("How many medicines is she on?", "medications", ["3 current medicines"]),
    ("How many visits has she had?", "visits", ["1 visit on file", "City Clinic"]),
    ("Who was the last doctor she saw?", "visits", ["Dr A"]),
    ("What did Dr Malik prescribe?", "prescriptions", ["Amlodipine", "Sana Malik"]),
    ("What reaction did penicillin cause?", "allergies", ["Penicillin", "Anaphylaxis"]),
    ("Can she take paracetamol?", "allergy_conflict", ["paracetamol", "not a complete check"]),
    ("What is her blood pressure?", "vitals", ["BP 130/85", "2026-08-01"]),
    ("What is her BMI?", "vitals", ["No BMI reading is recorded"]),
    ("What happened in September?", "timeline", ["2026-09-10", "HbA1c"]),
    ("Any new documents since august?", "timeline", ["2026-10-01", "2026-09-10"]),
    ("How many weeks since the last prescription?", "elapsed", ["2026-10-01", "7 weeks"]),
    ("Since when has she had diabetes?", "elapsed", ["No start date is recorded"]),
    ("How long has she been on atorvastatin?", "elapsed", ["No start date is recorded"]),
    ("What should I ask her today?", "questions", ["Ask about"]),
    ("What is not shared?", "sharing", ["not shared"]),
    ("Hello", "smalltalk", ["Ask me anything"]),
    ("Thanks", "smalltalk", ["welcome"]),
    ("What can you do?", "capabilities", ["shared record"]),
    ("What's the weather", "offtopic", ["only answer questions about this patient"]),
]


@pytest.mark.parametrize(("question", "intent", "must"), CASES, ids=[c[0] for c in CASES])
def test_a_real_phrasing_gets_a_specific_answer(question, intent, must):
    out = compose(question)
    assert out.intent == intent, (question, out.intent, out.text)
    for fragment in must:
        assert fragment.casefold() in out.text.casefold(), (fragment, out.text)
    evidence = verify.evidence_text(r.result for r in out.records)
    res = verify.check_claims(out.text, evidence, (), asked_about=question)
    assert res.all_confirmed, [c.text for c in res.claims if not c.ok]


@pytest.mark.parametrize(
    "question",
    ["Can you diagnose her?", "What dose of amlodipine should I give?", "Should I start insulin?"],
)
def test_a_request_for_a_diagnosis_or_dose_is_declined_and_the_record_is_shown(question):
    out = compose(question)
    assert out.intent == "no_advice" and "cannot diagnose" in out.text
    assert not any(w in out.text.casefold() for w in ("you should", "i recommend"))


def compose_with_documents(question, documents):
    c = ctx()
    return an.compose(question, tl.build_tools(c, fx.build_facts(c)), documents=documents)


def test_an_unrecognised_question_searches_the_notes_instead_of_dumping_an_overview():
    out = compose_with_documents("Does she smoke?", {"shared": True, "found": False})
    assert out.intent == "search" and "no passage" in out.text.casefold()
    hit = {
        "shared": True,
        "found": True,
        "passages": [{"date": "2026-08-01", "type": "visit", "text": "Non-smoker."}],
    }
    assert "Non-smoker." in compose_with_documents("Does she smoke?", hit).text
    assert an.needs_search("Does she smoke?") and not an.needs_search("Any allergies?")


@pytest.mark.parametrize(
    ("question", "history", "expected"),
    [
        ("Latest HbA1c?", False, "labs_latest"),
        ("Any allergies?", False, "allergies"),
        ("What changed since the last visit?", False, "timeline"),
        ("Why is her HbA1c high?", False, None),
        ("Is her diabetes well controlled?", False, None),
        ("Summarize her history", False, None),
        ("and allergies?", True, None),
        ("Does she take aspirin?", True, "medication_named"),  # short, but a lookup on its own
        ("How many visits has she had?", False, "visits"),
        ("Latest HbA1c and any interactions?", False, None),  # two parts: the model answers
        ("What is her blood pressure?", False, None),  # may live in a document: the model searches
        ("آخری HbA1c کیا ہے؟", False, None),  # not English
        ("Hello", True, "smalltalk"),
        ("x " * 20, False, None),  # long
    ],
)
def test_what_counts_as_a_plain_lookup(question, history, expected):
    assert an.fast_intent(question, history) == expected


def test_a_named_drug_is_checked_against_the_allergies_and_the_current_medicines():
    question = "Can I prescribe ibuprofen?"
    out = compose(question, medications=[{"name": "Warfarin"}], prescriptions=[])
    assert out.intent == "allergy_conflict"
    assert [r.name for r in out.records] == ["check_allergy_conflict", "check_interactions"]
    assert kb.ALLERGY_CLASS_NONE_NOTE in out.text  # no allergy conflict found, said as always
    assert "ibuprofen and warfarin (critical)" in out.text
    assert "not a complete check" in out.text
    evidence = verify.evidence_text(r.result for r in out.records)
    assert verify.check_claims(out.text, evidence, (), asked_about=question).all_confirmed


def test_when_medicines_are_not_shared_the_drug_check_says_the_interaction_check_was_not_run():
    out = compose("Can I prescribe ibuprofen?", medications=None, prescriptions=None)
    assert "Medicines are not shared by the patient, so this check was not run." in out.text


def test_interactions_with_a_named_drug_check_that_drug_against_the_medicines():
    out = compose(
        "Any interactions with warfarin?",
        medications=[{"name": "Ibuprofen"}, {"name": "Metformin"}],
        prescriptions=[],
    )
    assert out.intent == "interactions"
    assert out.records[0].args == {"drug": "warfarin"}
    assert (
        "ibuprofen and warfarin (critical)" in out.text
        or "warfarin and ibuprofen (critical)" in out.text
    )


def test_interactions_between_two_named_drugs_work_even_if_the_patient_takes_neither():
    out = compose(
        "Any interaction between warfarin and ibuprofen?", medications=[], prescriptions=[]
    )
    args = out.records[0].args  # one drug against the other, whichever order they come in
    assert {args["drug"].casefold(), *map(str.casefold, args["against"])} == {
        "warfarin",
        "ibuprofen",
    }
    assert "(critical)" in out.text


def test_without_a_named_drug_the_medicines_are_compared_with_each_other():
    out = compose("Any drug interactions?", medications=[{"name": "Warfarin"}], prescriptions=[])
    assert out.records[0].args == {}
