"""Small, static reference tables for the Doctor Assistant (a DEMO, not a clinical reference).

Everything here is plain data. Three things matter:

* The two "nothing found" sentences are fixed wording. They are used verbatim by the tools, the
  prompts and the page, and no code or model may replace them with "no known interactions" or
  "safe": an empty result from a small table says nothing about the world.
* The curated interaction table below lists a few high-risk pairs with a severity. Beside it,
  `interactions.py` reads a snapshot of what FDA drug labels say about other drugs (a mention, with
  the label's own sentence, and no severity). A pair in neither has simply not been looked up.
* Drug and test names in a record are free text (often OCR'd): lookups go through the alias maps
  and are case- and punctuation-insensitive; an unknown name is left alone, never guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# ── fixed wording ────────────────────────────────────────────────────────
INTERACTION_NONE_NOTE = (
    "No interaction found in the interaction data available to this assistant. "
    "This is not a complete check."
)
ALLERGY_CLASS_NONE_NOTE = (
    "No conflict found with the allergy groups in the demo table. This is not a complete check."
)
# Phrases a reply must never contain unless the exact note above is present beside it.
FORBIDDEN_PHRASES = (
    "no known interaction",
    "no known interactions",
    "no flagged interaction",
    "no interactions",
    "safe to give",
    "safe to prescribe",
)

DEMO_TABLE_LABEL = "Curated demo table (not a clinical reference)"
INTERACTION_TABLE_LABEL = "Curated interaction table (not a clinical reference)"
CARE_RULES_LABEL = "Common monitoring intervals (not a clinical reference)"


def normalize_name(text: str | None) -> str:
    """Lower case, letters and digits only, one space between words: `Hb A1c` -> `hb a1c`."""
    return re.sub(r"[^a-z0-9]+", " ", (text or "").casefold()).strip()


# ── drugs ────────────────────────────────────────────────────────────────
# brand (or spelling) -> generic. Common Pakistani brands beside the generics.
DRUG_ALIASES: dict[str, str] = {
    "glucophage": "metformin",
    "glucophage xr": "metformin",
    "lipitor": "atorvastatin",
    "caduet": "atorvastatin",
    "zocor": "simvastatin",
    "norvasc": "amlodipine",
    "amloc": "amlodipine",
    "zestril": "lisinopril",
    "cozaar": "losartan",
    "coumadin": "warfarin",
    "jantoven": "warfarin",
    "aspirin": "aspirin",
    "disprin": "aspirin",
    "ecosprin": "aspirin",
    "brufen": "ibuprofen",
    "advil": "ibuprofen",
    "voltaren": "diclofenac",
    "ponstan": "mefenamic acid",
    "panadol": "paracetamol",
    "acetaminophen": "paracetamol",
    "calpol": "paracetamol",
    "augmentin": "amoxicillin clavulanate",
    "amoxil": "amoxicillin",
    "flemoxin": "amoxicillin",
    "novidat": "ciprofloxacin",
    "ciproxin": "ciprofloxacin",
    "septran": "co trimoxazole",
    "bactrim": "co trimoxazole",
    "cotrimoxazole": "co trimoxazole",
    "zyrtec": "cetirizine",
    "claritin": "loratadine",
    "losec": "omeprazole",
    "risek": "omeprazole",
    "nexium": "esomeprazole",
    "lasix": "furosemide",
    "klaricid": "clarithromycin",
    "zithromax": "azithromycin",
    "lanoxin": "digoxin",
    "plavix": "clopidogrel",
    # the same drug under its other international name (UK / Pakistan name first)
    "albuterol": "salbutamol",
    "ventolin": "salbutamol",
    "glyburide": "glibenclamide",
    "daonil": "glibenclamide",
    "rifampin": "rifampicin",
    "valproic acid": "valproate",
    "divalproex": "valproate",
    "nitroglycerin": "glyceryl trinitrate",
    "cyclosporine": "ciclosporin",
    "cyclosporin": "ciclosporin",
    "acetylsalicylic acid": "aspirin",
    "chlortalidone": "chlorthalidone",
    "sulfamethoxazole and trimethoprim": "co trimoxazole",
    "trimethoprim sulfamethoxazole": "co trimoxazole",
    "amoxicillin and clavulanate": "amoxicillin clavulanate",
    "amoxicillin clavulanic acid": "amoxicillin clavulanate",
    "co amoxiclav": "amoxicillin clavulanate",
    "penicillin v": "penicillin",
    "phenoxymethylpenicillin": "penicillin",
    # more well-known brands, so a medicine written as a brand is a drug the check knows (an unknown
    # name is reported as "not checked", which is honest but noisy for a name everyone recognises)
    "tylenol": "paracetamol",
    "naprosyn": "naproxen",
    "synflex": "naproxen",
    "celebrex": "celecoxib",
    "mobic": "meloxicam",
    "cataflam": "diclofenac",
    "flagyl": "metronidazole",
    "zinnat": "cefuroxime",
    "rocephin": "ceftriaxone",
    "amaryl": "glimepiride",
    "diamicron": "gliclazide",
    "januvia": "sitagliptin",
    "jardiance": "empagliflozin",
    "forxiga": "dapagliflozin",
    "actos": "pioglitazone",
    "concor": "bisoprolol",
    "tenormin": "atenolol",
    "lopressor": "metoprolol",
    "inderal": "propranolol",
    "tritace": "ramipril",
    "diovan": "valsartan",
    "micardis": "telmisartan",
    "aldactone": "spironolactone",
    "cordarone": "amiodarone",
    "xarelto": "rivaroxaban",
    "eliquis": "apixaban",
    "crestor": "rosuvastatin",
    "controloc": "pantoprazole",
    "pantoloc": "pantoprazole",
    "motilium": "domperidone",
    "maxolon": "metoclopramide",
    "pepcid": "famotidine",
    "telfast": "fexofenadine",
    "singulair": "montelukast",
    "medrol": "methylprednisolone",
    "zoloft": "sertraline",
    "prozac": "fluoxetine",
    "lexapro": "escitalopram",
    "cipralex": "escitalopram",
    "xanax": "alprazolam",
    "valium": "diazepam",
    "ativan": "lorazepam",
    "rivotril": "clonazepam",
    "tegretol": "carbamazepine",
    "depakine": "valproate",
    "lamictal": "lamotrigine",
    "keppra": "levetiracetam",
    "synthroid": "levothyroxine",
    "eltroxin": "levothyroxine",
    "euthyrox": "levothyroxine",
    "zyloric": "allopurinol",
    "viagra": "sildenafil",
    "cialis": "tadalafil",
    "flomax": "tamsulosin",
    "proscar": "finasteride",
}

# Counter-ions and release forms written after a drug's name ("metformin hydrochloride", "losartan
# potassium", "diclofenac sodium", "metformin xr"): the drug is the rest.
SALT_WORDS = frozenset(
    {
        "hydrochloride", "hcl", "hydrobromide", "besylate", "besilate", "maleate", "tartrate",
        "succinate", "mesylate", "mesilate", "sulfate", "sulphate", "phosphate", "citrate",
        "fumarate", "acetate", "bromide", "dihydrate", "monohydrate", "trihydrate", "anhydrous",
        "medoxomil", "axetil", "pivoxil", "sodium", "potassium", "calcium", "carbonate",
        "erbumine", "etexilate", "tromethamine", "proxetil", "decanoate", "lactate",
        "dihydrochloride", "hemihydrate", "sesquihydrate", "tosylate", "bitartrate",
        # a plain salt or mineral is not a drug name by itself: "potassium chloride" stays whole
        "chloride", "bicarbonate", "oxide", "hydroxide", "nitrate", "gluconate",
    }
)  # fmt: skip
_FORM_WORDS = frozenset(
    {"mg", "mcg", "g", "ml", "iu", "tab", "tablet", "tablets", "cap", "capsule", "xr", "sr", "er",
     "cr", "mr", "retard", "syp", "syrup", "susp", "suspension", "inj", "injection", "drops",
     "ointment", "cream", "gel", "oral", "dispersible", "chewable"}
)  # fmt: skip

# group -> members (generics). An allergy to a group name or to any member reaches the others.
ALLERGY_GROUPS: dict[str, frozenset[str]] = {
    "penicillins": frozenset(
        {
            "penicillin",
            "amoxicillin",
            "amoxicillin clavulanate",
            "ampicillin",
            "flucloxacillin",
            "piperacillin",
            "cloxacillin",
        }
    ),
    "cephalosporins": frozenset(
        {"cefuroxime", "cefixime", "ceftriaxone", "cephalexin", "cefaclor", "cefpodoxime"}
    ),
    "sulfonamides": frozenset({"sulfa", "sulfamethoxazole", "co trimoxazole", "sulfasalazine"}),
    "nsaids": frozenset(
        {"nsaid", "ibuprofen", "diclofenac", "naproxen", "mefenamic acid", "aspirin", "ketorolac"}
    ),
    "macrolides": frozenset({"macrolide", "azithromycin", "clarithromycin", "erythromycin"}),
    "fluoroquinolones": frozenset(
        {"fluoroquinolone", "ciprofloxacin", "levofloxacin", "ofloxacin", "moxifloxacin"}
    ),
}
# Alternate names an allergy is recorded under, as written -> the group it means.
ALLERGY_GROUP_ALIASES: dict[str, str] = {
    "penicillins": "penicillins",
    "penicillin": "penicillins",
    "beta lactam": "penicillins",
    "sulfa drugs": "sulfonamides",
    "sulfa": "sulfonamides",
    "sulpha": "sulfonamides",
    "sulphonamides": "sulfonamides",
    "sulfonamides": "sulfonamides",
    "nsaids": "nsaids",
    "nsaid": "nsaids",
    "cephalosporin": "cephalosporins",
    "cephalosporins": "cephalosporins",
    "macrolide": "macrolides",
    "macrolides": "macrolides",
    "quinolones": "fluoroquinolones",
    "fluoroquinolones": "fluoroquinolones",
}
# A cross-reactivity worth saying out loud (a note, never a verdict).
CROSS_REACTIVITY_NOTE = {
    ("penicillins", "cephalosporins"): "Cross-reactivity between penicillins and cephalosporins is "
    "possible; check the reaction history.",
}

# ── interactions: unordered pair of generics -> (severity, text) ─────────
_INTERACTIONS: list[tuple[str, str, str, str]] = [
    (
        "warfarin",
        "aspirin",
        "critical",
        "Warfarin with aspirin raises the risk of bleeding.",
    ),
    (
        "warfarin",
        "ibuprofen",
        "critical",
        "Warfarin with ibuprofen raises the risk of bleeding.",
    ),
    (
        "warfarin",
        "diclofenac",
        "critical",
        "Warfarin with diclofenac raises the risk of bleeding.",
    ),
    (
        "warfarin",
        "ciprofloxacin",
        "warning",
        "Ciprofloxacin can raise the effect of warfarin; the INR may rise.",
    ),
    (
        "warfarin",
        "co trimoxazole",
        "critical",
        "Co-trimoxazole can strongly raise the effect of warfarin; the INR may rise.",
    ),
    (
        "simvastatin",
        "clarithromycin",
        "critical",
        "Clarithromycin raises simvastatin levels; muscle injury (rhabdomyolysis) risk.",
    ),
    (
        "simvastatin",
        "amlodipine",
        "warning",
        "Amlodipine raises simvastatin levels; limit the simvastatin dose.",
    ),
    (
        "atorvastatin",
        "clarithromycin",
        "warning",
        "Clarithromycin raises atorvastatin levels; watch for muscle symptoms.",
    ),
    (
        "lisinopril",
        "ibuprofen",
        "warning",
        "NSAIDs can blunt an ACE inhibitor and strain the kidneys.",
    ),
    (
        "losartan",
        "ibuprofen",
        "warning",
        "NSAIDs can blunt an angiotensin blocker and strain the kidneys.",
    ),
    (
        "lisinopril",
        "losartan",
        "warning",
        "An ACE inhibitor with an angiotensin blocker raises the risk of high potassium and kidney injury.",
    ),
    (
        "clopidogrel",
        "omeprazole",
        "warning",
        "Omeprazole can reduce the effect of clopidogrel.",
    ),
    (
        "digoxin",
        "clarithromycin",
        "critical",
        "Clarithromycin can raise digoxin levels to a toxic range.",
    ),
    (
        "metformin",
        "ciprofloxacin",
        "warning",
        "Fluoroquinolones can disturb blood sugar in people taking diabetes medicines.",
    ),
    (
        "aspirin",
        "ibuprofen",
        "warning",
        "Ibuprofen can reduce the heart-protective effect of low-dose aspirin.",
    ),
    (
        "furosemide",
        "lisinopril",
        "warning",
        "A loop diuretic with an ACE inhibitor can drop blood pressure and affect the kidneys.",
    ),
]
INTERACTIONS: dict[frozenset[str], tuple[str, str]] = {
    frozenset({a, b}): (severity, text) for a, b, severity, text in _INTERACTIONS
}

# ── lab tests ────────────────────────────────────────────────────────────
# canonical name -> the spellings reports use (normalized with `normalize_name`).
TEST_ALIASES: dict[str, tuple[str, ...]] = {
    "HbA1c": (
        "hba1c",
        "hb a1c",
        "a1c",
        "glycosylated haemoglobin",
        "glycosylated hemoglobin",
        "glycated haemoglobin",
        "glycated hemoglobin",
        "glycohemoglobin",
    ),
    "Calcium": ("calcium", "serum calcium", "total calcium", "ca"),
    "Creatinine": ("creatinine", "serum creatinine", "s creatinine"),
    "Glucose (fasting)": (
        "fasting blood sugar",
        "fasting glucose",
        "fasting blood glucose",
        "fbs",
        "fbg",
        "glucose fasting",
    ),
    "Glucose (random)": ("random blood sugar", "random glucose", "rbs", "blood sugar random"),
    "Hemoglobin": ("hemoglobin", "haemoglobin", "hb", "hgb"),
    "Total cholesterol": ("total cholesterol", "cholesterol", "cholesterol total", "t cholesterol"),
    "LDL cholesterol": ("ldl", "ldl cholesterol", "ldl c", "low density lipoprotein"),
    "HDL cholesterol": ("hdl", "hdl cholesterol", "hdl c", "high density lipoprotein"),
    "Triglycerides": ("triglycerides", "triglyceride", "tg"),
    "ALT": ("alt", "sgpt", "alanine aminotransferase"),
    "AST": ("ast", "sgot", "aspartate aminotransferase"),
    "Potassium": ("potassium", "serum potassium", "k"),
    "Sodium": ("sodium", "serum sodium", "na"),
    "TSH": ("tsh", "thyroid stimulating hormone"),
    "Urea": ("urea", "blood urea", "serum urea"),
    "Uric acid": ("uric acid", "serum uric acid"),
    "Platelets": ("platelets", "platelet count", "plt"),
    "WBC": ("wbc", "white blood cells", "total leucocyte count", "tlc", "white cell count"),
}
_TEST_LOOKUP = {
    normalize_name(alias): canon for canon, names in TEST_ALIASES.items() for alias in names
}
_TEST_LOOKUP.update({normalize_name(canon): canon for canon in TEST_ALIASES})


# A doctor asks for "the lipids" or "kidney function", not for a test: these words name several.
TEST_GROUPS: dict[str, tuple[str, ...]] = {
    "lipid": ("LDL cholesterol", "HDL cholesterol", "Total cholesterol", "Triglycerides"),
    "lipids": ("LDL cholesterol", "HDL cholesterol", "Total cholesterol", "Triglycerides"),
    "lipid panel": ("LDL cholesterol", "HDL cholesterol", "Total cholesterol", "Triglycerides"),
    "lipid profile": ("LDL cholesterol", "HDL cholesterol", "Total cholesterol", "Triglycerides"),
    "sugar": ("HbA1c", "Glucose (fasting)", "Glucose (random)"),
    "blood sugar": ("HbA1c", "Glucose (fasting)", "Glucose (random)"),
    "glucose": ("HbA1c", "Glucose (fasting)", "Glucose (random)"),
    "kidney": ("Creatinine", "Urea", "Uric acid"),
    "kidney function": ("Creatinine", "Urea", "Uric acid"),
    "renal": ("Creatinine", "Urea", "Uric acid"),
    "liver": ("ALT", "AST"),
    "liver function": ("ALT", "AST"),
    "lft": ("ALT", "AST"),
    "thyroid": ("TSH",),
    "cbc": ("Hemoglobin", "WBC", "Platelets"),
    "blood count": ("Hemoglobin", "WBC", "Platelets"),
    "full blood count": ("Hemoglobin", "WBC", "Platelets"),
    "electrolytes": ("Sodium", "Potassium", "Calcium"),
    "cholesterol": ("LDL cholesterol", "HDL cholesterol", "Total cholesterol", "Triglycerides"),
    "anemia": ("Hemoglobin",),
    "anaemia": ("Hemoglobin",),
}


def test_group(name: str | None) -> frozenset[str] | None:
    """The canonical tests a group word stands for ("lipid panel"), else `None`."""
    group = TEST_GROUPS.get(normalize_name(name))
    return frozenset(group) if group else None


def canonical_test(name: str | None) -> str | None:
    """The canonical test name for how a report wrote it, or `None` (an unknown test is simply
    not trended; its latest value is still listed as written)."""
    return _TEST_LOOKUP.get(normalize_name(name))


def canonical_drug(name: str | None) -> str:
    """The generic name for a medicine as written ("Glucophage 500mg" -> "metformin"). The strength
    is dropped; an unknown name comes back normalized, never mapped to something else."""
    text = normalize_name(name)
    # drop strength / form words so "metformin 500 mg tablet" matches
    words = [
        w
        for w in text.split()
        if not re.fullmatch(r"\d+(mg|mcg|g|ml|iu)?", w) and w not in _FORM_WORDS
    ]
    # and the salt after the drug ("losartan potassium"), unless that would leave nothing
    base = [w for w in words if w not in SALT_WORDS] or words
    for candidate in (" ".join(words), " ".join(base)):
        if candidate in DRUG_ALIASES:
            return DRUG_ALIASES[candidate]
    return " ".join(base)


# ── FAQ (answered from a tool result, so the wording is checked like any other) ──
FAQ: list[dict[str, str]] = [
    {
        "id": "consent-control",
        "question": "How does the patient control who sees their record?",
        "answer": (
            "The patient chooses which sections of the record a doctor or clinic may see (basics, "
            "allergies, conditions, medicines, prescriptions, lab reports, visits) and for how long "
            "(24 hours, 7 days, 30 days, or until revoked). The patient can revoke at any time and "
            "sees every read in an access log."
        ),
    },
    {
        "id": "consent-sections",
        "question": "Why can I not see a section of this patient's record?",
        "answer": (
            "A section the patient has not shared is not shown. It is marked as not shared, which "
            "is different from having nothing on file."
        ),
    },
    {
        "id": "documents-review",
        "question": "Are uploaded documents verified?",
        "answer": (
            "A patient's uploaded document is read by a program and appears in the record only "
            "after the patient reviews and confirms it. It is labelled as read by a program and "
            "confirmed by the patient, not as a clinician's entry."
        ),
    },
    {
        "id": "ai-limits",
        "question": "What can the Doctor Assistant do?",
        "answer": (
            "It summarises and answers questions from the records this patient has shared with you. "
            "It does not diagnose, does not recommend doses, and says so when something is not in "
            "the records. Interaction checks use a curated table and what FDA drug labels say, and "
            "allergy-group checks use a small table; none of them is a complete check."
        ),
    },
]


# ── care gaps: routine checks a stated condition usually implies ─────────
# Common monitoring defaults, NOT a diagnosis and NOT an order: the page says so and the doctor
# decides. `words` are matched against the normalised names of the conditions the record states.
@dataclass(frozen=True)
class CareRule:
    words: tuple[str, ...]
    test: str  # a canonical name from TEST_ALIASES
    interval_days: int
    reason: str


CARE_RULES: tuple[CareRule, ...] = (
    CareRule(("diabetes", "diabetic"), "HbA1c", 90, "diabetes"),
    CareRule(("diabetes", "diabetic"), "LDL cholesterol", 365, "diabetes"),
    CareRule(
        ("diabetes", "diabetic", "hypertension", "high blood pressure"),
        "Creatinine",
        365,
        "diabetes or hypertension",
    ),
    CareRule(("hypertension", "high blood pressure"), "Potassium", 365, "hypertension"),
)

# ── questions the doctor may want to put to the patient (never a diagnosis or a dose) ────────
QUESTIONS_BY_TEST: dict[str, str] = {
    "HbA1c": "Ask about missed doses, diet changes and symptoms of high blood sugar.",
    "LDL cholesterol": "Ask about adherence to cholesterol medicine and recent diet changes.",
    "Calcium": "Ask about symptoms linked to a low calcium reading, such as cramps or tingling.",
    "Creatinine": "Ask about urine changes, swelling and any new medicines or painkillers.",
    "Potassium": "Ask about new medicines, diet changes and any muscle weakness.",
    "Hemoglobin": "Ask about tiredness, breathlessness and any bleeding.",
}
QUESTION_GENERIC_TEST = "Ask whether anything has changed since {test} was last measured."
QUESTION_ALLERGY = "Confirm that the recorded allergy and its reaction are still accurate."
QUESTION_CONFLICT = "Check with the patient before continuing the medicine that matches an allergy."
QUESTION_INTERACTION = "Ask which of the interacting medicines the patient is actually taking."
QUESTION_LABEL_MENTIONS = (
    "Ask how the patient takes the medicines named under FDA label mentions to review, "
    "and whether they are taken together."
)
QUESTION_GAP = "Offer to repeat {test}: it looks overdue."
QUESTION_SINCE = "Go through the results and prescriptions added since the last visit."
QUESTION_ADHERENCE = (
    "Ask how the patient is taking the current medicines (doses, missed doses, side effects)."
)
