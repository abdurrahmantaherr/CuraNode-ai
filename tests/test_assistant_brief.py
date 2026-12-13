"""Doctor Assistant v2, task 2: the consultation briefing (pure, synthetic, no database).

The briefing is worked out in code from the records the consent gateway returned: a snapshot, what is
new since the last visit, care gaps against a small rules table, and questions the doctor may want to
put to the patient. A section the patient did not share is "not shared", never a gap. Every number
the briefing states (a day count, an interval) is registered as a computed value so the answer
check accepts it.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from app.assistant import brief as bf
from app.assistant import facts as fx
from app.assistant import knowledge as kb
from app.assistant import verify
from app.assistant.schemas import PatientContext

from tests.test_assistant_facts import lab, row

TODAY = date(2026, 11, 22)


def ctx(**sections) -> PatientContext:
    base = {
        "basics": {"date_of_birth": date(1994, 3, 1), "gender": "female"},
        "allergies": [],
        "conditions": [],
        "medications": [],
        "prescriptions": [],
        "lab_reports": [],
        "visits": [],
    }
    base.update(sections)
    return PatientContext(sections=base, today=TODAY)


def visit(day, **kw):
    return {
        "id": str(day),
        "at": datetime(day.year, day.month, day.day, 9, 0, tzinfo=UTC),
        "doctor": "Dr A",
        "facility": "Clinic",
        "complaint": kw.get("complaint", "Follow up"),
        "notes": kw.get("notes"),
        "diagnoses": kw.get("diagnoses", []),
    }


DIABETIC = {"conditions": [{"name": "Type 2 diabetes", "onset": None}]}


def build(**sections):
    c = ctx(**sections)
    facts = fx.build_facts(c)
    return bf.build_brief(c, facts), facts


# ── snapshot and banner ──────────────────────────────────────────────────
def test_the_snapshot_holds_age_conditions_medicines_and_allergies():
    brief, _ = build(
        conditions=[{"name": "Type 2 diabetes"}, {"name": "Hypertension"}],
        medications=[{"name": "Metformin", "strength": "500 mg"}],
        allergies=[{"substance": "Penicillin", "severity": "severe"}],
    )
    s = brief.snapshot
    assert s.age_years == 32 and s.gender == "female"
    assert s.conditions == ["Type 2 diabetes", "Hypertension"]
    assert [m for m in s.medicines] == ["Metformin 500 mg"]
    assert s.allergies == ["Penicillin (severe)"]


def test_the_banner_names_the_last_visit_or_none_when_visits_are_not_shared():
    brief, _ = build(visits=[visit(date(2026, 3, 4)), visit(date(2026, 8, 1))])
    assert brief.patient.last_visit == "2026-08-01" and brief.patient.age_years == 32
    unshared, _ = build(visits=None)
    assert unshared.patient.last_visit is None
    assert "visits" in unshared.not_shared


# ── since the last visit ─────────────────────────────────────────────────
def test_only_records_after_the_last_visit_are_new():
    brief, _ = build(
        visits=[visit(date(2026, 8, 1))],
        lab_reports=[
            lab(date(2026, 5, 10), row("HbA1c", "6.6", "%", "4.0-5.6")),  # before the visit
            lab(date(2026, 9, 10), row("HbA1c", "7.2", "%", "4.0-5.6", "high", "calculated")),
        ],
        prescriptions=[
            {
                "origin": "table",
                "issue_date": date(2026, 10, 1),
                "items": [{"medicine": "Amlodipine"}],
            },
            {"origin": "table", "issue_date": date(2026, 2, 1), "items": [{"medicine": "Old"}]},
        ],
    )
    kinds = [(i.kind, i.date) for i in brief.since_last_visit]
    assert kinds == [("prescription", "2026-10-01"), ("lab", "2026-09-10")]  # newest first
    lab_item = next(i for i in brief.since_last_visit if i.kind == "lab")
    assert "HbA1c" in lab_item.title and "7.2" in lab_item.title
    assert "Amlodipine" in next(i for i in brief.since_last_visit if i.kind == "prescription").title


def test_nothing_new_is_an_empty_list_and_no_visits_cannot_be_compared():
    brief, _ = build(
        visits=[visit(date(2026, 11, 1))], lab_reports=[lab(date(2026, 5, 10), row("HbA1c", "6.6"))]
    )
    assert brief.since_last_visit == []
    nothing, _ = build(visits=[], lab_reports=[lab(date(2026, 5, 10), row("HbA1c", "6.6"))])
    assert nothing.patient.last_visit is None and nothing.since_last_visit == []


# ── care gaps ────────────────────────────────────────────────────────────
def test_an_overdue_check_is_a_gap_with_a_day_count_the_code_computed():
    brief, _ = build(
        **DIABETIC,
        lab_reports=[lab(date(2026, 5, 10), row("HbA1c", "6.6", "%", "4.0-5.6"))],
    )
    gap = next(g for g in brief.care_gaps if g.test == "HbA1c")
    assert gap.status == "overdue" and gap.days == 196 and gap.last_done == "2026-05-10"
    assert "196" in gap.detail and "90" in gap.detail and "2026-05-10" in gap.detail
    assert {"196", "90"} <= brief.computed_values
    # and the answer check accepts exactly those numbers, nothing else
    evidence = verify.evidence_text([{"care_gap": gap.detail}])
    assert verify.check("HbA1c was last done 196 days ago.", evidence, brief.computed_values).ok
    assert not verify.check("HbA1c was last done 190 days ago.", evidence, brief.computed_values).ok


def test_a_recent_check_is_up_to_date_and_a_missing_one_is_a_gap_without_a_date():
    recent, _ = build(
        **DIABETIC, lab_reports=[lab(date(2026, 11, 1), row("HbA1c", "6.9", "%", "4.0-5.6"))]
    )
    gap = next(g for g in recent.care_gaps if g.test == "HbA1c")
    assert gap.status == "up_to_date" and gap.days == 21
    never, _ = build(**DIABETIC, lab_reports=[lab(date(2026, 11, 1), row("Calcium", "9.0"))])
    missing = next(g for g in never.care_gaps if g.test == "HbA1c")
    assert missing.status == "overdue" and missing.last_done is None and missing.days is None
    assert "No HbA1c" in missing.detail


def test_only_conditions_the_record_states_create_gaps():
    none, _ = build(conditions=[])
    assert none.care_gaps == []
    hyper, _ = build(conditions=[{"name": "Hypertension"}])
    assert {g.test for g in hyper.care_gaps} == {"Creatinine", "Potassium"}  # no diabetes checks
    from_visit, _ = build(
        visits=[visit(date(2026, 5, 1), diagnoses=[{"description": "Type 2 diabetes mellitus"}])]
    )
    assert any(g.test == "HbA1c" for g in from_visit.care_gaps)  # a visit diagnosis counts


def test_unshared_labs_are_never_reported_as_a_gap():
    brief, _ = build(**DIABETIC, lab_reports=None)
    assert brief.care_gaps == [] and "lab_reports" in brief.not_shared


def test_every_rule_names_a_test_the_lab_reader_knows():
    for rule in kb.CARE_RULES:
        assert rule.test in kb.TEST_ALIASES, rule.test
        assert rule.interval_days > 0 and rule.words


# ── questions to ask ─────────────────────────────────────────────────────
def test_questions_follow_the_findings_and_gaps_and_are_never_a_diagnosis_or_a_dose():
    brief, _ = build(
        **DIABETIC,
        allergies=[{"substance": "Penicillin", "severity": "severe"}],
        medications=[{"name": "Metformin"}],
        lab_reports=[
            lab(date(2026, 5, 10), row("HbA1c", "6.6", "%", "4.0-5.6", "high", "calculated")),
            lab(date(2026, 9, 10), row("HbA1c", "7.2", "%", "4.0-5.6", "high", "calculated")),
        ],
    )
    text = " ".join(brief.questions).casefold()
    assert "missed doses" in text  # a rising HbA1c
    assert "allergy" in text  # a severe allergy is confirmed with the patient
    assert 1 <= len(brief.questions) <= 6 and len(set(brief.questions)) == len(brief.questions)
    for word in ("diagnos", " mg", "prescribe", "increase", "should take"):
        assert word not in text, word
    assert not any(p in text for p in kb.FORBIDDEN_PHRASES)


def test_an_empty_record_asks_nothing_invented():
    brief, _ = build()
    assert brief.questions == [] and brief.care_gaps == [] and brief.since_last_visit == []


def test_label_mentions_add_one_question_for_the_doctor_to_ask(monkeypatch, tmp_path):
    import json

    from app.assistant import interactions

    path = tmp_path / "snapshot.json"
    path.write_text(
        json.dumps(
            {
                "meta": {"built": "2026-12-13"},
                "labels": {"lisinopril": {"effective": "2026-12-03", "set_id": "s"}},
                "mentions": [
                    [
                        "lisinopril",
                        "naproxen",
                        "NSAIDs",
                        "A label sentence about NSAIDs and ACE inhibitors.",
                    ]
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(interactions, "DATA_FILE", path)
    interactions.reset()
    c = ctx(medications=[{"name": "Lisinopril"}, {"name": "Naproxen"}])
    questions = bf.build_brief(c, fx.build_facts(c)).questions
    assert kb.QUESTION_LABEL_MENTIONS in questions
