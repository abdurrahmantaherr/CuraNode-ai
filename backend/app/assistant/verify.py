"""Checking an answer against the evidence it was supposed to come from (pure; no model, no I/O).

An answer is shown as checked only if every NUMBER, DATE and DRUG NAME it states occurs in this
turn's tool results (or, for a number, was computed by `facts.py` and registered in
`computed_values`), it contains none of the forbidden "all clear" phrases, it gives no advice or
diagnosis, and at least one tool was actually called. Whatever the model works out by itself and
`facts.py` did not compute is refused: a correct-looking difference of two lab values passes only
when the code computed it.

Limits, stated so nobody over-trusts it: this catches values that are WRONG or INVENTED, not claims
that are merely unsupported ("she has diabetes" with no number in it), a drug that is not in the
small vocabulary in `knowledge`, or a misreading of what a true number refers to. It is a net, not
a proof; the page says "AI-generated" regardless.

Evidence is only ever this turn's tool results: the history the browser sends back is untrusted and
is not evidence, so a forged earlier "assistant" turn cannot launder a fact.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from app.assistant import interactions
from app.assistant import knowledge as kb

_MONTHS = {
    m: i
    for i, names in enumerate(
        [
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ],
        start=1,
    )
    for m in names
}
_MONTH = r"(?:" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")"
_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DMY_NAME = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH})\.?,?\s+(\d{{4}})\b", re.IGNORECASE
)
_MDY_NAME = re.compile(
    rf"\b({_MONTH})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b", re.IGNORECASE
)
_DMY_NUM = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b")
_MONTH_YEAR = re.compile(rf"\b({_MONTH})\.?,?\s+(\d{{4}})\b", re.IGNORECASE)
# a digit glued to a letter, or to a letter and a hyphen, is part of a name (HbA1c, SpO2, B12,
# ICD-10, COVID-19), not a value
_NUMBER = re.compile(r"(?<![A-Za-z\d])(?<![A-Za-z]-)(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)")
_LIST_MARKER = re.compile(r"(?m)^\s*(?:\d{1,2}[.)]|[-*•])\s+")

_ADVICE = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\b(?:i|we)\s+(?:would\s+)?(?:recommend|suggest|advise|propose)\b",
        (
            r"\byou\s+(?:should|could|can|may|might|need to)\s+"
            r"(?:prescribe|start|give|increase|reduce|lower|raise|switch|stop|add|use)\b"
        ),
        r"\b(?:recommended|suggested|appropriate|usual|safe|correct)\s+dos(?:e|age)\b",
        r"\b(?:should|must)\s+(?:be\s+)?(?:started|given|prescribed|increased|reduced|stopped)\b",
        r"\b(?:likely|probably|possibly|appears to|seems to)\s+(?:has|have|suffering|suffers)\b",
        r"\bsuffering from\b",
        r"\bmost likely (?:diagnosis|cause)\b",
    )
]

_PHRASES = tuple(p.casefold() for p in kb.FORBIDDEN_PHRASES)


# ── the drug vocabulary ──────────────────────────────────────────────────
def _vocabulary() -> dict[str, str]:
    """normalized phrase -> canonical generic, for every drug the demo tables know."""
    names: set[str] = set()
    names |= set(kb.DRUG_ALIASES) | set(kb.DRUG_ALIASES.values())
    for members in kb.ALLERGY_GROUPS.values():
        names |= set(members)
    for pair in kb.INTERACTIONS:
        names |= set(pair)
    # every drug the FDA-label snapshot knows, except a word that is also a lab test (calcium,
    # potassium): such a name in an answer is far more often the test than the medicine
    lab_words = set(kb._TEST_LOOKUP) | {kb.normalize_name(g) for g in kb.TEST_GROUPS}
    names |= {n for n in interactions.known() if kb.normalize_name(n) not in lab_words}
    # a group word such as "nsaid" or "sulfa" is not a single drug
    generic_words = {"nsaid", "macrolide", "fluoroquinolone", "sulfa"}
    return {
        n: kb.canonical_drug(n)
        for n in (kb.normalize_name(x) for x in names)
        if n and n not in generic_words
    }


_VOCAB = _vocabulary()
_VOCAB_PATTERNS = [
    (re.compile(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])"), canon)
    for name, canon in sorted(_VOCAB.items(), key=lambda kv: -len(kv[0]))
]


def drugs_in(text: str) -> set[str]:
    """Canonical generic names of the known drugs mentioned in `text`."""
    norm = kb.normalize_name(text)
    return {canon for pattern, canon in _VOCAB_PATTERNS if pattern.search(norm)}


# ── dates and numbers ────────────────────────────────────────────────────
def _safe_date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _extract_dates(text: str) -> tuple[set[date], set[tuple[int, int]], str, list[str]]:
    """Full dates and (year, month) pairs found in `text`, the text with them blanked out, and the
    date-shaped strings that are not real dates (30 Feb)."""
    full: set[date] = set()
    invalid: list[str] = []

    def take(pattern: re.Pattern[str], build) -> None:
        nonlocal text
        for match in pattern.finditer(text):
            if (found := build(match)) is not None:
                full.add(found)
            else:
                invalid.append(match[0])
        text = pattern.sub(" ", text)

    take(_ISO, lambda m: _safe_date(int(m[1]), int(m[2]), int(m[3])))
    take(_DMY_NAME, lambda m: _safe_date(int(m[3]), _MONTHS[m[2].lower()], int(m[1])))
    take(_MDY_NAME, lambda m: _safe_date(int(m[3]), _MONTHS[m[1].lower()], int(m[2])))
    take(_DMY_NUM, lambda m: _safe_date(int(m[3]), int(m[2]), int(m[1])))
    months: set[tuple[int, int]] = set()
    for match in _MONTH_YEAR.finditer(text):
        months.add((int(match[2]), _MONTHS[match[1].lower()]))
    text = _MONTH_YEAR.sub(" ", text)
    return full, months, text, invalid


def _decimal(token: str) -> Decimal | None:
    try:
        return Decimal(token.replace(",", "")).normalize()
    except InvalidOperation:
        return None


def numbers_in(text: str) -> set[Decimal]:
    return {d for t in _NUMBER.findall(text) if (d := _decimal(t)) is not None}


# ── text clean-up ────────────────────────────────────────────────────────
# Models write typographic characters (a non-breaking hyphen in a date, a narrow no-break space before
# a unit, a minus sign). None of that changes a value, so it must not hide one from the check (or
# fake a mismatch).
_DASHES = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe63\uff0d"), "-")


def clean(text: str) -> str:
    return unicodedata.normalize("NFKC", text).translate(_DASHES)


# ── the check ────────────────────────────────────────────────────────────
@dataclass
class Verdict:
    problems: list[str] = field(default_factory=list)  # human-readable, for the regenerate prompt
    kinds: set[str] = field(default_factory=set)  # number | date | drug | phrase | advice | no_tool

    @property
    def ok(self) -> bool:
        return not self.problems

    def add(self, kind: str, what: str) -> None:
        self.kinds.add(kind)
        self.problems.append(what)


def evidence_text(results: Iterable[dict[str, Any]]) -> str:
    return json.dumps(list(results), default=str, ensure_ascii=False)


# A passage between double quotation marks, straight or curly.
_QUOTED = re.compile(r'"([^"\n]{12,700})"|“([^”\n]{12,700})”')
# What `evidence_text` writes for a tool result's `label_quote` field (the FDA label's own sentence).
_LABEL_QUOTE = re.compile(r'"label_quote": "([^"]*)"')


@dataclass(frozen=True)
class _EvidenceIndex:
    """What an answer is checked against, worked out ONCE per set of tool results (a claim-level check
    runs the whole check for every sentence, and re-reading a long evidence text each time was slow)."""

    dates: frozenset[date]
    months: frozenset[tuple[int, int]]
    numbers: frozenset[Decimal]
    drugs: frozenset[str]
    label_quotes: tuple[str, ...]


def _index_of(evidence: str) -> _EvidenceIndex:
    text = clean(evidence)
    dates, months, _, _ = _extract_dates(text)
    return _EvidenceIndex(
        frozenset(dates),
        frozenset(months),
        frozenset(numbers_in(text)),
        frozenset(drugs_in(text)),
        tuple(_LABEL_QUOTE.findall(text)),
    )


def _without_label_quotes(text: str, label_quotes: tuple[str, ...]) -> str:
    """`text` with every quoted passage blanked that is word for word part of a `label_quote` in the
    tool results. Only those fields count: a sentence copied from a note or a document is the
    record's free text, which can hold anything, so quoting it does not make it the assistant's to
    say."""

    def blank(match: re.Match[str]) -> str:
        inner = " ".join((match.group(1) or match.group(2) or "").split())
        return " " if inner and any(inner in q for q in label_quotes) else match.group(0)

    return _QUOTED.sub(blank, text)


def check(
    answer: str,
    evidence: str,
    computed_values: Iterable[str] = (),
    *,
    require_tool: bool | None = None,
    asked_about: str = "",
) -> Verdict:
    """`answer` against `evidence` (this turn's tool results as text) and the numbers the code
    computed. `require_tool=True` adds the rule that an answer must rest on at least one tool call
    (the caller knows; pass `False` when there is evidence by construction). `asked_about` is the
    doctor's own question: a drug it names may be repeated by an answer that says it is NOT in the
    records ("no atorvastatin start date is recorded"); the caller passes it only for such answers,
    never for one that asserts something, so a drug cannot be "confirmed" by echoing the question."""
    return _check(
        answer,
        _index_of(evidence),
        tuple(computed_values),
        require_tool=require_tool,
        asked_about=asked_about,
    )


def _check(
    answer: str,
    evidence: _EvidenceIndex,
    computed_values: tuple[str, ...],
    *,
    require_tool: bool | None,
    asked_about: str,
) -> Verdict:
    answer = clean(answer)
    verdict = Verdict()
    if require_tool:
        verdict.add("no_tool", "no tool was called")

    lowered = " ".join(answer.casefold().split())
    for phrase in _PHRASES:
        if phrase in lowered:
            verdict.add("phrase", f'the phrase "{phrase}"')
    # A passage quoted word for word from an FDA label (a `label_quote` in the tool results) is the
    # source's wording, attributed, not the assistant's advice: it is exempt from THIS rule only.
    # Anything else in quotation marks is scanned like the rest of the answer, so quotation marks
    # cannot be used to smuggle advice in.
    scanned = _without_label_quotes(answer, evidence.label_quotes)
    for pattern in _ADVICE:
        if pattern.search(scanned):
            verdict.add("advice", "advice, a dose or a diagnosis")
            break

    # dates
    said_dates, said_months, rest, impossible = _extract_dates(answer)
    for text in impossible:
        verdict.add("date", f"the impossible date {text}")
    for d in sorted(said_dates - evidence.dates):
        verdict.add("date", f"the date {d.isoformat()}")
    for y, m in sorted(said_months):
        if (y, m) not in evidence.months and not any(
            (d.year, d.month) == (y, m) for d in evidence.dates
        ):
            verdict.add("date", f"the month {y}-{m:02d}")

    # numbers (dates already blanked; list markers are not values)
    allowed = evidence.numbers | {n for t in computed_values if (n := _decimal(str(t))) is not None}
    for number in sorted(numbers_in(_LIST_MARKER.sub("", rest)) - allowed):
        verdict.add("number", f"the number {number:f}")

    # drug names
    for drug in sorted(drugs_in(answer) - evidence.drugs - drugs_in(clean(asked_about))):
        verdict.add("drug", f"the drug {drug}")
    return verdict


def problems_text(verdict: Verdict) -> str:
    return "; ".join(dict.fromkeys(verdict.problems))


# A claim that SAYS something is missing ("no start date is recorded", "not shared").
ABSENCE = re.compile(
    r"\b(?:not|n't|never)\s+(?:been\s+)?(?:recorded|available|found|shared|on file|documented|"
    r"in the (?:records|shared)|present)\b"
    r"|\bno\s+(?:[\w/-]+\s+){0,5}(?:recorded|on file|documented)\b"
    r"|\bnothing\s+(?:is\s+)?(?:recorded|on file)\b",
    re.IGNORECASE,
)


# ── claim level ──────────────────────────────────────────────────────────
# A whole-answer check withholds everything when one sentence is wrong. The claim-level check keeps
# the sentences the tool results confirm and marks only the failing ones, so a doctor still gets the
# part that IS supported. A claim that breaks a RULE (an all-clear phrase, advice, a diagnosis) is
# removed without repeating it; one that states a value the records do not show is marked with that
# value, so the doctor can see exactly what could not be confirmed.
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\"'“])")
_VALUE_PROBLEM = re.compile(r"^the (?:number|date|month|drug|impossible date) (.+)$")
_RULE_KINDS = frozenset({"phrase", "advice"})


@dataclass(frozen=True)
class Claim:
    text: str
    ok: bool
    kind: str | None = None  # "value" (an unsupported number/date/drug) or "rule"; None when ok
    unsupported: tuple[str, ...] = ()


@dataclass
class ClaimCheck:
    claims: list[Claim] = field(default_factory=list)

    @property
    def kept(self) -> int:
        return sum(c.ok for c in self.claims)

    @property
    def dropped(self) -> int:
        return len(self.claims) - self.kept

    @property
    def all_confirmed(self) -> bool:
        return bool(self.claims) and self.dropped == 0


def split_claims(text: str) -> list[str]:
    """The sentences and bullet lines of an answer, in order (a decimal point never splits)."""
    out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if line:
            # a quoted passage is one unit: its own full stops must not cut it into claims
            line = _QUOTED.sub(lambda m: m.group(0).replace(" ", "\x00"), line)
            out.extend(
                p.strip().replace("\x00", " ") for p in _SENTENCE_END.split(line) if p.strip()
            )
    return out


def check_claims(
    answer: str, evidence: str, computed_values: Iterable[str] = (), *, asked_about: str = ""
) -> ClaimCheck:
    """Each claim of `answer` checked on its own against `evidence`."""
    computed = tuple(computed_values)
    index = _index_of(evidence)  # once for the whole answer, not once per sentence
    result = ClaimCheck()
    for text in split_claims(answer):
        # The doctor's own drug name may be repeated only by a claim that says it is missing; a claim
        # that asserts something ("she takes atorvastatin") must be backed by the records.
        echo = asked_about if ABSENCE.search(text) else ""
        verdict = _check(text, index, computed, require_tool=False, asked_about=echo)
        if verdict.ok:
            result.claims.append(Claim(text, True))
            continue
        if verdict.kinds & _RULE_KINDS:
            result.claims.append(Claim(text, False, "rule"))
            continue
        values = tuple(
            dict.fromkeys(m.group(1) for p in verdict.problems if (m := _VALUE_PROBLEM.match(p)))
        )
        result.claims.append(Claim(text, False, "value", values))
    return result


def drug_mentions(text: str) -> list[str]:
    """The known drugs a text names, as the text wrote them (first letter capitalised), once each."""
    norm = kb.normalize_name(text)
    found: dict[str, str] = {}
    for pattern, canon in _VOCAB_PATTERNS:
        match = pattern.search(norm)
        if match and canon not in found:
            surface = match.group(0)
            spelled = re.search(re.escape(surface).replace(r"\ ", r"[\s-]"), text, re.IGNORECASE)
            found[canon] = spelled.group(0) if spelled else surface.capitalize()
    return list(found.values())
