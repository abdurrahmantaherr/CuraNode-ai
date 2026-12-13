"""Reading interaction mentions out of FDA drug-label text (BUILD time only).

The runtime never imports this module: `backend/ops/scripts/build_label_interactions.py` uses it
once to turn the "Drug Interactions" section of each drug's FDA label (openFDA, CC0) into the small
JSON snapshot `assistant/datasets/fda_label_interactions.json`, which `interactions.py` reads.

What it produces is a LIST OF MENTIONS, not a verdict: "the FDA label for A mentions B in its
drug-interactions section", with the label's own sentence as the evidence. A label gives no severity
score and a free-text section is not a pair table, so nothing here says an interaction is serious,
is certain, or is absent. Rules that keep it honest:

- Only sentences that SAY something are kept. A reassurance ("no clinically significant
  interaction", "did not alter") is dropped rather than turned into a warning, and a sentence that
  contains a phrase the assistant must never write ("no known interactions", "safe to prescribe")
  is dropped too.
- A drug is found by name (generic, the US spelling of it, or a known brand). A CLASS word in the
  text ("NSAIDs", "ACE inhibitors") reaches the members of that class listed in `CLASSES`, and the
  mention says it came through the class. The class lists are curated, short and unambiguous (no
  CYP-enzyme classes: which drug is a "strong CYP3A4 inhibitor" is a judgement for a pharmacist).
- A label's own class is never reported against itself.
- The quote is the label's sentence (or a window of it around the mention), with section numbers
  and bracketed cross-references removed, whitespace collapsed and double quotes turned into single
  ones, so it can be shown between quotation marks and still be found word for word in a tool
  result.
"""

from __future__ import annotations

import random
import re
import unicodedata
from dataclasses import dataclass

from app.assistant import knowledge as kb

# ── the drugs read and matched (canonical names, as `knowledge.canonical_drug` returns them) ──
# fmt: off
DRUGS: tuple[str, ...] = (
    # heart and blood pressure
    "amlodipine", "nifedipine", "diltiazem", "verapamil", "felodipine", "lisinopril", "enalapril",
    "ramipril", "captopril", "perindopril", "benazepril", "losartan", "valsartan", "telmisartan",
    "irbesartan", "candesartan", "olmesartan", "atenolol", "bisoprolol", "metoprolol",
    "carvedilol", "propranolol", "nebivolol", "hydrochlorothiazide", "chlorthalidone",
    "indapamide", "furosemide", "torsemide", "bumetanide", "spironolactone", "eplerenone",
    "amiloride", "triamterene", "digoxin", "amiodarone", "isosorbide mononitrate",
    "isosorbide dinitrate", "glyceryl trinitrate", "hydralazine", "methyldopa", "clonidine",
    "doxazosin", "prazosin", "ranolazine",
    # blood thinners, platelets, lipids
    "warfarin", "rivaroxaban", "apixaban", "dabigatran", "enoxaparin", "aspirin", "clopidogrel",
    "ticagrelor", "prasugrel", "atorvastatin", "rosuvastatin", "simvastatin", "pravastatin",
    "lovastatin", "ezetimibe", "fenofibrate", "gemfibrozil",
    # diabetes
    "metformin", "glimepiride", "gliclazide", "glipizide", "glibenclamide", "pioglitazone",
    "sitagliptin", "linagliptin", "saxagliptin", "empagliflozin", "dapagliflozin", "canagliflozin",
    "repaglinide", "liraglutide", "semaglutide",
    # stomach
    "omeprazole", "esomeprazole", "pantoprazole", "lansoprazole", "rabeprazole", "famotidine",
    "metoclopramide", "ondansetron", "domperidone", "sucralfate", "loperamide",
    # pain
    "paracetamol", "ibuprofen", "naproxen", "diclofenac", "ketorolac", "celecoxib", "meloxicam",
    "indomethacin", "mefenamic acid", "tramadol", "codeine", "morphine", "oxycodone", "tapentadol",
    "fentanyl", "gabapentin", "pregabalin",
    # infections
    "amoxicillin", "amoxicillin clavulanate", "ampicillin", "flucloxacillin", "cefuroxime",
    "cefixime", "ceftriaxone", "cephalexin", "cefpodoxime", "azithromycin", "clarithromycin",
    "erythromycin", "doxycycline", "minocycline", "tetracycline", "ciprofloxacin", "levofloxacin",
    "moxifloxacin", "ofloxacin", "metronidazole", "tinidazole", "nitrofurantoin", "co trimoxazole",
    "trimethoprim", "clindamycin", "linezolid", "rifampicin", "isoniazid", "pyrazinamide",
    "ethambutol", "fluconazole", "ketoconazole", "itraconazole", "voriconazole", "terbinafine",
    "acyclovir", "valacyclovir", "oseltamivir", "ivermectin", "albendazole", "hydroxychloroquine",
    "chloroquine",
    # breathing, allergy, steroids
    "salbutamol", "montelukast", "theophylline", "cetirizine", "loratadine", "fexofenadine",
    "chlorpheniramine", "prednisolone", "prednisone", "dexamethasone", "methylprednisolone",
    "hydrocortisone",
    # mind and nerves
    "sertraline", "fluoxetine", "escitalopram", "citalopram", "paroxetine", "fluvoxamine",
    "venlafaxine", "duloxetine", "mirtazapine", "amitriptyline", "nortriptyline", "trazodone",
    "bupropion", "alprazolam", "diazepam", "lorazepam", "clonazepam", "zolpidem", "haloperidol",
    "risperidone", "olanzapine", "quetiapine", "aripiprazole", "lithium", "carbamazepine",
    "phenytoin", "valproate", "lamotrigine", "levetiracetam", "topiramate", "phenobarbital",
    "sumatriptan", "donepezil",
    # hormones, joints, immune, urology, bones
    "levothyroxine", "methimazole", "allopurinol", "colchicine", "febuxostat", "methotrexate",
    "azathioprine", "tacrolimus", "ciclosporin", "sildenafil", "tadalafil", "tamsulosin",
    "finasteride", "alendronate", "tamoxifen", "tranexamic acid",
)
# fmt: on

# Drugs with no label in the US system (so there is nothing to read), kept as names to MATCH.
NO_US_LABEL = frozenset({"gliclazide", "flucloxacillin", "domperidone"})

# The name the FDA labels use, where it differs from the name used here.
US_NAMES: dict[str, str] = {
    "paracetamol": "acetaminophen",
    "salbutamol": "albuterol",
    "glibenclamide": "glyburide",
    "rifampicin": "rifampin",
    "valproate": "valproic acid",
    "co trimoxazole": "sulfamethoxazole and trimethoprim",
    "glyceryl trinitrate": "nitroglycerin",
    "ciclosporin": "cyclosporine",
    "amoxicillin clavulanate": "amoxicillin and clavulanate",
    "lithium": "lithium carbonate",
    "chlorthalidone": "chlorthalidone",
}

# Other spellings a label uses for the same drug.
_EXTRA_FORMS: dict[str, tuple[str, ...]] = {
    "aspirin": ("acetylsalicylic acid",),
    "valproate": ("valproic acid", "divalproex", "valproate sodium"),
    "lithium": ("lithium carbonate",),
    "co trimoxazole": (
        "sulfamethoxazole and trimethoprim",
        "trimethoprim and sulfamethoxazole",
        "trimethoprim sulfamethoxazole",
    ),
    "amoxicillin clavulanate": ("amoxicillin and clavulanate", "amoxicillin clavulanic acid"),
    "glyceryl trinitrate": ("nitroglycerin",),
    "ciclosporin": ("cyclosporine", "cyclosporin"),
    "paracetamol": ("acetaminophen",),
    "salbutamol": ("albuterol",),
    "glibenclamide": ("glyburide",),
    "rifampicin": ("rifampin",),
    "chlorthalidone": ("chlortalidone",),
}

# ── drug classes a label names instead of a drug ─────────────────────────────────────────────
# (display name, patterns that find the class in text, members). Curated and short on purpose.
_ACE = ("lisinopril", "enalapril", "ramipril", "captopril", "perindopril", "benazepril")
_ARB = ("losartan", "valsartan", "telmisartan", "irbesartan", "candesartan", "olmesartan")
_LOOP = ("furosemide", "torsemide", "bumetanide")
_THIAZIDE = ("hydrochlorothiazide", "chlorthalidone", "indapamide")
_K_SPARING = ("spironolactone", "eplerenone", "amiloride", "triamterene")


@dataclass(frozen=True)
class DrugClass:
    name: str
    pattern: re.Pattern[str]
    members: tuple[str, ...]


def _cls(name: str, pattern: str, members: tuple[str, ...]) -> DrugClass:
    # never inside a longer word or a hyphenated one ("17-hydroxy-corticosteroid" is a lab test)
    return DrugClass(name, re.compile(r"(?<![\w-])(?:" + pattern + ")", re.IGNORECASE), members)


CLASSES: tuple[DrugClass, ...] = (
    _cls(
        "NSAIDs",
        r"\bnsaids?\b|non[\s-]?steroidal\s+anti[\s-]?inflammatory",
        (
            "ibuprofen",
            "naproxen",
            "diclofenac",
            "ketorolac",
            "celecoxib",
            "meloxicam",
            "indomethacin",
            "mefenamic acid",
        ),
    ),
    _cls(
        "ACE inhibitors",
        r"\bace[\s-]+inhibitors?\b|angiotensin[\s-]+converting[\s-]+enzyme\s+inhibitors?",
        _ACE,
    ),
    _cls(
        "angiotensin receptor blockers",
        r"angiotensin[\s-]+(?:ii[\s-]+)?receptor\s+(?:blockers?|antagonists?)|\barbs\b",
        _ARB,
    ),
    _cls(
        "statins",
        r"\bstatins?\b|hmg[\s-]?coa\s+reductase\s+inhibitors?",
        ("atorvastatin", "rosuvastatin", "simvastatin", "pravastatin", "lovastatin"),
    ),
    _cls(
        "beta blockers",
        r"\bbeta[\s-]*blockers?\b|\bbeta[\s-]+adrenergic\s+(?:blocking|antagonists?|blockers?)",
        ("atenolol", "bisoprolol", "metoprolol", "carvedilol", "propranolol", "nebivolol"),
    ),
    _cls("thiazide diuretics", r"\bthiazides?\b|thiazide[\s-]+(?:type\s+)?diuretics?", _THIAZIDE),
    _cls("loop diuretics", r"\bloop\s+diuretics?\b", _LOOP),
    _cls(
        "potassium-sparing diuretics",
        r"potassium[\s-]+sparing\s+(?:diuretics?|agents?)",
        _K_SPARING,
    ),
    _cls(
        "diuretics",
        # "diuretics" or "diuretic drugs", never "diuretic therapy" (that describes a patient)
        r"(?<!thiazide )(?<!thiazide-)(?<!loop )(?<!sparing )\bdiuretics\b"
        r"|\bdiuretic\s+(?:drugs?|agents?|medications?)\b",
        _THIAZIDE + _LOOP + _K_SPARING,
    ),
    _cls(
        "calcium channel blockers",
        r"calcium[\s-]+channel[\s-]+(?:blockers?|antagonists?)",
        ("amlodipine", "nifedipine", "diltiazem", "verapamil", "felodipine"),
    ),
    _cls(
        "fluoroquinolones",
        r"\bfluoroquinolones?\b|\bquinolones?\b",
        ("ciprofloxacin", "levofloxacin", "moxifloxacin", "ofloxacin"),
    ),
    _cls(
        "macrolides",
        r"\bmacrolides?\b",
        ("azithromycin", "clarithromycin", "erythromycin"),
    ),
    _cls(
        "tetracyclines",
        r"\btetracyclines?\b",
        ("doxycycline", "minocycline", "tetracycline"),
    ),
    _cls(
        "azole antifungals",
        r"\bazole\s+antifungals?\b|\bantifungal\s+azoles?\b",
        ("fluconazole", "ketoconazole", "itraconazole", "voriconazole"),
    ),
    _cls(
        "benzodiazepines",
        r"\bbenzodiazepines?\b",
        ("alprazolam", "diazepam", "lorazepam", "clonazepam"),
    ),
    _cls(
        "opioids",
        r"\bopioids?\b|\bopiates?\b",
        ("morphine", "oxycodone", "tramadol", "codeine", "tapentadol", "fentanyl"),
    ),
    _cls(
        "coumarin anticoagulants",
        r"\bcoumarin(?:[\s-]+(?:type|derivative))?s?(?:[\s-]+anti[\s-]?coagulants?)?\b"
        r"|\bvitamin\s+k\s+antagonists?\b",
        ("warfarin",),
    ),
    _cls(
        "oral anticoagulants",
        r"\boral\s+anti[\s-]?coagulants?\b",
        ("warfarin", "rivaroxaban", "apixaban", "dabigatran"),
    ),
    _cls(
        "anticoagulants",
        # "anticoagulants", never "anticoagulant activity" (an effect, not a class of drugs), and
        # not the narrower "coumarin" / "oral" kinds, which have their own entries
        r"(?<!coumarin )(?<!coumarin-type )(?<!oral )"
        r"(?:\banti[\s-]?coagulants\b|\banti[\s-]?coagulant\s+(?:drugs?|agents?|medications?|therapy)\b)",
        ("warfarin", "rivaroxaban", "apixaban", "dabigatran", "enoxaparin"),
    ),
    _cls(
        "antiplatelet drugs",
        r"\banti[\s-]?platelets\b|\banti[\s-]?platelet\s+(?:agents?|drugs?|medications?)\b",
        ("aspirin", "clopidogrel", "ticagrelor", "prasugrel"),
    ),
    _cls(
        "SSRIs",
        r"\bssris?\b|selective\s+serotonin\s+reuptake\s+inhibitors?",
        ("sertraline", "fluoxetine", "escitalopram", "citalopram", "paroxetine", "fluvoxamine"),
    ),
    _cls(
        "proton pump inhibitors",
        r"proton[\s-]+pump[\s-]+inhibitors?|\bppis?\b",
        ("omeprazole", "esomeprazole", "pantoprazole", "lansoprazole", "rabeprazole"),
    ),
    _cls(
        "corticosteroids",
        r"\bcorticosteroids\b|\bglucocorticoids\b"
        r"|\b(?:corticosteroid|glucocorticoid)\s+(?:drugs?|agents?|medications?|therapy)\b",
        ("prednisolone", "prednisone", "dexamethasone", "methylprednisolone", "hydrocortisone"),
    ),
    _cls(
        "sulfonylureas",
        r"\bsulfonylureas?\b|\bsulphonylureas?\b",
        ("glimepiride", "gliclazide", "glipizide", "glibenclamide"),
    ),
    _cls(
        "cephalosporins",
        r"\bcephalosporins?\b",
        ("cefuroxime", "cefixime", "ceftriaxone", "cephalexin", "cefpodoxime"),
    ),
)


# ── text cleaning ────────────────────────────────────────────────────────────────────────────
_DASHES = dict.fromkeys(map(ord, "‐‑‒–—―−﹣－"), "-")
_BRACKETS = re.compile(r"\[[^\]]{0,200}\]")
_SECTION_REFS = re.compile(
    r"\((?:see\s+)?(?:also\s+)?(?:sections?\s+)?\d+(?:\.\d+)*(?:\s*(?:,|and|-)\s*\d+(?:\.\d+)*)*\)",
    re.IGNORECASE,
)
_SECTION_NUMBER = re.compile(r"(?:(?<=\s)|^)\d{1,2}(?:\.\d{1,2})+\s+(?=[A-Z])")
_HEADER = re.compile(r"^\s*\d{1,2}\s+DRUG INTERACTIONS?\s*", re.IGNORECASE)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z(\[])")
_QUOTES = dict.fromkeys(map(ord, '"“”„‟'), "'")
_BACKSLASH = {92: " "}  # JSON would escape it, and a quote must match its tool result word for word
MIN_SENTENCE = 30
MAX_QUOTE = 420
MAX_CONTEXT_QUOTE = 560  # a quote that must keep the sentences it depends on may be longer


def clean_label_text(raw: str | list[str]) -> str:
    """One string of clean, single-spaced text from a label section (a list of strings in openFDA)."""
    text = " ".join(raw) if isinstance(raw, list) else raw
    text = (
        unicodedata.normalize("NFKC", text)
        .translate(_DASHES)
        .translate(_QUOTES)
        .translate(_BACKSLASH)
    )
    text = _HEADER.sub("", text)
    text = _BRACKETS.sub(" ", text)
    text = _SECTION_REFS.sub(" ", text)
    text = _SECTION_NUMBER.sub(" ", text)
    return " ".join(text.split())


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_END.split(text) if len(s.strip()) >= MIN_SENTENCE]


# A sentence that REASSURES says nothing a doctor should be warned about; it is dropped.
_REASSURING = re.compile(
    r"\bno\s+(?:\w+\s+){0,4}(?:interactions?|effects?|changes?|differences?|alterations?)\b"
    r"|\bno\s+evidence\s+of\b"
    r"|\b(?:did|does|do|was|were|is|are|has|have)\s+not\s+(?:\w+\s+){0,2}"
    r"(?:alter|affect|change|influence|result in|have an effect)\w*"
    r"|\bwithout\s+(?:\w+\s+){0,6}(?:effect|change|interaction)s?\b"
    r"|\bnot\s+(?:expected|anticipated|likely)\s+to\b"
    r"|\bno\s+(?:dose|dosage)\s+(?:adjustment|change)s?\b"
    r"|\bnot\s+(?:clinically\s+)?(?:significant|relevant)\b"
    r"|\b(?:can|may|could)\s+be\s+(?:safely\s+)?(?:co-?)?administered\s+with\b"
    # a laboratory-test artefact is not a drug interaction ("false-positive screening tests")
    r"|\bfalse[\s-]?positive\b|\bimmunoassay\b|\bporter[\s-]?silber\b",
    re.IGNORECASE,
)
# A sentence that lists the drugs a study used together, followed by the sentence that says the
# study found nothing: the list is part of the reassurance.
_STUDY_LIST = re.compile(
    r"clinical\s+(?:studies|trials)|(?:concomitantly|simultaneously)\s+used"
    r"|used\s+(?:concomitantly|simultaneously)|(?:was|were)\s+(?:co-?)?administered",
    re.IGNORECASE,
)
_REASSURING_START = re.compile(
    r"^(?:there\s+(?:was|were|is|are)\s+no\b|no\s+(?:clinically|evidence|significant|adverse|interaction)"
    r"|however,?\s+no\b|these\s+(?:studies|trials|data|results)\b)",
    re.IGNORECASE,
)
_FORBIDDEN = tuple(p.casefold() for p in kb.FORBIDDEN_PHRASES)


def is_dropped(sentence: str) -> bool:
    """A reassurance, or a sentence containing a phrase the assistant must never write."""
    lowered = sentence.casefold()
    return bool(_REASSURING.search(sentence)) or any(p in lowered for p in _FORBIDDEN)


# ── finding drugs ────────────────────────────────────────────────────────────────────────────
def _form_pattern(form: str) -> str:
    return re.escape(form).replace(r"\ ", r"[\s-]+")


def _forms_of(drug: str) -> set[str]:
    forms = {drug, US_NAMES.get(drug, drug), *_EXTRA_FORMS.get(drug, ())}
    forms |= {alias for alias, generic in kb.DRUG_ALIASES.items() if generic == drug}
    return {f for f in forms if len(f) >= 4}


_DRUG_PATTERNS: dict[str, re.Pattern[str]] = {
    drug: re.compile(
        r"(?<![A-Za-z0-9])(?:"
        + "|".join(_form_pattern(f) for f in sorted(_forms_of(drug), key=len, reverse=True))
        + r")(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    for drug in DRUGS
}


@dataclass(frozen=True)
class MinedMention:
    label_of: str
    other: str
    via_class: str  # "" when the drug is named
    quote: str


def _window(sentence: str, start: int, end: int, *, from_start: bool = False) -> str:
    """The sentence, or when it is long a window of it that still contains [start, end). With
    `from_start` the window begins at the start when the mention fits there (the opening is the
    context a short "Examples: ..." sentence needs)."""
    limit = MAX_CONTEXT_QUOTE if from_start else MAX_QUOTE
    if len(sentence) <= limit:
        return sentence
    lo = max(0, (start + end) // 2 - limit // 2)
    if from_start and end <= limit - 20:
        lo = 0
    hi = min(len(sentence), lo + limit)
    lo = max(0, hi - limit)
    if lo > 0:
        space = sentence.find(" ", lo)
        if 0 <= space < start:
            lo = space + 1
    if hi < len(sentence):
        space = sentence.rfind(" ", end, hi)
        if space > end:
            hi = space
    text = sentence[lo:hi].strip()
    return ("..." if lo > 0 else "") + text + ("..." if hi < len(sentence) else "")


_CUES = re.compile(
    r"contraindicat|avoid|increas|decreas|reduc|inhibit|induc|concomitant|co-?administ|monitor|"
    r"toxic|level|concentration|exposure|\bauc\b|risk|bleed|hypoglyc|hyperkal|not recommended",
    re.IGNORECASE,
)


_TABLE_TOKEN = re.compile(r"^(?:NA|N/A|[<>~]?\d[\d.,]*%?(?:-\d[\d.,]*%?)?)$", re.IGNORECASE)
# A heading the label's markup left in front of a sentence ("Drug Interactions ACE-inhibitors: ...").
# Only when a new capitalised phrase or a colon follows: "Drug Interactions with Other Drugs that ..."
# is a sentence, and stripping its first words would leave a fragment.
_HEADING = re.compile(r"^(?i:drug[\s-]+(?:drug\s+)?interactions?)(?:\s*:\s*|\s+(?=[A-Z]))")
# A sentence that only makes sense after the one before it ("Examples: thiazides, ...").
_NEEDS_CONTEXT = re.compile(
    r"^(?:examples?|these|this|such|including|for example|e\.g\.|(?:when|if)\s+such)\b",
    re.IGNORECASE,
)


def looks_like_table(text: str) -> bool:
    """A table the label's markup flattened into one run of words ("Captopril 58% 39%
    Clarithromycin NA 70% ..."): its figures are not a sentence and are never quoted."""
    words = text.split()
    if text.lstrip().casefold().startswith("table "):
        return True
    figures = sum(1 for w in words if _TABLE_TOKEN.match(w))
    # "NA" and several percentages in one run are a table's cells, not a sentence's numbers
    cells = sum(1 for w in words if w.upper() in {"NA", "N/A"} or w.endswith("%"))
    return (len(words) >= 10 and figures / len(words) >= 0.2) or cells >= 3


def _strip_heading(sentence: str) -> str:
    return _HEADING.sub("", sentence).strip()


def _score(quote: str, direct: bool, table: bool) -> tuple[int, int, int, int]:
    """Higher is better: a drug NAMED beats a class (even when it sits in a table), then a real
    sentence beats a table, then more cue words, then a length near 200."""
    return (
        1 if direct else 0,
        0 if table else 1,
        min(len(_CUES.findall(quote)), 4),
        -abs(len(quote) - 200),
    )


def mine_label(drug: str, text: str) -> list[MinedMention]:
    """The mentions of other drugs in `drug`'s label text: at most one per other drug."""
    best: dict[str, tuple[tuple[int, int, int, int], MinedMention]] = {}
    own_classes = {c.name for c in CLASSES if drug in c.members}
    sentences = [_strip_heading(s) for s in split_sentences(text)]
    for index, sentence in enumerate(sentences):
        if len(sentence) < MIN_SENTENCE or is_dropped(sentence):
            continue
        after = sentences[index + 1] if index + 1 < len(sentences) else ""
        if _STUDY_LIST.search(sentence) and _REASSURING_START.match(after) and is_dropped(after):
            continue
        unit, first, at = sentence, sentence, index
        for _ in range(2):  # up to two sentences of context, only while the opening needs one
            if not (at and _NEEDS_CONTEXT.match(first)):
                break
            before = sentences[at - 1]
            if not before or is_dropped(before) or looks_like_table(before):
                break
            unit, first, at = f"{before} {unit}", before, at - 1
        in_table = looks_like_table(sentence)
        named: set[str] = set()
        for other, pattern in _DRUG_PATTERNS.items():
            if other == drug:
                continue
            match = pattern.search(unit)
            if not match:
                continue
            named.add(other)
            quote = _window(unit, match.start(), match.end(), from_start=unit != sentence)
            _keep(best, drug, other, "", quote, True, in_table)
        for cls in CLASSES:
            if cls.name in own_classes:
                continue
            match = cls.pattern.search(unit)
            if not match:
                continue
            if any(member in named for member in cls.members):
                continue  # the sentence names its own examples: the class is not stretched past them
            quote = _window(unit, match.start(), match.end(), from_start=unit != sentence)
            for other in cls.members:
                if other != drug and other not in named:
                    _keep(best, drug, other, cls.name, quote, False, in_table)
    return [m for _, m in best.values()]


def _keep(best, drug: str, other: str, via: str, quote: str, direct: bool, in_table: bool) -> None:
    table = in_table or looks_like_table(quote)
    score = _score(quote, direct, table)
    current = best.get(other)
    if current is None or score > current[0]:
        # a table is evidence that the label LISTS the drug, but its figures are not quoted
        best[other] = (score, MinedMention(drug, other, via, "" if table else quote))


# ── choosing the label to read ───────────────────────────────────────────────────────────────
_SALT_STRIP = re.compile(r"[^a-z0-9]+")


def generic_key(name: str) -> str:
    """A label's generic name reduced to the drug: salts, strengths and forms removed."""
    text = _SALT_STRIP.sub(" ", unicodedata.normalize("NFKC", name).casefold())
    words = [
        w
        for w in text.split()
        if w not in kb.SALT_WORDS and not re.fullmatch(r"\d+(mg|mcg|g|ml|iu)?", w)
    ]
    return " ".join(words)


@dataclass(frozen=True)
class LabelText:
    drug: str
    effective: str  # YYYY-MM-DD
    set_id: str
    text: str  # cleaned "Drug Interactions" section


def _iso(day: str | None) -> str:
    day = (day or "").strip()
    return f"{day[:4]}-{day[4:6]}-{day[6:8]}" if re.fullmatch(r"\d{8}", day) else ""


def pick_label(results: list[dict], drug: str) -> LabelText | None:
    """The newest single-ingredient label of `drug` that has a drug-interactions section.
    Prescription labels are preferred; an over-the-counter one is used only when no prescription
    label has the section."""
    target = generic_key(US_NAMES.get(drug, drug))
    ranked = sorted(results, key=lambda r: str(r.get("effective_time") or ""), reverse=True)
    fallback: LabelText | None = None
    for result in ranked:
        openfda = result.get("openfda") or {}
        names = openfda.get("generic_name") or []
        if not names or {generic_key(n) for n in names} != {target}:
            continue
        text = clean_label_text(result.get("drug_interactions") or [])
        if len(text) < 80:
            continue
        label = LabelText(
            drug, _iso(result.get("effective_time")), str(result.get("set_id") or ""), text
        )
        if "HUMAN PRESCRIPTION DRUG" in (openfda.get("product_type") or []):
            return label
        fallback = fallback or label
    return fallback


# ── the snapshot ─────────────────────────────────────────────────────────────────────────────
def build_snapshot(labels: dict[str, LabelText], *, built: str, source_note: str) -> dict:
    """The JSON-able snapshot for `interactions.py`: which drugs were read (with their label's date
    and id) and every mention found."""
    mentions: list[list[str]] = []
    for drug in sorted(labels):
        for m in sorted(mine_label(drug, labels[drug].text), key=lambda m: m.other):
            mentions.append([m.label_of, m.other, m.via_class, m.quote])
    return {
        "meta": {
            "source": "FDA drug labels via openFDA (Drug Interactions section)",
            "license": "CC0 1.0 (https://open.fda.gov/license/)",
            "built": built,
            "note": source_note,
            "drugs_read": len(labels),
            "mentions": len(mentions),
        },
        "labels": {
            drug: {"effective": label.effective, "set_id": label.set_id}
            for drug, label in sorted(labels.items())
        },
        "mentions": mentions,
    }


# ── what a pharmacist is asked to review (build time only) ───────────────────────────────────
REVIEW_COLUMNS = (
    "section",
    "row",
    "drug_1",
    "drug_2",
    "how_found",
    "label_date",
    "text",
    "curated_severity",
    "reviewer_decision",
    "reviewer_comment",
)
SECTION_CURATED = "1 Curated pair (has a severity)"
SECTION_NAMED = "2 Label mention, drug named"
SECTION_CLASS = "3 Label mention, reached through a drug class"
_ROW_PREFIX = {SECTION_CURATED: "C", SECTION_NAMED: "N", SECTION_CLASS: "K"}


def csv_safe(cell: str) -> str:
    """A cell Excel will not run as a formula: one that starts with = + - @ (or a tab or return) gets
    a leading apostrophe. The text comes from FDA labels, but a spreadsheet is opened by a person."""
    return "'" + cell if cell[:1] in {"=", "+", "-", "@", "\t", "\r"} else cell


@dataclass(frozen=True)
class ReviewRow:
    section: str
    label_of: str
    other: str
    how: str
    label_date: str
    text: str
    severity: str = ""

    def cells(self, number: int) -> list[str]:
        row_id = f"{_ROW_PREFIX[self.section]}{number:03d}"
        return [
            *map(
                csv_safe,
                (
                    self.section,
                    row_id,
                    self.label_of,
                    self.other,
                    self.how,
                    self.label_date,
                    self.text,
                    self.severity,
                ),
            ),
            "",
            "",
        ]


def _how_found(via_class: str, quote: str) -> str:
    if via_class:
        return f"through the class: {via_class}"
    return "drug named" if quote else "listed in a table (no sentence to quote)"


def _curated_rows(
    snapshot: dict, curated: dict[frozenset[str], tuple[str, str]]
) -> list[ReviewRow]:
    """One row per curated pair: its severity and text, then what the labels say (or that no label
    mentions it, which is the first thing a reviewer should look at)."""
    by_pair: dict[frozenset[str], list[list[str]]] = {}
    for mention in snapshot["mentions"]:
        by_pair.setdefault(frozenset((mention[0], mention[1])), []).append(mention)
    rows = []
    for pair in sorted(curated, key=lambda p: sorted(p)):
        a, b = sorted(pair)
        severity, text = curated[pair]
        found = by_pair.get(pair, [])
        if found:
            said = " || ".join(
                f"FDA label for {m[0]} ({snapshot['labels'][m[0]]['effective']}): "
                f"{m[3] or '(listed in a table)'}"
                for m in found
            )
        else:
            said = "NO LABEL MENTION FOUND"
        rows.append(
            ReviewRow(SECTION_CURATED, a, b, "curated table", "", f"{text} || {said}", severity)
        )
    return rows


def _mention_row(snapshot: dict, mention: list[str]) -> ReviewRow:
    label_of, other, via, quote = mention
    section = SECTION_CLASS if via else SECTION_NAMED
    effective = snapshot["labels"][label_of]["effective"]
    return ReviewRow(section, label_of, other, _how_found(via, quote), effective, quote)


def review_rows(
    snapshot: dict,
    curated: dict[frozenset[str], tuple[str, str]],
    *,
    sample: bool,
    named: int = 100,
    per_class: int = 10,
    classes: int = 12,
    seed: int = 20261213,
) -> list[ReviewRow]:
    """The rows to give a pharmacist. `sample=False`: every curated pair and every mention.
    `sample=True`: every curated pair, `named` random mentions of a drug named, and `per_class`
    random mentions for each of the `classes` biggest classes (the noisiest kind, so the one to
    measure). The sample is seeded, so the same snapshot gives the same sample, and a mention with
    no quote (a table) is left out of it: there is nothing to judge."""
    rows = _curated_rows(snapshot, curated)
    mentions = sorted(snapshot["mentions"], key=lambda m: (m[0], m[1]))
    if not sample:
        return rows + [_mention_row(snapshot, m) for m in mentions]
    rng = random.Random(seed)
    quoted = [m for m in mentions if m[3]]
    direct = [m for m in quoted if not m[2]]
    rows += [_mention_row(snapshot, m) for m in rng.sample(direct, min(named, len(direct)))]
    by_class: dict[str, list[list[str]]] = {}
    for m in quoted:
        if m[2]:
            by_class.setdefault(m[2], []).append(m)
    biggest = sorted(by_class, key=lambda c: (-len(by_class[c]), c))[:classes]
    for name in sorted(biggest):
        picked = rng.sample(by_class[name], min(per_class, len(by_class[name])))
        rows += [_mention_row(snapshot, m) for m in sorted(picked, key=lambda m: (m[0], m[1]))]
    return rows
