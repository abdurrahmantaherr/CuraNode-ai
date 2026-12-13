"""Doctor Assistant: reading drug mentions out of FDA label text (pure, no network).

`label_mining` turns the "Drug Interactions" section of a label into MENTIONS ("the label for A
names B"), each with the label's own sentence. These tests pin the rules that keep that honest: a
reassurance is never turned into a warning, a table's figures are never quoted as a sentence, a
class word reaches only the members of a class the label's own drug is not in, a drug named beats a
class, and every drug name the build knows is one the app itself would recognise.
"""

from __future__ import annotations

import pytest
from app.assistant import knowledge as kb
from app.assistant import label_mining as lm


def mentions(drug: str, text: str) -> dict[str, lm.MinedMention]:
    return {m.other: m for m in lm.mine_label(drug, lm.clean_label_text(text))}


# ── cleaning ─────────────────────────────────────────────────────────────
def test_label_text_is_cleaned_to_plain_single_spaced_text_without_double_quotes():
    raw = (
        "7 DRUG INTERACTIONS 7.1 Clarithromycin  Co-administration of “digoxin” with "
        'clarithromycin increases exposure [see Warnings and Precautions (5.2)] (7.1) and "risk".'
    )
    text = lm.clean_label_text([raw])
    assert text.startswith("Clarithromycin Co-administration of 'digoxin' with clarithromycin")
    assert '"' not in text and "[" not in text and "(5.2)" not in text and "(7.1)" not in text
    assert "  " not in text and "DRUG INTERACTIONS" not in text


def test_sentences_are_split_at_capitals_and_short_ones_dropped():
    text = "First sentence is long enough to keep here. Second one also long enough to be kept. Hi."
    assert lm.split_sentences(text) == [
        "First sentence is long enough to keep here.",
        "Second one also long enough to be kept.",
    ]


# ── what is kept and what is dropped ─────────────────────────────────────
@pytest.mark.parametrize(
    "sentence",
    [
        "No dose adjustment of digoxin is needed when it is given with atenolol.",
        "Digoxin did not alter the pharmacokinetics of warfarin in healthy volunteers.",
        "There was no clinically significant interaction between digoxin and amlodipine.",
        "Coadministration with atenolol is not expected to change digoxin exposure much.",
        "There are no known interactions between digoxin and atenolol in this label.",
        "Digoxin with atenolol is safe to prescribe together according to this section.",
    ],
)
def test_a_reassurance_is_dropped_never_turned_into_a_warning(sentence):
    assert lm.is_dropped(sentence)
    assert mentions("digoxin", sentence) == {}


@pytest.mark.parametrize(
    "sentence",
    [
        "Concomitant use of digoxin with amiodarone is not recommended and may lead to toxicity.",
        "Do not use digoxin together with clarithromycin unless levels are monitored closely.",
    ],
)
def test_a_warning_that_contains_not_is_kept(sentence):
    assert not lm.is_dropped(sentence)
    assert mentions("digoxin", sentence)


def test_a_drug_named_gets_its_sentence_as_the_quote():
    out = mentions(
        "digoxin",
        "Concomitant use of digoxin with clarithromycin increases digoxin concentrations "
        "and the risk of toxicity.",
    )
    m = out["clarithromycin"]
    assert m.label_of == "digoxin" and m.via_class == ""
    assert m.quote.startswith("Concomitant use of digoxin with clarithromycin")
    assert "digoxin" not in out  # a label never mentions itself


def test_the_us_name_and_a_brand_find_the_same_drug():
    out = mentions(
        "warfarin",
        "Acetaminophen at high doses and Brufen can increase the INR and the risk of bleeding.",
    )
    assert "paracetamol" in out and "ibuprofen" in out


def test_a_class_word_reaches_its_members_and_says_it_came_through_the_class():
    out = mentions(
        "lisinopril",
        "In elderly or volume-depleted patients, coadministration of NSAIDs with the drug "
        "may worsen renal function and raise the risk of acute kidney injury.",
    )
    assert out["ibuprofen"].via_class == "NSAIDs" and out["naproxen"].via_class == "NSAIDs"
    assert "aspirin" not in out  # not in the curated class, so never guessed into it


def test_a_labels_own_class_is_not_reported_against_itself():
    out = mentions(
        "lisinopril",
        "Dual blockade with other ACE inhibitors and angiotensin receptor blockers increases "
        "the risk of hyperkalemia and renal failure.",
    )
    assert "enalapril" not in out  # an ACE inhibitor beside an ACE inhibitor's own label
    assert out["losartan"].via_class == "angiotensin receptor blockers"


def test_a_sentence_that_names_its_own_examples_does_not_stretch_the_class_past_them():
    out = mentions(
        "warfarin",
        "NSAIDs, including ibuprofen, increase the risk of serious gastrointestinal bleeding "
        "when given with warfarin.",
    )
    assert out["ibuprofen"].via_class == ""  # named
    assert "diclofenac" not in out  # the label gave an example, not the whole class


def test_a_class_that_the_label_names_with_specific_members_stays_with_those_members():
    out = mentions(
        "ketoconazole",
        "Coadministration of HMG-CoA reductase inhibitors such as simvastatin and lovastatin "
        "is contraindicated with ketoconazole tablets because of the risk of myopathy.",
    )
    assert set(out) == {"simvastatin", "lovastatin"}
    assert all(m.via_class == "" for m in out.values())


@pytest.mark.parametrize(
    "sentence",
    [
        # a description of the patient, not a class of drugs
        (
            "In patients who are volume-depleted (including those on diuretic therapy), use of this "
            "drug may worsen renal function and raise the risk of acute kidney injury."
        ),
        # an effect, not a class of drugs
        (
            "Infection and its inflammatory process are risk factors for increased anticoagulant "
            "activity in patients receiving this drug together with others."
        ),
        # a laboratory measurement
        (
            "Although 17-hydroxy-corticosteroid measurements are not altered, the drug should be "
            "stopped before adrenal function tests are done in patients receiving therapy."
        ),
    ],
)
def test_a_class_word_used_in_another_sense_is_not_a_class_mention(sentence):
    assert not [m for m in mentions("ramipril", sentence).values() if m.via_class]


@pytest.mark.parametrize(
    "sentence",
    [
        "Prasugrel can be administered with aspirin, heparin, digoxin and statins in most patients.",
        (
            "Finasteride was concomitantly used in clinical studies with warfarin, digoxin and "
            "diuretics without evidence of clinically significant adverse interactions."
        ),
        (
            "False-positive urine immunoassay screening tests for benzodiazepines have been "
            "reported in patients taking this drug."
        ),
        "There was no evidence of an effect on digoxin levels when it was given with atenolol.",
    ],
)
def test_more_reassurances_and_lab_artefacts_are_dropped(sentence):
    assert lm.is_dropped(sentence)
    assert mentions("finasteride", sentence) == {}


def test_a_study_list_followed_by_the_sentence_that_says_nothing_was_found_is_dropped():
    text = (
        "In clinical studies the drug was administered together with warfarin, digoxin and "
        "atenolol in a large group of patients. "
        "There was no clinically meaningful change in the exposure to any of them."
    )
    assert mentions("finasteride", text) == {}
    # the same list with no reassurance after it is kept
    kept = mentions("finasteride", text.split(" There was")[0])
    assert {"warfarin", "digoxin", "atenolol"} <= set(kept)


def test_a_flattened_table_is_listed_but_its_figures_are_never_quoted():
    table = (
        "Captopril 58% 39% Clarithromycin NA 70% Dronedarone NA 150% Gentamicin 129-212% NA "
        "Erythromycin 100% NA Itraconazole 80% NA"
    )
    assert lm.looks_like_table(table)
    out = mentions("digoxin", table)
    assert out["clarithromycin"].quote == "" and out["captopril"].quote == ""


def test_a_real_sentence_is_not_mistaken_for_a_table():
    sentence = (
        "Clarithromycin increased digoxin exposure by about 70% in a study of healthy volunteers."
    )
    assert not lm.looks_like_table(sentence)
    assert lm.looks_like_table("Table 3: Drugs that can increase the risk of bleeding Drug Class")


def test_a_named_drug_in_a_table_is_kept_over_a_class_sentence_about_something_else():
    text = (
        "Table 3: Drugs that Can Increase the Risk of Bleeding Drug Class Specific Drugs "
        "Antiplatelet Agents aspirin, clopidogrel, prasugrel. "
        "Some botanicals may have anticoagulant, antiplatelet, and fibrinolytic properties."
    )
    m = mentions("warfarin", text)["aspirin"]
    assert m.via_class == "" and m.quote == ""


def test_a_short_examples_sentence_brings_the_sentence_before_it_for_context():
    out = mentions(
        "metformin",
        "Certain drugs tend to produce hyperglycemia and may lead to loss of glycemic control. "
        "Examples: thiazides, corticosteroids, and calcium channel blockers.",
    )
    assert out["amlodipine"].via_class == "calcium channel blockers"
    assert "produce hyperglycemia" in out["amlodipine"].quote


def test_a_long_sentence_is_cut_to_a_window_that_still_holds_the_mention():
    filler = "Many drugs can change levels of this medicine in different ways, " * 20
    sentence = f"{filler}and so can ketoconazole when it is given at the same time."
    quote = mentions("simvastatin", sentence)["ketoconazole"].quote
    assert "ketoconazole" in quote and len(quote) <= lm.MAX_QUOTE + 6
    assert quote.startswith("...")


def test_there_is_at_most_one_mention_per_other_drug_and_the_best_sentence_wins():
    text = (
        "Digoxin can be given with warfarin in many patients as part of therapy today. "
        "Concomitant use of digoxin with warfarin increases the risk of bleeding and toxicity."
    )
    found = [
        m for m in lm.mine_label("digoxin", lm.clean_label_text(text)) if m.other == "warfarin"
    ]
    assert len(found) == 1 and "risk of bleeding" in found[0].quote


# ── the vocabulary ───────────────────────────────────────────────────────
def test_every_drug_is_a_canonical_name_once():
    assert len(set(lm.DRUGS)) == len(lm.DRUGS)
    assert [d for d in lm.DRUGS if kb.canonical_drug(d) != d] == []


def test_every_class_member_and_special_name_is_a_drug_the_build_knows():
    members = {m for c in lm.CLASSES for m in c.members}
    assert members <= set(lm.DRUGS)
    assert set(lm.US_NAMES) <= set(lm.DRUGS) and lm.NO_US_LABEL <= set(lm.DRUGS)
    assert set(lm._EXTRA_FORMS) <= set(lm.DRUGS)


def test_curated_pair_drugs_are_all_drugs_the_build_reads_or_matches():
    pair_drugs = {d for pair in kb.INTERACTIONS for d in pair}
    assert pair_drugs - set(lm.DRUGS) == set()


@pytest.mark.parametrize(
    ("written", "drug"),
    [
        ("LOSARTAN POTASSIUM", "losartan"),
        ("ATORVASTATIN CALCIUM", "atorvastatin"),
        ("METFORMIN HYDROCHLORIDE", "metformin"),
        ("AMLODIPINE BESYLATE", "amlodipine"),
        ("LITHIUM CARBONATE", "lithium"),
    ],
)
def test_a_labels_generic_name_reduces_to_the_drug(written, drug):
    target = lm.generic_key(lm.US_NAMES.get(drug, drug))
    assert lm.generic_key(written) == target


# ── choosing the label ───────────────────────────────────────────────────
def label(generic, *, when="20260101", product="HUMAN PRESCRIPTION DRUG", text=None, set_id="x"):
    body = text if text is not None else "Concomitant use with clarithromycin raises levels. " * 4
    return {
        "effective_time": when,
        "set_id": set_id,
        "openfda": {"generic_name": [generic], "product_type": [product]},
        "drug_interactions": [body],
    }


def test_the_newest_single_ingredient_prescription_label_is_chosen():
    results = [
        label("DIGOXIN", when="20240101", set_id="old"),
        label("DIGOXIN", when="20261203", set_id="new"),
        label("DIGOXIN AND SOMETHING ELSE", when="20270101", set_id="combo"),
    ]
    picked = lm.pick_label(results, "digoxin")
    assert picked is not None and picked.set_id == "new" and picked.effective == "2026-12-03"


def test_a_prescription_label_is_preferred_over_a_newer_over_the_counter_one():
    results = [
        label("IBUPROFEN", when="20261201", product="HUMAN OTC DRUG", set_id="otc"),
        label("IBUPROFEN", when="20250101", set_id="rx"),
    ]
    assert lm.pick_label(results, "ibuprofen").set_id == "rx"
    assert (
        lm.pick_label(results[:1], "ibuprofen").set_id == "otc"
    )  # used only when it is all there is


def test_a_us_name_is_matched_and_an_empty_or_missing_section_is_skipped():
    assert lm.pick_label([label("ACETAMINOPHEN")], "paracetamol") is not None
    assert lm.pick_label([label("DIGOXIN", text="short")], "digoxin") is None
    broken = label("DIGOXIN")
    del broken["drug_interactions"]
    assert lm.pick_label([broken], "digoxin") is None
    assert lm.pick_label([], "digoxin") is None


# ── the snapshot ─────────────────────────────────────────────────────────
def test_the_snapshot_lists_the_labels_read_and_one_row_per_mention():
    labels = {
        "digoxin": lm.LabelText(
            "digoxin",
            "2026-12-03",
            "abc",
            lm.clean_label_text(
                "Concomitant use of digoxin with amiodarone is not recommended and may cause toxicity."
            ),
        )
    }
    snap = lm.build_snapshot(labels, built="2026-12-13", source_note="n")
    assert snap["meta"]["built"] == "2026-12-13" and snap["meta"]["drugs_read"] == 1
    assert snap["labels"] == {"digoxin": {"effective": "2026-12-03", "set_id": "abc"}}
    assert snap["mentions"] == [["digoxin", "amiodarone", "", snap["mentions"][0][3]]]
    assert snap["meta"]["mentions"] == len(snap["mentions"])
    assert "CC0" in snap["meta"]["license"]
    assert lm.build_snapshot(labels, built="2026-12-13", source_note="n") == snap


def test_a_backslash_is_removed_because_json_would_escape_it_and_break_a_verbatim_match():
    backslash = chr(92)
    text = lm.clean_label_text(f"Use with care{backslash}and watch the level of the other drug.")
    assert backslash not in text and "care and watch" in text


def test_coumarin_anticoagulants_mean_warfarin_and_oral_anticoagulants_exclude_heparins():
    coumarin = mentions(
        "nifedipine",
        "There have been rare reports of increased prothrombin time in patients taking "
        "coumarin anticoagulants to whom this drug was administered.",
    )
    assert (
        set(coumarin) == {"warfarin"}
        and coumarin["warfarin"].via_class == "coumarin anticoagulants"
    )
    oral = mentions(
        "paroxetine",
        "The risk of bleeding is increased when it is used together with oral anticoagulants.",
    )
    assert set(oral) == {"warfarin", "rivaroxaban", "apixaban", "dabigatran"}
    generic = mentions(
        "paroxetine",
        "The risk of bleeding is increased when it is used together with anticoagulants.",
    )
    assert "enoxaparin" in generic and generic["enoxaparin"].via_class == "anticoagulants"


def test_a_quote_that_depends_on_earlier_sentences_keeps_them_at_its_start():
    text = (
        "Certain drugs tend to produce hyperglycemia and may lead to loss of glycemic control. "
        "When such drugs are withdrawn from a patient receiving the drug, observe the patient "
        "closely for hypoglycemia. Examples: Thiazides and other diuretics, phenothiazines, "
        "thyroid products, estrogens, oral contraceptives, phenytoin, nicotinic acid, "
        "sympathomimetics, calcium channel blockers, and isoniazid."
    )
    quote = mentions("metformin", text)["amlodipine"].quote
    assert quote.startswith("Certain drugs tend to produce hyperglycemia")
    assert "calcium channel blockers" in quote and len(quote) <= lm.MAX_CONTEXT_QUOTE + 6


# ── the review sample ────────────────────────────────────────────────────
def _snapshot():
    def row(a, b, via="", quote="A sentence from the label that names both drugs here."):
        return [a, b, via, quote]

    drugs = ["digoxin", "warfarin", "lisinopril", "simvastatin", "metformin"]
    mentions = [row("digoxin", "amiodarone"), row("warfarin", "ibuprofen")]
    mentions += [row("lisinopril", f"nsaid{i}", "NSAIDs") for i in range(30)]
    mentions += [row("simvastatin", f"statin{i}", "statins") for i in range(5)]
    mentions += [row("metformin", f"named{i}") for i in range(40)]
    mentions += [row("digoxin", "clarithromycin", "", "")]  # a table: nothing to judge
    return {
        "labels": {d: {"effective": "2026-12-03", "set_id": "x"} for d in drugs},
        "mentions": mentions,
    }


CURATED = {
    frozenset({"warfarin", "ibuprofen"}): ("critical", "Bleeding risk."),
    frozenset({"metformin", "ciprofloxacin"}): ("warning", "Blood sugar swings."),
}


def test_the_full_review_has_every_curated_pair_and_every_mention():
    snap = _snapshot()
    rows = lm.review_rows(snap, CURATED, sample=False)
    assert len([r for r in rows if r.section == lm.SECTION_CURATED]) == 2
    assert len(rows) == 2 + len(snap["mentions"])


def test_a_curated_pair_shows_what_the_label_says_or_that_none_does():
    rows = {(r.label_of, r.other): r for r in lm.review_rows(_snapshot(), CURATED, sample=True)}
    supported = rows[("ibuprofen", "warfarin")]
    assert (
        supported.severity == "critical" and "FDA label for warfarin (2026-12-03)" in supported.text
    )
    unsupported = rows[("ciprofloxacin", "metformin")]
    assert unsupported.text.endswith("NO LABEL MENTION FOUND")


def test_the_sample_is_seeded_limited_per_kind_and_leaves_tables_out():
    snap = _snapshot()
    first = lm.review_rows(snap, CURATED, sample=True, named=10, per_class=4, classes=1)
    again = lm.review_rows(snap, CURATED, sample=True, named=10, per_class=4, classes=1)
    other_seed = lm.review_rows(
        snap, CURATED, sample=True, named=10, per_class=4, classes=1, seed=1
    )
    assert first == again and first != other_seed
    sections = [r.section for r in first]
    assert sections.count(lm.SECTION_CURATED) == 2
    assert sections.count(lm.SECTION_NAMED) == 10  # 42 named quoted ones, 10 asked for
    assert sections.count(lm.SECTION_CLASS) == 4  # only the biggest class, 4 of its 30
    assert {r.how for r in first if r.section == lm.SECTION_CLASS} == {"through the class: NSAIDs"}
    mention_rows = [r for r in first if r.section != lm.SECTION_CURATED]
    assert not [r for r in mention_rows if "table" in r.how]  # a table has nothing to judge


def test_review_cells_have_the_columns_and_blank_decision_fields():
    row = lm.review_rows(_snapshot(), CURATED, sample=True)[0]
    cells = row.cells(1)
    assert len(cells) == len(lm.REVIEW_COLUMNS) and cells[1] == "C001"
    assert cells[-2:] == ["", ""]


@pytest.mark.parametrize("cell", ["=1+1", "+44 20", "-1 sentence starts with a dash", "@sum(A1)"])
def test_a_spreadsheet_cell_that_looks_like_a_formula_is_made_plain_text(cell):
    assert lm.csv_safe(cell) == "'" + cell
    assert (
        lm.csv_safe("Amlodipine raises simvastatin levels.")
        == "Amlodipine raises simvastatin levels."
    )
    assert lm.csv_safe("") == ""


def test_review_cells_are_made_safe():
    row = lm.ReviewRow(lm.SECTION_NAMED, "a", "b", "drug named", "2026-01-01", "=cmd()")
    assert row.cells(1)[6] == "'=cmd()"
