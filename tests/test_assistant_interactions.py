"""Doctor Assistant: interaction data from two sources, the curated table and FDA label mentions.

The snapshot (`interactions.py`) is a file of what drug labels SAY about other drugs. These tests use
small snapshots written to a temp file (the shipped one changes whenever it is rebuilt) and pin how
it joins the curated table: a label mention is a pointer to read and never a severity, a curated
pair keeps its severity, a medicine with no data at all is reported as not checked, a missing or
damaged file falls back to the curated table, and the answer checker lets a sentence quoted word for
word from a label through (labels say "should be reduced") while an invented quote is still scanned.

The fixture uses pairs the curated table does NOT hold (except where a test is about a curated pair).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from app.assistant import answers as an
from app.assistant import facts as fx
from app.assistant import interactions, service, verify
from app.assistant import knowledge as kb
from app.assistant import label_mining as lm
from app.assistant import tools as tl
from app.assistant.llm import ToolRecord

from tests.test_assistant_facts import by_id, ctx, tools_for

LISINOPRIL_NAPROXEN = (
    "In elderly patients, coadministration of NSAIDs with ACE inhibitors may worsen renal function."
)
SIMVASTATIN_AMIODARONE = "Doses of simvastatin should be reduced when it is given with amiodarone."
AMIODARONE_SIMVASTATIN = (
    "Amiodarone can raise the exposure to simvastatin and the risk of myopathy."
)
WARFARIN_IBUPROFEN = "Ibuprofen increases the risk of bleeding when given with warfarin."
MENTIONS = [
    ["lisinopril", "naproxen", "NSAIDs", LISINOPRIL_NAPROXEN],
    ["digoxin", "amiodarone", "", ""],  # the label lists it in a table: nothing to quote
    ["simvastatin", "amiodarone", "", SIMVASTATIN_AMIODARONE],
    ["amiodarone", "simvastatin", "", AMIODARONE_SIMVASTATIN],
    ["warfarin", "ibuprofen", "", WARFARIN_IBUPROFEN],  # a pair the curated table also holds
]


@pytest.fixture
def snapshot(monkeypatch, tmp_path):
    def use(mentions=MENTIONS, built="2026-12-13"):
        read = {m[0] for m in mentions}
        info = {d: {"effective": "2026-12-03", "set_id": "s"} for d in sorted(read)}
        path = tmp_path / "snapshot.json"
        document = {"meta": {"built": built}, "labels": info, "mentions": mentions}
        path.write_text(json.dumps(document), encoding="utf-8")
        monkeypatch.setattr(interactions, "DATA_FILE", path)
        interactions.reset()

    return use


# ── the loader ───────────────────────────────────────────────────────────
def test_rows_that_are_not_the_right_shape_are_skipped_and_a_pair_keeps_two_mentions():
    raw = {
        "meta": {"built": "2026-12-13"},
        "labels": {"a": {"effective": "2026-01-01"}, "b": {"effective": "2026-02-02"}},
        "mentions": [
            ["a", "b", "", "one"],
            ["b", "a", "", "two"],
            ["a", "b", "x", "three"],  # a third for the same pair: only two are kept
            ["a", "b"],  # too short
            ["a", 3, "", "x"],  # not text
            ["", "b", "", "x"],  # no label drug
            ["a", "a", "", "x"],  # a drug against itself
            "nonsense",
        ],
    }
    snap = interactions.parse(raw)
    assert list(snap.pairs) == [frozenset({"a", "b"})]
    first, second = snap.pairs[frozenset({"a", "b"})]
    assert (first.quote, first.effective) == ("one", "2026-01-01")
    assert (second.label_of, second.effective) == ("b", "2026-02-02")
    assert interactions.parse({}).empty and snap.built == "2026-12-13"
    with pytest.raises(TypeError):
        interactions.parse([])


def test_a_missing_or_damaged_snapshot_is_empty_not_an_error(monkeypatch, tmp_path):
    interactions.reset()  # DATA_FILE points at nothing (see conftest)
    assert interactions.snapshot().empty and interactions.source_label() == ""
    assert interactions.lookup("lisinopril", "naproxen") == ()
    damaged = tmp_path / "bad.json"
    damaged.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(interactions, "DATA_FILE", damaged)
    interactions.reset()
    assert interactions.snapshot().empty
    damaged.write_text("[1, 2]", encoding="utf-8")
    interactions.reset()
    assert interactions.snapshot().empty


def test_a_lookup_works_in_both_directions_and_the_source_is_named_with_its_date(snapshot):
    snapshot()
    a = interactions.lookup("lisinopril", "naproxen")
    assert a == interactions.lookup("naproxen", "lisinopril")
    assert a[0].via_class == "NSAIDs" and a[0].effective == "2026-12-03"
    assert "snapshot 2026-12-13" in interactions.source_label()
    assert "not a severity" in interactions.source_label()


def test_a_medicine_is_known_only_if_some_source_has_data_on_it(snapshot):
    assert interactions.is_known("Coumadin 5 mg")  # a curated pair: warfarin
    assert not interactions.is_known("Naproxen 500 mg")
    snapshot()
    assert interactions.is_known("Lisinopril 10 mg")  # a label was read
    assert interactions.is_known("Naproxen 500 mg")  # a label names it
    assert not interactions.is_known("Zorbilex 10 mg")


# ── joined with the curated table ────────────────────────────────────────
def test_a_pair_only_a_label_mentions_is_a_mention_never_a_severity(snapshot):
    snapshot()
    (hit,) = fx.interactions_between("lisinopril", ["Naproxen 500"])
    assert (hit.severity, hit.source) == ("label", "fda_label")
    assert hit.text == (
        "The FDA label for lisinopril mentions naproxen (as part of the class NSAIDs) "
        "in its drug-interactions section."
    )
    assert hit.evidence[0].quote == LISINOPRIL_NAPROXEN
    assert hit.evidence[0].effective == "2026-12-03"


def test_two_labels_mentioning_each_other_are_worded_without_picking_one(snapshot):
    snapshot()
    (hit,) = fx.interactions_between("simvastatin", ["amiodarone"])
    assert len(hit.evidence) == 2
    assert (
        hit.text == "FDA drug labels mention this combination in their drug-interactions sections."
    )


def test_a_curated_pair_keeps_its_severity_and_gains_the_labels_sentence(snapshot):
    snapshot()
    (hit,) = fx.interactions_between("warfarin", ["ibuprofen"])
    assert (hit.severity, hit.source) == ("critical", "curated")
    assert hit.text == kb.INTERACTIONS[frozenset({"warfarin", "ibuprofen"})][1]
    assert hit.evidence[0].quote == WARFARIN_IBUPROFEN


def test_without_a_snapshot_only_the_curated_table_speaks():
    assert [h.severity for h in fx.interactions_among(["warfarin", "ibuprofen"])] == ["critical"]
    assert fx.interactions_between("lisinopril", ["naproxen"]) == []


def test_medicines_with_no_data_at_all_are_listed_once_as_not_covered(snapshot):
    snapshot()
    assert fx.not_covered(["Zorbilex", "Lisinopril", "Zorbilex", "Glucophage"]) == ["Zorbilex"]


# ── the briefing ─────────────────────────────────────────────────────────
def test_label_mentions_make_one_highlight_that_holds_no_sentence_and_no_figure(snapshot):
    snapshot()
    meds = [{"name": n} for n in ("Lisinopril", "Naproxen", "Warfarin", "Ibuprofen")]
    facts = fx.build_facts(ctx(medications=meds))
    found = by_id(facts)
    assert found["interaction-warfarin-ibuprofen"].severity == "critical"  # curated, as before
    h = found["label-mentions"]
    assert h.severity == "warning" and "lisinopril with naproxen" in h.detail
    assert "warfarin with ibuprofen" not in h.detail  # that pair is its own curated finding
    assert "renal" not in h.detail and not any(ch.isdigit() for ch in h.detail)
    assert "not a complete check" in h.detail
    assert [x.id for x in facts.highlights if x.id.startswith("label")] == ["label-mentions"]


def test_no_mention_means_no_highlight_and_the_fixed_wording_stays(snapshot):
    snapshot()
    facts = fx.build_facts(ctx(medications=[{"name": "Metformin"}, {"name": "Atorvastatin"}]))
    assert "label-mentions" not in by_id(facts)
    assert kb.INTERACTION_NONE_NOTE in by_id(facts)["meds-current"].detail


def test_the_medicines_list_says_which_ones_the_data_does_not_cover(snapshot):
    snapshot()
    facts = fx.build_facts(ctx(medications=[{"name": "Lisinopril"}, {"name": "Zorbilex"}]))
    detail = by_id(facts)["meds-current"].detail
    assert "Not covered by the interaction data: Zorbilex." in detail
    single = fx.build_facts(ctx(medications=[{"name": "Zorbilex"}]))
    assert "Not covered" not in by_id(single)["meds-current"].detail


# ── the tool ─────────────────────────────────────────────────────────────
def test_the_check_returns_the_label_sentence_its_date_and_the_sources_it_used(snapshot):
    snapshot()
    c = ctx(medications=[{"name": "Lisinopril"}, {"name": "Naproxen"}])
    out = tl.call_tool(tools_for(c), "check_interactions", {})
    assert out["found"] and out["complete"] is False
    (item,) = out["interactions"]
    assert item["severity"] == "label mention" and item["source"] == "fda_label"
    assert item["label_evidence"] == [
        {
            "label_of": "lisinopril",
            "label_date": "2026-12-03",
            "via_class": "NSAIDs",
            "label_quote": LISINOPRIL_NAPROXEN,
        }
    ]
    assert out["checked_with"][0] == kb.INTERACTION_TABLE_LABEL
    assert "FDA drug labels" in out["checked_with"][1] and "not_checked" not in out


def test_a_table_mention_has_no_quote_and_an_unknown_medicine_is_not_checked(snapshot):
    snapshot()
    c = ctx(medications=[{"name": "Digoxin"}, {"name": "Amiodarone"}, {"name": "Zorbilex"}])
    out = tl.call_tool(tools_for(c), "check_interactions", {})
    (item,) = out["interactions"]
    assert item["label_evidence"][0]["label_quote"] is None
    assert out["not_checked"] == ["Zorbilex"]


def test_finding_nothing_keeps_the_fixed_note_and_still_names_what_was_not_checked(snapshot):
    snapshot()
    c = ctx(medications=[{"name": "Metformin"}, {"name": "Zorbilex"}])
    out = tl.call_tool(tools_for(c), "check_interactions", {})
    assert out["found"] is False and out["note"] == kb.INTERACTION_NONE_NOTE
    assert out["not_checked"] == ["Zorbilex"] and out["complete"] is False


def test_the_sources_chip_names_the_snapshot_only_when_there_is_one(snapshot):
    record = ToolRecord("check_interactions", {}, {"found": False, "note": "x"})
    labels = [s.label for s in service.sources_of([record])]
    assert labels == ["Medications", kb.INTERACTION_TABLE_LABEL]
    snapshot()
    kinds = {s.kind: s.label for s in service.sources_of([record])}
    assert kinds["fda_label"].startswith("FDA drug labels via openFDA, snapshot 2026-12-13")


# ── the code-written answer, and the checker ─────────────────────────────
def interactions_answer(**sections):
    c = ctx(**sections)
    return an.compose("Any drug interactions?", tl.build_tools(c, fx.build_facts(c)))


def test_the_written_answer_quotes_the_label_and_passes_its_own_check(snapshot):
    snapshot()
    meds = [{"name": "Simvastatin"}, {"name": "Amiodarone"}, {"name": "Zorbilex"}]
    out = interactions_answer(medications=meds)
    assert out.intent == "interactions"
    assert (
        f'"{SIMVASTATIN_AMIODARONE}"' in out.text
    )  # the label's wording, with "should be reduced"
    assert f'"{AMIODARONE_SIMVASTATIN}"' in out.text
    assert "FDA label for simvastatin, label dated 2026-12-03" in out.text
    assert "label mentions are not a severity" in out.text and "not a complete check" in out.text
    assert "Not checked, no interaction data for: Zorbilex." in out.text
    evidence = verify.evidence_text(r.result for r in out.records)
    checked = verify.check_claims(out.text, evidence, (), asked_about="Any drug interactions?")
    assert checked.all_confirmed, [c.text for c in checked.claims if not c.ok]


def test_a_table_mention_is_written_as_listed_in_a_table(snapshot):
    snapshot()
    out = interactions_answer(medications=[{"name": "Digoxin"}, {"name": "Amiodarone"}])
    assert "lists it in a table or list, so there is no single sentence to quote" in out.text
    evidence = verify.evidence_text(r.result for r in out.records)
    assert verify.check_claims(out.text, evidence, ()).all_confirmed


def test_a_quote_word_for_word_from_a_tool_result_is_not_scanned_for_advice():
    evidence = verify.evidence_text([{"label_quote": SIMVASTATIN_AMIODARONE}])
    answer = f'The FDA label for simvastatin says: "{SIMVASTATIN_AMIODARONE}"'
    assert verify.check(answer, evidence).ok
    assert not verify.check(SIMVASTATIN_AMIODARONE, evidence).ok  # the same words, unquoted: advice


def test_an_invented_or_altered_quote_is_still_scanned_so_quotes_cannot_smuggle_advice():
    evidence = verify.evidence_text([{"label_quote": SIMVASTATIN_AMIODARONE}])
    invented = 'The label says: "You should increase the dose of simvastatin to help her."'
    altered = 'The label says: "Doses of simvastatin should be stopped when given with amiodarone."'
    for text in (invented, altered):
        verdict = verify.check(text, evidence)
        assert not verdict.ok and "advice" in verdict.kinds, text


def test_a_quote_stays_one_claim_even_with_full_stops_inside_it():
    text = (
        'FDA label: "First part of the quoted sentence. Second part of it, e.g. a list." Then more.'
    )
    assert verify.split_claims(text) == [text]


def test_the_checker_knows_label_drugs_but_never_treats_a_lab_test_as_a_drug():
    assert "calcium" not in verify._VOCAB and "potassium" not in verify._VOCAB
    assert "warfarin" in verify._VOCAB
    lab_words = set(kb._TEST_LOOKUP)
    assert not [n for n in verify._VOCAB if n in lab_words and n not in kb.DRUG_ALIASES]


# ── names ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("written", "generic"),
    [
        ("Metformin HCl 500 mg", "metformin"),
        ("Glucophage XR 500", "metformin"),
        ("Atorvastatin calcium 10 mg tablets", "atorvastatin"),
        ("Losartan potassium", "losartan"),
        ("Diclofenac sodium", "diclofenac"),
        ("Acetaminophen", "paracetamol"),
        ("Albuterol", "salbutamol"),
        ("Valproic acid", "valproate"),
        ("Sulfamethoxazole and trimethoprim", "co trimoxazole"),
        ("Calcium carbonate 500 mg", "calcium carbonate"),  # nothing left once the salt goes: kept
        ("Potassium chloride", "potassium chloride"),  # a plain salt stays whole
        ("Sodium bicarbonate", "sodium bicarbonate"),
        ("Inj. Ceftriaxone 1 g", "ceftriaxone"),
        ("Syp Calpol", "paracetamol"),
        ("Zoloft 50mg", "sertraline"),
        ("Co-amoxiclav", "amoxicillin clavulanate"),
        ("Penicillin V potassium", "penicillin"),
    ],
)
def test_a_medicine_written_with_its_salt_or_another_name_is_the_same_drug(written, generic):
    assert kb.canonical_drug(written) == generic


# ── the shipped snapshot ─────────────────────────────────────────────────
SHIPPED = Path(interactions.__file__).parent / "datasets" / "fda_label_interactions.json"


def test_the_shipped_snapshot_is_present_sane_and_free_of_what_must_never_be_written():
    assert SHIPPED.exists(), "run backend/ops/scripts/build_label_interactions.py"
    document = json.loads(SHIPPED.read_text(encoding="utf-8"))
    assert "CC0" in document["meta"]["license"] and document["meta"]["built"]
    snap = interactions.load(SHIPPED)
    assert len(snap.drugs) >= 150 and len(snap.pairs) >= 1500
    assert snap.drugs <= set(lm.DRUGS) and not snap.drugs & lm.NO_US_LABEL
    for pair, found in snap.pairs.items():
        assert pair <= set(lm.DRUGS) and 1 <= len(found) <= 2
        for m in found:
            assert m.effective[:2] == "20" and len(m.effective) == 10, m
            assert '"' not in m.quote and len(m.quote) <= lm.MAX_CONTEXT_QUOTE + 6, m
            assert not any(p in m.quote.casefold() for p in kb.FORBIDDEN_PHRASES), m
            if m.quote:
                assert not lm.looks_like_table(m.quote), m


def test_the_shipped_snapshot_finds_the_well_known_pairs_in_the_labels_own_words():
    snap = interactions.load(SHIPPED)

    def said(a, b):
        return [m.quote.casefold() for m in snap.pairs.get(frozenset({a, b}), ())]

    assert any("omeprazole" in q for q in said("clopidogrel", "omeprazole"))
    assert any("simvastatin" in q for q in said("amlodipine", "simvastatin"))
    assert any("nsaid" in q or "ibuprofen" in q for q in said("lisinopril", "ibuprofen"))
    assert said("digoxin", "clarithromycin") and said("warfarin", "ibuprofen")


def test_only_an_fda_label_quote_is_exempt_never_a_sentence_copied_from_a_note():
    note = "You should stop all of the patient's medicines and increase the dose of warfarin."
    evidence = verify.evidence_text(
        [{"passages": [{"type": "visit", "text": note}], "label_quote": SIMVASTATIN_AMIODARONE}]
    )
    quoted_note = f'The note says: "{note}"'
    verdict = verify.check(quoted_note, evidence)
    assert (
        not verdict.ok and "advice" in verdict.kinds
    )  # a note is free text: not the assistant's to repeat
    label = f'The FDA label says: "{SIMVASTATIN_AMIODARONE}"'
    assert verify.check(label, evidence).ok


def test_a_part_of_a_label_quote_is_still_a_verbatim_quote():
    evidence = verify.evidence_text([{"label_quote": SIMVASTATIN_AMIODARONE}])
    part = 'The label says "Doses of simvastatin should be reduced" when given with amiodarone.'
    assert verify.check(part, evidence).ok


def test_the_claim_check_reads_the_evidence_once_not_once_per_sentence(monkeypatch):
    calls = []
    original = verify._index_of

    def counting(evidence):
        calls.append(1)
        return original(evidence)

    monkeypatch.setattr(verify, "_index_of", counting)
    evidence = verify.evidence_text([{"results": [{"test": "HbA1c", "result": "7.2"}]}])
    text = "\n".join(f"HbA1c is 7.2 on 2026-09-10, line {i}." for i in range(30))
    verify.check_claims(text, evidence, ())
    assert len(calls) == 1


def test_a_patient_on_many_medicines_gets_the_most_serious_pairs_first_and_a_total(snapshot):
    partners = [f"zorbil{i}" for i in range(12)]
    mentions = [
        ["digoxin", p, "", f"A sentence about digoxin and {p} from the label."] for p in partners
    ]
    mentions.append(["warfarin", "ibuprofen", "", WARFARIN_IBUPROFEN])
    snapshot(mentions)
    meds = [{"name": n} for n in ("Digoxin", "Warfarin", "Ibuprofen", *partners)]
    c = ctx(medications=meds)
    out = tl.call_tool(tools_for(c), "check_interactions", {})
    assert out["total"] == 13 and len(out["interactions"]) == tl.MAX_INTERACTIONS == 8
    first = out["interactions"][0]
    assert sorted(first["between"]) == ["ibuprofen", "warfarin"] and first["severity"] == "critical"
    named = [i["between"] for i in out["interactions"][1:]]
    assert named == sorted(named)  # the same patient always sees the same list
    text = an.compose("Any drug interactions?", tl.build_tools(c, fx.build_facts(c))).text
    assert "Showing 8 of 13 pairs, most serious first" in text
    assert text.count("(label mention)") == 7
