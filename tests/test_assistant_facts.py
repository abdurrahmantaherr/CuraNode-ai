"""Doctor Assistant, step 2: what is flagged, computed and answered by the tools (pure, synthetic).

Nothing here touches a database or a network. The records are plain dicts in the shape the consent
gateway returns, so these tests pin the rules: out-of-range and rising results, allergy and
interaction checks, "not shared" versus "nothing on file", the fixed "not a complete check"
wording, and that every number the code derives is registered in `computed_values`.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from app.assistant import facts as fx
from app.assistant import knowledge as kb
from app.assistant import tools as tl
from app.assistant.schemas import PatientContext

TODAY = date(2026, 11, 22)


def lab(day, *rows, title="Lipid and Metabolic Panel"):
    return {"date": day, "title": title, "rows": [dict(r) for r in rows]}


def row(name, result, unit="", rng="", flag=None, source=None):
    return {
        "test_name": name,
        "result": result,
        "unit": unit,
        "reference_range": rng,
        "flag": flag,
        "flag_source": source,
    }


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


def by_id(facts: fx.Facts) -> dict:
    return {h.id: h for h in facts.highlights}


HBA1C_RISING = [
    lab(date(2026, 5, 10), row("HbA1c", "6.6", "%", "4.0-5.6")),
    lab(date(2026, 9, 10), row("Hb A1c", "7.2", "%", "4.0-5.6")),
]
PENICILLIN = {"substance": "Penicillin", "reaction": "Anaphylaxis", "severity": "severe"}


# ── labs ─────────────────────────────────────────────────────────────────
def test_a_rising_result_above_range_is_critical_and_its_difference_is_computed():
    facts = fx.build_facts(ctx(lab_reports=HBA1C_RISING))
    h = by_id(facts)["lab-hba1c"]
    assert h.severity == "critical"
    assert "7.2" in h.title and "6.6" in h.detail
    # 7.2 - 6.6 is 0.6, not the float artefact 0.6000000000000005
    assert "0.6" in facts.computed_values
    assert "0.7" not in facts.computed_values


def test_a_single_out_of_range_result_is_a_warning():
    facts = fx.build_facts(
        ctx(lab_reports=[lab(date(2026, 5, 10), row("Calcium", "7.8", "mg/dL", "8.5-10.5"))])
    )
    h = by_id(facts)["lab-calcium"]
    assert h.severity == "warning"
    assert "8.5-10.5" in h.detail


def test_a_normal_stable_result_is_not_flagged():
    facts = fx.build_facts(
        ctx(
            lab_reports=[
                lab(date(2026, 5, 10), row("Calcium", "9.1", "mg/dL", "8.5-10.5")),
                lab(date(2026, 9, 10), row("Calcium", "9.0", "mg/dL", "8.5-10.5")),
            ]
        )
    )
    assert not [h for h in facts.highlights if h.id.startswith("lab-")]


def test_two_steps_up_inside_the_range_is_a_warning():
    facts = fx.build_facts(
        ctx(
            lab_reports=[
                lab(date(2026, 1, 10), row("HbA1c", "5.0", "%", "4.0-5.6")),
                lab(date(2026, 4, 10), row("HbA1c", "5.2", "%", "4.0-5.6")),
                lab(date(2026, 8, 10), row("HbA1c", "5.5", "%", "4.0-5.6")),
            ]
        )
    )
    h = by_id(facts)["lab-hba1c"]
    assert h.severity == "warning"
    assert "2" in facts.computed_values  # two consecutive rises, counted in code


def test_a_printed_critical_marker_wins():
    facts = fx.build_facts(
        ctx(
            lab_reports=[
                lab(
                    date(2026, 5, 10),
                    row("Potassium", "6.9", "mmol/L", "3.5-5.0", flag="critical", source="printed"),
                )
            ]
        )
    )
    assert by_id(facts)["lab-potassium"].severity == "critical"


def test_readings_in_different_units_are_never_trended_together():
    facts = fx.build_facts(
        ctx(
            lab_reports=[
                lab(date(2026, 5, 10), row("Glucose fasting", "5.1", "mmol/L", "3.9-5.5")),
                lab(date(2026, 9, 10), row("FBS", "130", "mg/dL", "70-100")),
            ]
        )
    )
    h = by_id(facts)["lab-glucose-fasting"]
    assert "Up from" not in h.detail and "Down from" not in h.detail


def test_a_value_that_is_not_a_number_is_listed_but_never_trended():
    facts = fx.build_facts(
        ctx(
            lab_reports=[
                lab(date(2026, 5, 10), row("HIV", "Negative")),
                lab(date(2026, 9, 10), row("HIV", "Negative")),
            ]
        )
    )
    assert not facts.computed_values


# ── allergies ────────────────────────────────────────────────────────────
def test_a_severe_allergy_is_critical_and_conflicts_with_a_penicillin_class_medicine():
    facts = fx.build_facts(ctx(allergies=[PENICILLIN], medications=[{"name": "Amoxil 500mg"}]))
    h = by_id(facts)
    assert h["allergy-penicillin"].severity == "critical"
    conflict = h["allergy-conflict-penicillin-amoxicillin"]
    assert conflict.severity == "critical"
    assert "penicillins" in conflict.detail


def test_a_brand_name_is_matched_through_the_alias_map():
    assert kb.canonical_drug("Glucophage 500 mg tablet") == "metformin"
    assert kb.canonical_drug("AUGMENTIN") == "amoxicillin clavulanate"
    assert kb.canonical_drug("Something Unknown 10mg") == "something unknown"


def test_a_cephalosporin_beside_a_penicillin_allergy_is_a_note_not_a_verdict():
    found = fx.allergy_conflicts(fx.allergy_entries(ctx(allergies=[PENICILLIN])), "cefuroxime")
    assert len(found) == 1 and found[0].note and "Cross-reactivity" in found[0].note


def test_an_unrelated_drug_has_no_allergy_conflict():
    assert fx.allergy_conflicts(fx.allergy_entries(ctx(allergies=[PENICILLIN])), "cetirizine") == []


def test_unspecified_severity_is_a_warning_not_ok():
    facts = fx.build_facts(ctx(allergies=[{"substance": "Latex", "severity": None}]))
    assert by_id(facts)["allergy-latex"].severity == "warning"


# ── interactions ─────────────────────────────────────────────────────────
def test_a_pair_in_the_demo_table_is_reported():
    facts = fx.build_facts(ctx(medications=[{"name": "Warfarin"}, {"name": "Brufen 400"}]))
    h = by_id(facts)["interaction-warfarin-ibuprofen"]
    assert h.severity == "critical"
    assert "not a complete check" in h.detail


def test_nothing_found_uses_the_fixed_wording_and_never_claims_none_known():
    facts = fx.build_facts(ctx(medications=[{"name": "Metformin"}, {"name": "Atorvastatin"}]))
    meds = by_id(facts)["meds-current"]
    assert kb.INTERACTION_NONE_NOTE in meds.detail
    for h in facts.highlights:
        text = f"{h.title} {h.detail}".casefold()
        assert not any(p in text for p in kb.FORBIDDEN_PHRASES), h.id


def test_a_single_medicine_makes_no_interaction_claim_at_all():
    facts = fx.build_facts(ctx(medications=[{"name": "Metformin"}]))
    assert "interaction" not in by_id(facts)["meds-current"].detail.casefold()


def test_a_recent_prescription_counts_as_current_but_an_old_one_does_not():
    rx = [
        {
            "origin": "table",
            "issue_date": date(2026, 11, 1),
            "items": [{"medicine": "Lipitor", "strength": "10 mg", "frequency": "daily"}],
        },
        {
            "origin": "table",
            "issue_date": date(2025, 1, 1),
            "items": [{"medicine": "Warfarin"}],
        },
    ]
    names = [m.generic for m in fx.current_medicines(ctx(prescriptions=rx))]
    assert names == ["atorvastatin"]


# ── not shared is not empty ──────────────────────────────────────────────
def test_an_unshared_section_is_reported_not_treated_as_empty():
    facts = fx.build_facts(
        ctx(allergies=None, medications=None, prescriptions=None, lab_reports=None)
    )
    h = by_id(facts)
    assert h["allergies-not-shared"].severity == "warning"
    assert h["medications-not-shared"].severity == "warning"
    assert set(facts.not_shared) == {"allergies", "medications", "lab_reports"}
    assert "meds-current" not in h


def test_nothing_on_file_is_said_as_such():
    facts = fx.build_facts(ctx())
    assert by_id(facts)["meds-current"].detail == "No current medicines on file."
    assert "No allergies on file." in fx.rules_summary(ctx(), facts)


def test_sources_list_only_what_was_shared():
    assert fx.sources_read(ctx(allergies=None, visits=None)) == [
        "Patient basics",
        "Conditions",
        "Medications",
        "Prescriptions",
        "Lab reports",
    ]


def test_highlights_are_ordered_critical_first():
    facts = fx.build_facts(
        ctx(
            allergies=[PENICILLIN, {"substance": "Dust", "severity": "mild"}],
            medications=[{"name": "Metformin"}],
            lab_reports=[lab(date(2026, 5, 10), row("Calcium", "7.8", "mg/dL", "8.5-10.5"))],
        )
    )
    order = [h.severity for h in facts.highlights]
    assert order == sorted(order, key=["critical", "warning", "ok"].index)


# ── the summary the model is given, and the one without a model ──────────
def test_the_model_is_never_given_an_id_or_a_name():
    facts = fx.build_facts(ctx(allergies=[PENICILLIN], lab_reports=HBA1C_RISING))
    payload = fx.prompt_facts(ctx(allergies=[PENICILLIN], lab_reports=HBA1C_RISING), facts)
    text = str(payload).casefold()
    for forbidden in ("patient_id", "full_name", "passport", "uuid"):
        assert forbidden not in text
    assert payload["check_wording"]["interactions_none"] == kb.INTERACTION_NONE_NOTE
    assert "0.6" in payload["computed_values"]


def test_the_rules_summary_has_no_forbidden_phrase_and_counts_findings():
    c = ctx(
        conditions=[{"name": "Type 2 diabetes"}],
        allergies=[PENICILLIN],
        medications=[{"name": "Metformin"}],
        lab_reports=HBA1C_RISING,
    )
    text = fx.rules_summary(c, fx.build_facts(c))
    assert "32 year old" in text and "Type 2 diabetes" in text and "Penicillin (severe)" in text
    assert not any(p in text.casefold() for p in kb.FORBIDDEN_PHRASES)


def test_timestamps_are_read_as_pakistan_days():
    # 21:00 UTC is 02:00 the next day in Pakistan; a naive timestamp is read as UTC
    assert fx.as_date(datetime(2026, 5, 10, 21, 0, tzinfo=UTC)) == date(2026, 5, 11)
    assert fx.as_date(datetime(2026, 5, 10, 21, 0)) == date(2026, 5, 11)  # noqa: DTZ001


# ── tools ────────────────────────────────────────────────────────────────
def tools_for(c: PatientContext):
    return tl.build_tools(c, fx.build_facts(c))


def test_a_tool_refuses_a_patient_id_or_any_unknown_argument():
    tools = tools_for(ctx())
    for name in ("get_labs", "get_allergies", "get_medications"):
        result = tl.call_tool(tools, name, {"patient_id": "11111111-1111-1111-1111-111111111111"})
        assert result == {"error": "unknown argument: patient_id"}


def test_a_bad_tool_call_is_an_error_result_not_an_exception():
    tools = tools_for(ctx())
    assert tl.call_tool(tools, "drop_table", {}) == {"error": "unknown tool: drop_table"}
    assert "error" in tl.call_tool(tools, "check_allergy_conflict", {})  # drug is required here
    assert "error" in tl.call_tool(tools, "get_labs", {"limit": 0})
    assert "error" in tl.call_tool(tools, "get_labs", "HbA1c")


def test_get_labs_returns_the_trend_for_one_test():
    out = tl.call_tool(tools_for(ctx(lab_reports=HBA1C_RISING)), "get_labs", {"test_name": "HbA1c"})
    assert out["found"] and out["results"][0]["result"] == "7.2"  # newest first
    assert out["trend"] == {
        "direction": "rising",
        "change": "0.6",
        "consecutive_steps": 1,
        "readings_compared": 2,
    }


def test_get_labs_for_an_unknown_test_says_not_found():
    out = tl.call_tool(
        tools_for(ctx(lab_reports=HBA1C_RISING)), "get_labs", {"test_name": "Creatinine"}
    )
    assert out["found"] is False


@pytest.mark.parametrize("name", ["get_labs", "get_allergies", "get_medications"])
def test_an_unshared_section_is_shared_false_never_an_empty_list(name):
    c = ctx(lab_reports=None, allergies=None, medications=None, prescriptions=None)
    out = tl.call_tool(tools_for(c), name, {})
    assert out["shared"] is False and "results" not in out and "allergies" not in out


def test_the_checks_say_not_a_complete_check_when_they_find_nothing():
    c = ctx(allergies=[PENICILLIN], medications=[{"name": "Metformin"}])
    tools = tools_for(c)
    allergy = tl.call_tool(tools, "check_allergy_conflict", {"drug": "cetirizine"})
    assert allergy["found"] is False and allergy["complete"] is False
    assert allergy["note"] == kb.ALLERGY_CLASS_NONE_NOTE
    assert allergy["allergies_on_file"] == ["Penicillin"]
    inter = tl.call_tool(tools, "check_interactions", {"drug": "atorvastatin"})
    assert inter["found"] is False and inter["complete"] is False
    assert inter["note"] == kb.INTERACTION_NONE_NOTE


def test_the_checks_report_a_hit_with_its_source():
    c = ctx(allergies=[PENICILLIN], medications=[{"name": "Warfarin"}])
    tools = tools_for(c)
    hit = tl.call_tool(tools, "check_allergy_conflict", {"drug": "Amoxicillin"})
    assert hit["found"] and hit["conflicts"][0]["allergy"] == "Penicillin"
    assert hit["complete"] is False and hit["source"] == kb.DEMO_TABLE_LABEL
    inter = tl.call_tool(tools, "check_interactions", {"drug": "aspirin"})
    assert inter["found"] and inter["interactions"][0]["severity"] == "critical"


def test_an_unshared_allergy_section_means_the_check_was_not_run():
    out = tl.call_tool(
        tools_for(ctx(allergies=None)), "check_allergy_conflict", {"drug": "amoxicillin"}
    )
    assert out["shared"] is False and "found" not in out and out["complete"] is False


# ── group words a doctor really uses (seen in a live run) ────────────────
def test_a_group_word_returns_every_test_in_the_group():
    c = ctx(
        lab_reports=[
            lab(
                date(2026, 5, 10),
                row("LDL Cholesterol", "130", "mg/dL", "0-100"),
                row("HDL", "45", "mg/dL", "40-60"),
                row("Calcium", "9.0", "mg/dL", "8.5-10.5"),
            )
        ]
    )
    tools = tools_for(c)
    for word in ("lipid", "Lipid Panel", "lipids"):
        out = tl.call_tool(tools, "get_labs", {"test_name": word})
        assert out["found"] and {r["test"] for r in out["results"]} == {
            "LDL cholesterol",
            "HDL cholesterol",
        }
    assert tl.call_tool(tools, "get_labs", {"test_name": "kidney function"})["found"] is False


def test_interactions_with_no_drug_compare_the_current_medicines_with_each_other():
    tools = tools_for(
        ctx(medications=[{"name": "Warfarin"}, {"name": "Aspirin"}, {"name": "Metformin"}])
    )
    out = tl.call_tool(tools, "check_interactions", {})
    assert out["found"] and out["interactions"][0]["between"] == ["warfarin", "aspirin"]
    assert out["interactions"][0]["severity"] == "critical" and out["complete"] is False
    clear = tl.call_tool(
        tools_for(ctx(medications=[{"name": "Metformin"}, {"name": "Atorvastatin"}])),
        "check_interactions",
        {},
    )
    assert clear["found"] is False and clear["note"] == kb.INTERACTION_NONE_NOTE
    assert (
        tl.call_tool(
            tools_for(ctx(medications=None, prescriptions=None)), "check_interactions", {}
        )["shared"]
        is False
    )


# ── found in a live run: a plain high result is not "a lost decimal point" ──
def test_a_check_flag_is_dropped_when_the_previous_reading_shows_the_magnitude_is_real():
    labs = [
        lab(date(2026, 5, 10), row("LDL", "130", "mg/dL", "0-100")),
        lab(date(2026, 9, 10), row("LDL", "150", "mg/dL", "0-100")),
    ]
    facts = fx.build_facts(ctx(lab_reports=labs))
    h = by_id(facts)["lab-ldl-cholesterol"]
    assert "decimal point" not in h.detail and "check the original" not in h.detail
    assert (
        facts.findings["ldl cholesterol"].latest.flag == "high"
        if "ldl cholesterol" in facts.findings
        else True
    )
    assert h.severity in ("warning", "critical")


def test_a_single_check_reading_keeps_the_decimal_point_doubt():
    facts = fx.build_facts(
        ctx(lab_reports=[lab(date(2026, 9, 10), row("LDL", "150", "mg/dL", "0-100"))])
    )
    assert "decimal point" in by_id(facts)["lab-ldl-cholesterol"].detail


def test_a_reading_far_from_the_previous_one_keeps_the_doubt():
    labs = [
        lab(date(2026, 5, 10), row("RBC", "4.6", "", "4.2-5.4")),
        lab(date(2026, 9, 10), row("RBC", "46", "", "4.2-5.4")),
    ]
    facts = fx.build_facts(ctx(lab_reports=labs))
    assert any("decimal point" in h.detail for h in facts.highlights)
