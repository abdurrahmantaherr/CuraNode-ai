"""Doctor Assistant v2, task 3: the new read-only tools (pure, synthetic, no database).

`get_prescriptions`, `get_timeline`, `get_lab_series`, `get_care_gaps`, `get_findings`, `date_math`.
Each says "shared": false for an unshared section (never an empty list), "found": false when there is
nothing, refuses a patient id or any unknown argument, and returns plain data the model may quote.
`date_math` is the only way to get elapsed time: its numbers are in the tool result, so the answer
check accepts them and refuses a figure the model worked out alone.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from app.assistant import facts as fx
from app.assistant import tools as tl
from app.assistant import verify
from app.assistant.schemas import PatientContext

from tests.test_assistant_facts import lab, row

TODAY = date(2026, 11, 22)


def visit(day, complaint="Follow up", diagnoses=()):
    return {
        "id": str(day),
        "at": datetime(day.year, day.month, day.day, 9, 0, tzinfo=UTC),
        "doctor": "Dr A",
        "facility": "City Clinic",
        "complaint": complaint,
        "notes": "n",
        "diagnoses": [{"description": d, "code": None} for d in diagnoses],
    }


RX_TABLE = {
    "origin": "table",
    "issue_date": date(2026, 10, 1),
    "doctor": "Sana Malik",
    "facility": "City Clinic",
    "items": [
        {
            "medicine": "Amlodipine",
            "strength": "5 mg",
            "dosage": "5 mg",
            "frequency": "once daily",
            "duration_days": 30,
            "instructions": None,
        }
    ],
}
RX_DOC = {
    "origin": "document",
    "date": date(2026, 6, 1),
    "doctor": None,
    "facility": "Metro Lab",
    "rows": [
        {
            "medicine": "Metformin",
            "dosage": "500 mg",
            "frequency": "twice daily",
            "duration": "30 days",
        }
    ],
}
HBA1C = [
    lab(date(2026, 5, 10), row("HbA1c", "6.6", "%", "4.0-5.6", "high", "calculated")),
    lab(date(2026, 9, 10), row("HbA1c", "7.2", "%", "4.0-5.6", "high", "calculated")),
]


def ctx(**sections) -> PatientContext:
    base = {
        "basics": {"date_of_birth": date(1994, 3, 1)},
        "allergies": [],
        "conditions": [],
        "medications": [],
        "prescriptions": [],
        "lab_reports": [],
        "visits": [],
    }
    base.update(sections)
    return PatientContext(sections=base, today=TODAY)


def tools_for(c):
    return tl.build_tools(c, fx.build_facts(c), embed=None)


def call(c, name, **args):
    return tl.call_tool(tools_for(c), name, args)


# ── get_prescriptions ────────────────────────────────────────────────────
def test_prescriptions_come_newest_first_from_both_kinds():
    out = call(ctx(prescriptions=[RX_DOC, RX_TABLE]), "get_prescriptions")
    assert out["found"] and [p["date"] for p in out["prescriptions"]] == [
        "2026-10-01",
        "2026-06-01",
    ]
    first = out["prescriptions"][0]
    assert first["prescriber"] == "Sana Malik" and first["items"][0]["medicine"] == "Amlodipine"
    assert first["items"][0]["frequency"] == "once daily"
    assert out["prescriptions"][1]["items"][0]["medicine"] == "Metformin"


def test_prescriptions_limit_unshared_and_empty():
    c = ctx(prescriptions=[RX_DOC, RX_TABLE])
    assert len(call(c, "get_prescriptions", limit=1)["prescriptions"]) == 1
    assert call(ctx(prescriptions=None), "get_prescriptions")["shared"] is False
    empty = call(ctx(), "get_prescriptions")
    assert empty["shared"] is True and empty["found"] is False


# ── get_timeline ─────────────────────────────────────────────────────────
def test_the_timeline_merges_visits_labs_and_prescriptions_newest_first():
    c = ctx(
        visits=[visit(date(2026, 8, 1), "Dizziness", ["Hypertension"])],
        lab_reports=HBA1C,
        prescriptions=[RX_TABLE],
    )
    out = call(c, "get_timeline")
    assert out["found"]
    assert [(e["date"], e["kind"]) for e in out["events"]] == [
        ("2026-10-01", "prescription"),
        ("2026-09-10", "lab"),
        ("2026-08-01", "visit"),
        ("2026-05-10", "lab"),
    ]
    assert set(out["sections_included"]) == {"visits", "lab_reports", "prescriptions"}
    assert "Dizziness" in next(e for e in out["events"] if e["kind"] == "visit")["title"]
    assert "HbA1c 7.2" in next(e for e in out["events"] if e["date"] == "2026-09-10")["title"]


def test_the_timeline_range_and_limit():
    c = ctx(visits=[visit(date(2026, 8, 1))], lab_reports=HBA1C, prescriptions=[RX_TABLE])
    out = call(c, "get_timeline", date_from="2026-08-01", date_to="2026-09-30")
    assert [e["date"] for e in out["events"]] == ["2026-09-10", "2026-08-01"]
    assert len(call(c, "get_timeline", limit=2)["events"]) == 2
    nothing = call(c, "get_timeline", date_from="2027-01-01")
    assert nothing["found"] is False and nothing["shared"] is True


def test_the_timeline_lists_only_what_was_shared_and_says_so():
    out = call(ctx(visits=None, lab_reports=HBA1C, prescriptions=None), "get_timeline")
    assert out["sections_included"] == ["lab_reports"]
    assert set(out["sections_not_shared"]) == {"visits", "prescriptions"}
    none = call(ctx(visits=None, lab_reports=None, prescriptions=None), "get_timeline")
    assert none["shared"] is False and "events" not in none


@pytest.mark.parametrize("bad", ["yesterday", "2026-13-40", "26-01-01", ""])
def test_the_timeline_refuses_a_bad_date(bad):
    out = call(ctx(lab_reports=HBA1C), "get_timeline", date_from=bad)
    assert "error" in out


# ── get_lab_series ───────────────────────────────────────────────────────
def test_a_lab_series_runs_oldest_first_with_its_trend():
    out = call(ctx(lab_reports=HBA1C), "get_lab_series", test_name="HbA1c")
    assert out["found"] and [r["date"] for r in out["series"]["HbA1c"]] == [
        "2026-05-10",
        "2026-09-10",
    ]
    assert [r["result"] for r in out["series"]["HbA1c"]] == ["6.6", "7.2"]
    assert out["trend"]["HbA1c"] == {"direction": "rising", "change": "0.6", "readings": 2}


def test_a_group_word_returns_a_series_per_test_and_unknown_is_not_found():
    c = ctx(
        lab_reports=[
            lab(
                date(2026, 5, 10),
                row("LDL", "130", "mg/dL", "0-100"),
                row("HDL", "45", "mg/dL", "40-60"),
            ),
            lab(date(2026, 9, 10), row("LDL", "150", "mg/dL", "0-100")),
        ]
    )
    out = call(c, "get_lab_series", test_name="lipid")
    assert set(out["series"]) == {"LDL cholesterol", "HDL cholesterol"}
    assert out["trend"]["LDL cholesterol"]["change"] == "20"
    assert call(c, "get_lab_series", test_name="Creatinine")["found"] is False
    assert call(ctx(lab_reports=None), "get_lab_series", test_name="HbA1c")["shared"] is False


# ── get_care_gaps and get_findings ───────────────────────────────────────
def test_care_gaps_are_the_codes_own_result():
    c = ctx(conditions=[{"name": "Type 2 diabetes"}], lab_reports=HBA1C)
    out = call(c, "get_care_gaps")
    gap = next(g for g in out["care_gaps"] if g["test"] == "HbA1c")
    assert gap["days"] == 73 and gap["status"] == "up_to_date" and gap["interval_days"] == 90
    assert "usual" in out["note"] and "not a diagnosis" in out["note"].casefold()


def test_care_gaps_say_not_shared_or_nothing_to_check():
    assert (
        call(ctx(conditions=[{"name": "Diabetes"}], lab_reports=None), "get_care_gaps")["shared"]
        is False
    )
    none = call(ctx(conditions=[]), "get_care_gaps")
    assert none["found"] is False and none["shared"] is True


def test_findings_are_the_highlights_the_code_made():
    c = ctx(allergies=[{"substance": "Penicillin", "severity": "severe"}], lab_reports=HBA1C)
    out = call(c, "get_findings")
    assert out["found"]
    severities = {f["title"]: f["severity"] for f in out["findings"]}
    assert severities["Allergy on file"] == "critical"
    assert any(f["source"] == "Lab reports" for f in out["findings"])


# ── date_math ────────────────────────────────────────────────────────────
def test_date_math_counts_days_weeks_and_months_between_two_dates():
    out = call(ctx(), "date_math", start="2026-05-10", end="2026-09-10")
    assert out == {
        "start": "2026-05-10",
        "end": "2026-09-10",
        "days": 123,
        "weeks": 17,
        "months": 4,
        "direction": "later",
    }


def test_date_math_defaults_the_end_to_today_and_handles_the_past_and_the_same_day():
    out = call(ctx(), "date_math", start="2026-05-10")
    assert out["end"] == "2026-11-22" and out["days"] == 196 and out["direction"] == "later"
    back = call(ctx(), "date_math", start="2026-12-01", end="2026-11-22")
    assert back["days"] == 9 and back["direction"] == "earlier"
    same = call(ctx(), "date_math", start="2026-11-22")
    assert same["days"] == 0 and same["direction"] == "same day"


@pytest.mark.parametrize("bad", ["", "tomorrow", "2026-02-30", "22/11/2026"])
def test_date_math_refuses_a_bad_date(bad):
    assert "error" in call(ctx(), "date_math", start=bad)
    assert "error" in call(ctx(), "date_math", start="2026-05-10", end=bad) or bad == ""


def test_an_elapsed_time_from_date_math_passes_the_check_and_a_guess_does_not():
    out = call(ctx(), "date_math", start="2026-05-10")
    evidence = verify.evidence_text([out])
    assert verify.check("The last HbA1c was 196 days ago.", evidence).ok
    assert verify.check("That is about 28 weeks ago.", evidence).ok  # weeks come from the tool too
    assert not verify.check("The last HbA1c was 190 days ago.", evidence).ok


# ── every new tool is closed to a patient id ─────────────────────────────
@pytest.mark.parametrize(
    "name",
    [
        "get_prescriptions",
        "get_timeline",
        "get_lab_series",
        "get_care_gaps",
        "get_findings",
        "get_questions_to_ask",
        "date_math",
    ],
)
def test_the_new_tools_take_no_patient_id_and_refuse_unknown_arguments(name):
    tools = tools_for(ctx())
    assert "patient_id" not in str(tools[name].parameters).casefold()
    assert tools[name].parameters["additionalProperties"] is False
    assert tl.call_tool(tools, name, {"patient_id": "11111111-1111-1111-1111-111111111111"}) == {
        "error": "unknown argument: patient_id"
    }
