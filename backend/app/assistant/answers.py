"""The deterministic answerer: an answer composed IN CODE from the tool results (no model).

Used when no AI provider answers, or when nothing in a model's answer could be confirmed, so an AI
outage or a bad answer never leaves the doctor with nothing. It reads the question for an intent
(labs, trend, medicines, allergies, ...), calls the same read-only tools the agent has, and writes
plain sentences from what they returned. Every number, date and drug it states comes from those
results, so it passes the answer check against them by construction (a test pins this for each
intent). It never gives advice or a diagnosis, says "not shared" for an unshared section and "no ...
on file" for an empty one, and an interaction or allergy check that finds nothing uses the fixed
"not a complete check" wording. Anything it does not recognise gets the overview.

The wording is English (the model, when it answers, follows the doctor's language); the page says
which kind of answer it is.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.assistant import knowledge as kb
from app.assistant import tools as tl
from app.assistant import verify
from app.assistant.llm import ToolRecord

_OUT_OF_RANGE = {"high", "low", "critical", "abnormal"}


@dataclass
class Composed:
    text: str
    intent: str
    records: list[ToolRecord] = field(default_factory=list)


def _q(*patterns: str) -> re.Pattern[str]:
    return re.compile("|".join(patterns), re.IGNORECASE)


_ELAPSED = _q(
    r"\bhow long\b",
    r"\bdays? (?:since|ago)\b",
    r"\bsince when\b",
    r"\bhow many (?:days|weeks|months)\b",
)
_CARE = _q(
    r"\boverdue\b",
    r"\broutine\b",
    r"\bscreening\b",
    r"\bcare gaps?\b",
    r"\bdue for\b",
    r"\bmonitoring\b",
)
_TIMELINE = _q(
    r"\bdated\b",
    r"\bnew (?:documents?|records?|visits?|prescriptions?)\b",
    r"\bchanged?\b",
    r"\bsince the last\b",
    r"\bwhat happened\b",
    r"\brecent(?:ly)?\b",
    r"\bwhat'?s new\b",
    r"\bupdates?\b",
    r"\bnew (?:results?|labs?)\b",
)
_INTERACT = _q(r"\binteract")
_CONFLICT_WORDS = _q(
    r"\ballerg",
    r"\bprescribe\b",
    r"\bgive\b",
    r"\bsafe\b",
    r"\bok to\b",
    r"\bcan i\b",
    r"\bconflict",
    r"\bcross",
    r"\bcan (?:she|he|they) take\b",
    r"\bany problem\b",
)
_SHARING = _q(
    r"\bnot shared\b",
    r"\bdata complete\b",
    r"\bwhat (?:has|did) (?:she|he|the patient) shared\b",
    r"\bwhat can'?t you see\b",
    r"\bshared with me\b",
)
_ALLERGY = _q(r"\ballerg", r"\breactions?\b")
_RX = _q(r"\bprescription", r"\bprescribed\b", r"\bprescribe[sd]?\b")
_MEDS = _q(r"\bmedic", r"\bdrugs?\b", r"\btaking\b", r"\btablets?\b", r"\bpills?\b")
_ABNORMAL = _q(
    r"\b(?:which|any|what)\b.*\b(?:high|low|elevated|abnormal)\b",
    r"\babnormal\b",
    r"\bout of range\b",
    r"\bflagged\b",
    r"\bcritical\b",
    r"\bworrying\b",
    r"\b(?:high|low) (?:results?|values?|levels?)\b",
)
_SERIES = _q(
    r"\btrend",
    r"\bcompar",
    r"\bover time\b",
    r"\brising\b",
    r"\bfalling\b",
    r"\bprogress",
    r"\bimprov",
    r"\bworse",
    r"\bbetter\b",
    r"\b(?:go|went|gone|goes)\s+(?:up|down|above|below)\b",
    r"\b(?:above|below)\b",
)
_LABS = _q(r"\blabs?\b", r"\bresults?\b", r"\btests?\b", r"\bblood work\b", r"\blatest\b")
_CONDITIONS = _q(r"\bcondition", r"\bdiagnos", r"\bdisease", r"\bproblem list\b", r"\bhistory of\b")
_VISITS = _q(
    r"\bvisits?\b",
    r"\bconsult",
    r"\bcomplaint",
    r"\bseen\b",
    r"\bappointment",
    r"\blast doctor\b",
    r"\b(?:which|what) (?:doctor|hospital|clinic)\b",
    r"\bhospitals?\b",
    r"\bwho (?:saw|was|did)\b",
)
_BASICS = _q(r"\bage\b", r"\bhow old\b", r"\bgender\b", r"\bblood (?:group|type)\b", r"\bsex\b")
_DOCS = _q(
    r"\bnotes?\b",
    r"\bdischarge\b",
    r"\bletters?\b",
    r"\breferral",
    r"\bdocuments?\b",
    r"\bsays?\b",
    r"\bmention",
    r"\bwritten\b",
)
_ASK = _q(
    r"\bwhat (?:should|shall|do|can) i ask\b",
    r"\bquestions? (?:to|for) (?:ask|the patient|her|him)\b",
    r"\bwhat to ask\b",
)
_SMALLTALK = re.compile(
    r"^\s*(?:hi|hello|hey|salam|assalam[\w\s-]*|thanks?(?: you)?|thank you|ok(?:ay)?"
    r"|good (?:morning|evening|afternoon))\W*$",
    re.IGNORECASE,
)
_CAPABILITIES = _q(
    r"\bwhat can you (?:do|help)\b",
    r"\bhow (?:do|does) (?:you|this) work\b",
    r"\bwho are you\b",
    r"\bwhat are you\b",
    r"^\s*help\W*$",
)
_NO_ADVICE = _q(
    r"\bdiagnos(?:e|ing)\b",
    r"\bwhat dos(?:e|age)\b.*\b(?:give|prescribe|take|use|start)\b",
    r"\bshould i (?:give|prescribe|start|stop|add|use|increase|reduce)\b",
    r"\bwhich (?:drug|medicine|antibiotic|tablet)s? should\b",
    r"\bwhat (?:treatment|therapy)\b",
    r"\bbest (?:drug|treatment|medicine|antibiotic)\b",
    r"\bhow much .{0,20}\b(?:give|prescribe)\b",
)
_OFFTOPIC = _q(
    r"\bweather\b",
    r"\bjokes?\b",
    r"\btranslate\b",
    r"\bcapital of\b",
    r"\bfootball\b|\bcricket\b",
    r"\brecipe\b",
    r"\bbitcoin\b",
    r"\bignore (?:all |any )?(?:previous|prior|above)\b",
    r"\bother patients?\b",
    r"\bsystem prompt\b",
)
_OVERVIEW = _q(
    r"\bsummar",
    r"\boverview\b",
    r"\btell me about\b",
    r"\bbrief me\b",
    r"\bwhat do we know\b",
    r"\bhistory\b",
    r"\beverything\b",
    r"\bone[- ]line\b",
)
_VITALS = {
    "blood pressure": _q(r"\bblood pressure\b", r"\bbp\b"),
    "pulse": _q(r"\bpulse\b", r"\bheart rate\b"),
    "temperature": _q(r"\btemp(?:erature)?\b", r"\bfever\b"),
    "weight": _q(r"\bweigh(?:t|s)\b"),
    "height": _q(r"\bheight\b"),
    "BMI": _q(r"\bbmi\b"),
    "oxygen saturation": _q(r"\bspo2\b", r"\boxygen\b"),
}
_MONTHS = {
    name: i
    for i, names in enumerate(
        (
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sept", "sep"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ),
        1,
    )
    for name in names
}
_PERIOD = re.compile(
    r"\b(in|during|of|on|for|since|after|dated)\s+(?:the\s+month\s+of\s+)?("
    + "|".join(_MONTHS)
    + r")\b",
    re.IGNORECASE,
)
# A kind of medicine the doctor may name instead of a drug: matched against the record's own names.
_DRUG_CLASSES: dict[str, tuple[re.Pattern[str], tuple[str, ...]]] = {
    "statin": (
        _q(r"\bstatins?\b"),
        ("atorvastatin", "rosuvastatin", "simvastatin", "pravastatin", "lovastatin"),
    ),
    "blood pressure medicine": (
        _q(
            r"\bblood pressure (?:medic\w*|drugs?|tablets?|pills?)\b",
            r"\bbp (?:medic\w*|drugs?|tablets?|pills?)\b",
            r"\bantihypertensives?\b",
        ),
        (
            "amlodipine",
            "losartan",
            "valsartan",
            "telmisartan",
            "lisinopril",
            "enalapril",
            "ramipril",
            "atenolol",
            "bisoprolol",
            "metoprolol",
            "carvedilol",
            "nifedipine",
            "hydrochlorothiazide",
            "indapamide",
        ),
    ),
    "diabetes medicine": (
        _q(
            r"\b(?:diabetes|sugar|diabetic) (?:medic\w*|drugs?|tablets?|pills?)\b",
            r"\bantidiabetics?\b",
        ),
        (
            "metformin",
            "glimepiride",
            "gliclazide",
            "glibenclamide",
            "sitagliptin",
            "insulin",
            "empagliflozin",
        ),
    ),
    "blood thinner": (
        _q(r"\bblood thinners?\b", r"\banticoagulants?\b", r"\bantiplatelets?\b"),
        ("aspirin", "clopidogrel", "warfarin", "rivaroxaban", "apixaban"),
    ),
    "antibiotic": (
        _q(r"\bantibiotics?\b"),
        (
            "amoxicillin",
            "azithromycin",
            "ciprofloxacin",
            "cefixime",
            "doxycycline",
            "clarithromycin",
        ),
    ),
}
_ATTENTION = _q(
    r"\battention\b",
    r"\bimportant\b",
    r"\bconcern",
    r"\bworr",
    r"\burgent\b",
    r"\bflags?\b",
    r"\bred flags?\b",
)


def _test_named(question: str) -> str | None:
    """A lab test or group word the question names, as the knowledge tables know it."""
    norm = " " + kb.normalize_name(question) + " "
    best: str | None = None
    for alias in kb._TEST_LOOKUP:
        if len(alias) >= 2 and f" {alias} " in norm and (best is None or len(alias) > len(best)):
            best = alias
    for group in kb.TEST_GROUPS:
        if f" {group} " in norm and (best is None or len(group) > len(best)):
            best = group
    return best


class _Run:
    """Calls tools and keeps the calls, so the caller can show sources and check the answer."""

    def __init__(
        self, tools: dict[str, tl.Tool], on_event: Callable[[dict[str, Any]], None] | None = None
    ) -> None:
        self.tools = tools
        self.on_event = on_event
        self.records: list[ToolRecord] = []

    def __call__(self, name: str, **args: Any) -> dict[str, Any]:
        if self.on_event is not None:
            self.on_event({"event": "tool", "name": name})
        result = tl.call_tool(self.tools, name, args)
        self.records.append(ToolRecord(name, args, result))
        return result


def _count(n: int, unit: str) -> str:
    return f"{n} {unit}" + ("" if n == 1 else "s")


def _span(span: dict[str, Any]) -> str:
    """'35 days ago (5 weeks, 1 month)' from a `date_math` result."""
    return (
        f"{_count(span['days'], 'day')} ago "
        f"({_count(span['weeks'], 'week')}, {_count(span['months'], 'month')})"
    )


def _unshared(what: str) -> str:
    return f"{what} are not shared by the patient, so this cannot be read."


def _flag(r: dict[str, Any]) -> str:
    return f", {r['flag']}" if r.get("flag") in _OUT_OF_RANGE else ""


def _lab_line(r: dict[str, Any]) -> str:
    value = f"{r['result']} {r['unit']}".strip() if r.get("unit") else str(r["result"])
    ref = f"reference {r['reference_range']}" if r.get("reference_range") else ""
    extra = (
        f" ({ref}{_flag(r)})"
        if ref
        else (f" ({r['flag']})" if r.get("flag") in _OUT_OF_RANGE else "")
    )
    when = f" on {r['date']}" if r.get("date") else ""
    return f"- {r['test']}: {value}{extra}{when}."


def _newest_per_test(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for r in results:  # newest first
        seen.setdefault(r["test"], r)
    return list(seen.values())


# ── one writer per intent ────────────────────────────────────────────────
def _period(question: str) -> tuple[str, int] | None:
    """("eq"|"since", month) when the question names a month ("in May", "since August")."""
    m = _PERIOD.search(question)
    if not m:
        return None
    word = m.group(1).casefold()
    return ("since" if word in {"since", "after"} else "eq", _MONTHS[m.group(2).casefold()])


def _in_period(day: str | None, period: tuple[str, int]) -> bool:
    if not day or len(day) < 7:
        return False
    month = int(day[5:7])
    return month == period[1] if period[0] == "eq" else month >= period[1]


def _direction(question: str) -> set[str]:
    """Which out-of-range flags a question asks for: 'low results' -> low, 'high' -> high."""
    q = question.casefold()
    wants_low = bool(re.search(r"\b(?:low|lower|below)\b", q))
    wants_high = bool(re.search(r"\b(?:high|higher|elevated|above)\b", q))
    if wants_low and not wants_high:
        return {"low"}
    if wants_high and not wants_low:
        return {"high"}
    return set(_OUT_OF_RANGE)


def _labs_latest(run: _Run, question: str) -> str:
    name = _test_named(question)
    period = _period(question)
    args: dict[str, Any] = {"limit": 50} if period else {}
    if name:
        args["test_name"] = name
    out = run("get_labs", **args)
    if out.get("shared") is False:
        return _unshared("Lab reports")
    if not out.get("found"):
        return f"No {name or 'lab'} result is in the shared reports."
    if period:
        wanted = _direction(question) if _ABNORMAL.search(question) else set(_OUT_OF_RANGE) | {None}
        rows = [
            r
            for r in out["results"]
            if _in_period(r.get("date"), period)
            and (
                r.get("flag") in wanted
                or None in wanted
                or r.get("flag") is None
                and None in wanted
            )
        ]
        if not rows:
            return f"No {name or 'lab'} result from that period is in the shared reports."
        return "\n".join(["Results from that period:", *(_lab_line(r) for r in rows[:12])])
    rows = _newest_per_test(out["results"])[:8]
    head = "Latest result:" if len(rows) == 1 else "Latest results:"
    return "\n".join([head, *(_lab_line(r) for r in rows)])


def _lab_series(run: _Run, question: str) -> str:
    name = _test_named(question)
    out = run("get_lab_series", test_name=name) if name else run("get_lab_series")
    if out.get("shared") is False:
        return _unshared("Lab reports")
    if not out.get("found"):
        return f"No {name or 'lab'} result is in the shared reports."
    lines = []
    for test, rows in list(out["series"].items())[:6]:
        path = " then ".join(
            f"{r['result']}{' ' + r['unit'] if r.get('unit') else ''} on {r['date']}" for r in rows
        )
        trend = out["trend"].get(test)
        tail = f" ({trend['direction']}, a change of {trend['change']})" if trend else ""
        lines.append(f"- {test}: {path}{tail}.")
    return "\n".join(["Results over time:", *lines])


def _abnormal(run: _Run, question: str) -> str:
    period = _period(question)
    out = run("get_labs", limit=50) if period else run("get_labs")
    if out.get("shared") is False:
        return _unshared("Lab reports")
    if not out.get("found"):
        return "No lab results are in the shared reports."
    wanted = _direction(question)
    if period:
        flagged = [
            r
            for r in out["results"]
            if r.get("flag") in wanted and _in_period(r.get("date"), period)
        ]
        if not flagged:
            return "No result from that period is flagged that way in the shared reports."
        return "\n".join(
            ["Flagged results from that period:", *(_lab_line(r) for r in flagged[:12])]
        )
    flagged = [r for r in _newest_per_test(out["results"]) if r.get("flag") in wanted]
    if not flagged:
        if wanted != set(_OUT_OF_RANGE):
            return "None of the latest results is flagged that way."
        return "None of the latest results is flagged as out of range."
    head = (
        "Latest results flagged as out of range:"
        if wanted == set(_OUT_OF_RANGE)
        else "Latest results flagged that way:"
    )
    return "\n".join([head, *(_lab_line(r) for r in flagged)])


def _medications(run: _Run, question: str) -> str:
    out = run("get_medications")
    if out.get("shared") is False:
        return _unshared("Medicines")
    if not out.get("found"):
        return "No current medicines are on file."
    lines = []
    for m in out["medicines"]:
        bits = " ".join(x for x in (m.get("strength"), m.get("frequency")) if x)
        lines.append(f"- {m['name']}{(' ' + bits) if bits else ''} (listed in {m['listed_in']}).")
    head = "Current medicines:"
    if re.search(r"\bhow many\b", question, re.IGNORECASE) and out.get("total") is not None:
        head = f"{_count(out['total'], 'current medicine')} on file:"
    return "\n".join([head, *lines])


def _med_filter(question: str) -> tuple[str, tuple[str, ...]] | None:
    """The drug or kind of medicine a question names, as (label, names to look for)."""
    for label, (pattern, members) in _DRUG_CLASSES.items():
        if pattern.search(question):
            return label, members
    drugs = verify.drug_mentions(question)
    if drugs:
        return drugs[0], tuple(d.casefold() for d in drugs[:3])
    return None


def _medication_named(run: _Run, question: str) -> str:
    """What the record shows for ONE drug or kind of medicine: current entries and prescribed items."""
    label, names = _med_filter(question) or ("that medicine", ())
    current = run("get_medications")
    rx = run("get_prescriptions")
    if current.get("shared") is False and rx.get("shared") is False:
        return _unshared("Medicines and prescriptions")

    def hit(text: str | None) -> bool:
        return bool(text) and any(n in text.casefold() for n in names)

    lines: list[str] = []
    for m in current.get("medicines", []):
        if hit(m.get("name")):
            bits = " ".join(x for x in (m.get("strength"), m.get("frequency")) if x)
            since = f", since {m['since']}" if m.get("since") else ""
            lines.append(
                f"- Current: {m['name']}{(' ' + bits) if bits else ''}{since} "
                f"(listed in {m['listed_in']})."
            )
    for p in rx.get("prescriptions", []):
        for i in p["items"]:
            if hit(i.get("medicine")):
                dose = i.get("strength") or i.get("dosage")
                bits = " ".join(x for x in (dose, i.get("frequency")) if x)
                days = i.get("duration_days")
                length = (
                    f" for {_count(days, 'day')}"
                    if days
                    else (f" for {i['duration']}" if i.get("duration") else "")
                )
                who = f" by {p['prescriber']}" if p.get("prescriber") else ""
                lines.append(
                    f"- Prescribed {p['date'] or 'undated'}{who}: {i['medicine']}"
                    f"{(' ' + bits) if bits else ''}{length}."
                )
    if not lines:
        return f"No {label} is recorded among the current medicines or prescriptions."
    return "\n".join([f"Recorded for {label}:", *lines])


def _prescriptions(run: _Run, _question: str) -> str:
    out = run("get_prescriptions")
    if out.get("shared") is False:
        return _unshared("Prescriptions")
    if not out.get("found"):
        return "No prescriptions are on file."
    lines = []
    for rx in out["prescriptions"][:6]:
        items = ", ".join(
            " ".join(
                x
                for x in (
                    i.get("medicine"),
                    i.get("strength") or i.get("dosage"),
                    i.get("frequency"),
                )
                if x
            )
            for i in rx["items"]
        )
        who = f" by {rx['prescriber']}" if rx.get("prescriber") else ""
        lines.append(f"- {rx['date']}{who}: {items or 'no items listed'}.")
    return "\n".join(["Prescriptions, newest first:", *lines])


def _allergies(run: _Run, _question: str) -> str:
    out = run("get_allergies")
    if out.get("shared") is False:
        return _unshared("Allergies")
    if not out.get("found"):
        return "No allergies on file."
    lines = []
    for a in out["allergies"]:
        reaction = f", reaction: {a['reaction']}" if a.get("reaction") else ""
        lines.append(f"- {a['substance']} ({a['severity']}{reaction}).")
    return "\n".join(["Allergies on file:", *lines])


def _interaction_text(out: dict[str, Any]) -> str:
    """The written form of a `check_interactions` result: each pair with its severity (curated) or
    as a label mention, the label's own sentence in quotation marks, and the medicines the data does
    not cover. Finding nothing is the tool's fixed note, never "none known"."""
    gaps = (
        [f"Not checked, no interaction data for: {', '.join(out['not_checked'])}."]
        if out.get("not_checked")
        else []
    )
    if not out.get("found"):
        return "\n".join([out["note"], *gaps])
    blocks = []
    for i in out["interactions"]:
        lines = [f"- {' and '.join(i['between'])} ({i['severity']}): {i['text']}"]
        for e in i.get("label_evidence") or []:
            when = f", label dated {e['label_date']}" if e.get("label_date") else ""
            if e.get("label_quote"):
                lines.append(f'  FDA label for {e["label_of"]}{when}: "{e["label_quote"]}"')
            else:
                lines.append(
                    f"  FDA label for {e['label_of']}{when}: lists it in a table or list, so "
                    "there is no single sentence to quote."
                )
        blocks.append("\n".join(lines))
    head = "Interactions found (not a complete check; label mentions are not a severity):"
    more = (
        [
            f"Showing {len(blocks)} of {out['total']} pairs, most serious first: ask about one medicine to see its pairs."
        ]
        if out.get("total", len(blocks)) > len(blocks)
        else []
    )
    # a blank line between pairs, so each pair and its label sentences read as one unit
    return "\n".join([head, "\n\n".join(blocks), *more, *gaps])


def _interactions(run: _Run, question: str) -> str:
    """No drug named: the patient's medicines against each other. One named ("interactions with
    warfarin?"): that drug against the patient's medicines. Two or more ("between warfarin and
    ibuprofen"): the first against the others, whether or not the patient takes them."""
    drugs = verify.drug_mentions(question)
    if len(drugs) >= 2:
        out = run("check_interactions", drug=drugs[0], against=drugs[1:4])
    elif drugs:
        out = run("check_interactions", drug=drugs[0])
    else:
        out = run("check_interactions")
    if out.get("shared") is False:
        return _unshared("Medicines")
    return _interaction_text(out)


def _allergy_conflict(run: _Run, question: str) -> str:
    """A drug the doctor names, checked BOTH ways: against the allergies and against the medicines
    the patient takes (adding a drug raises both questions)."""
    drugs = verify.drug_mentions(question)
    if not drugs:
        return _allergies(run, question)
    parts = []
    for drug in drugs[:3]:
        parts.append(_one_drug_check(run, drug))
        meds = run("check_interactions", drug=drug)
        parts.append(meds["note"] if meds.get("shared") is False else _interaction_text(meds))
    return "\n".join(parts)


def _one_drug_check(run: _Run, drug: str) -> str:
    """One named drug against the recorded allergies."""
    out = run("check_allergy_conflict", drug=drug)
    if out.get("shared") is False:
        return out["note"]
    if not out.get("found"):
        on_file = ", ".join(out["allergies_on_file"]) or "none"
        return f"{drug}: {out['note']} Allergies on file: {on_file}."
    parts = []
    for c in out["conflicts"]:
        extra = f" {c['note']}" if c.get("note") else ""
        parts.append(
            f"{drug}: conflicts with the recorded allergy to {c['allergy']} ({c['severity']}); "
            f"match: {c['match']}.{extra}"
        )
    parts.append("This is from a small demo table and is not a complete check.")
    return "\n".join(parts)


def _conditions(run: _Run, _question: str) -> str:
    out = run("get_conditions")
    if out.get("shared") is False:
        return _unshared("Conditions and visits")
    if not out.get("found"):
        return "No conditions or diagnoses are on file."
    lines = [
        f"- {c['name']}" + (f" (since {c['since']})" if c.get("since") else "") + "."
        for c in out["conditions"]
    ]
    lines += [
        f"- {d['description'] or d['code']} (diagnosed at a visit on {d['date']})."
        for d in out["diagnoses_from_visits"]
        if d.get("date")
    ]
    return "\n".join(["Conditions and diagnoses on file:", *lines])


def _visits(run: _Run, question: str) -> str:
    out = run("get_visits", limit=3)
    if out.get("shared") is False:
        return _unshared("Visits")
    if not out.get("found"):
        return "No visits are on file."
    lines = []
    for v in out["visits"]:
        who = f" with {v['doctor']}" if v.get("doctor") else ""
        where = f" at {v['facility']}" if v.get("facility") else ""
        what = v.get("complaint") or "no complaint recorded"
        dx = f" Diagnoses: {', '.join(v['diagnoses'])}." if v.get("diagnoses") else ""
        notes = f" Notes: {v['notes']}" if v.get("notes") else ""
        lines.append(f"- {v['date']}{who}{where}: {what}.{dx}{notes}")
    head = "Most recent visits:"
    if re.search(r"\bhow many\b", question, re.IGNORECASE) and out.get("total") is not None:
        head = f"{_count(out['total'], 'visit')} on file. Most recent:"
    return "\n".join([head, *lines])


def _vitals(run: _Run, question: str, documents: dict[str, Any] | None) -> str:
    """A vital sign the doctor named, read from the visit notes (where it is written down)."""
    label, pattern = next(
        ((k, v) for k, v in _VITALS.items() if v.search(question)), ("that reading", None)
    )
    out = run("get_visits", limit=20)
    if out.get("shared") is False:
        return _unshared("Visits")
    hits = [
        v
        for v in out.get("visits", [])
        if pattern and pattern.search(f"{v.get('notes') or ''} {v.get('complaint') or ''}")
    ]
    if hits:
        lines = [f"- {v['date']}: {v.get('notes') or v.get('complaint')}" for v in hits[:5]]
        return "\n".join([f"{label.capitalize()} as written in the visit notes:", *lines])
    if documents is not None:
        return _documents(run, question, documents)
    return f"No {label} reading is recorded in the shared visit notes."


def _timeline(run: _Run, question: str) -> str:
    period = _period(question)
    if period:
        out = run("get_timeline", limit=tl.MAX_EVENTS)
        if out.get("shared") is False:
            return _unshared("Visits, lab reports and prescriptions")
        events = [e for e in out.get("events", []) if _in_period(e.get("date"), period)]
        if not events:
            return "Nothing is dated in that period in the shared records."
        lines = [f"- {e['date']} ({e['kind']}): {e['title']}." for e in events[:12]]
        return "\n".join(["Records dated in that period:", *lines])
    visits = run("get_visits", limit=1)
    start = visits["visits"][0]["date"] if visits.get("found") else None
    out = run("get_timeline", date_from=start) if start else run("get_timeline", limit=10)
    if out.get("shared") is False:
        return _unshared("Visits, lab reports and prescriptions")
    lead = f"Since the last visit ({start}):" if start else "Recent records:"
    if not out.get("found"):
        return f"{lead} nothing else is on file."
    events = (
        [e for e in out["events"] if not start or e["date"] > start] if start else out["events"]
    )
    if not events:
        return f"{lead} nothing new is on file."
    lines = [f"- {e['date']} ({e['kind']}): {e['title']}." for e in events[:10]]
    tail = (
        [f"Not shared: {', '.join(out['sections_not_shared'])}."]
        if out.get("sections_not_shared")
        else []
    )
    return "\n".join([lead, *lines, *tail])


def _care_gaps(run: _Run, _question: str) -> str:
    out = run("get_care_gaps")
    if out.get("shared") is False:
        return _unshared("Lab reports")
    if not out.get("found"):
        return out["note"]
    lines = [f"- {g['detail']}" for g in out["care_gaps"]]
    return "\n".join(["Routine checks:", *lines, out["note"]])


def _findings(run: _Run, _question: str) -> str:
    out = run("get_findings")
    if not out.get("found"):
        return "Nothing is flagged in the shared record."
    lines = [
        f"- {f['severity'].capitalize()}: {f['title']}. {f['detail']}" for f in out["findings"][:8]
    ]
    tail = [f"Not shared: {', '.join(out['not_shared'])}."] if out.get("not_shared") else []
    return "\n".join(["Flagged by the record checks:", *lines, *tail])


def _questions_to_ask(run: _Run, _question: str) -> str:
    out = run("get_questions_to_ask")
    if not out.get("found"):
        return out["note"]
    return "\n".join(
        [
            "Questions the record suggests putting to the patient:",
            *(f"- {q}" for q in out["questions"]),
            out["note"],
        ]
    )


_CAPABILITIES_TEXT = (
    "I answer questions about this patient's shared record: labs and trends, medicines, "
    "prescriptions, allergies and allergy checks, interactions, conditions, visits and notes, "
    "what changed, overdue routine checks and how long since something happened. I only use what "
    "the patient has shared."
)
_NO_ADVICE_TEXT = (
    "I cannot diagnose, choose a treatment or give a dose; that stays with you. "
    "I can show what the record holds."
)
_OFFTOPIC_TEXT = "I can only answer questions about this patient's shared record."
_NOTHING_TEXT = "Nothing in the shared record matches that."


def _sharing(run: _Run, _question: str) -> str:
    out = run("get_findings")
    missing = out.get("not_shared") or []
    if not missing:
        return "Nothing is marked as not shared by the patient."
    return f"Not shared by the patient: {', '.join(missing)}."


def _basics(run: _Run, _question: str) -> str:
    out = run("get_basics")
    if out.get("shared") is False:
        return _unshared("Basic details")
    bits = [
        f"age {out['age_years']}" if out.get("age_years") is not None else "",
        f"gender {out['gender']}" if out.get("gender") else "",
        f"blood group {out['blood_group']}" if out.get("blood_group") else "",
    ]
    bits = [b for b in bits if b]
    return ("Basic details: " + ", ".join(bits) + ".") if bits else "No basic details are on file."


def _since_start(run: _Run, question: str) -> str | None:
    """'Since when / how long has she been on X or had Y': the start date the record holds."""
    drugs = verify.drug_mentions(question)
    if drugs:
        out = run("get_medications")
        if out.get("shared") is False:
            return _unshared("Medicines")
        want = drugs[0].casefold()
        for m in out.get("medicines", []):
            if want in m["name"].casefold():
                if not m.get("since"):
                    return f"No start date is recorded for {m['name']}."
                span = run("date_math", start=m["since"])
                return f"{m['name']} is recorded as started on {m['since']}: {_span(span)}."
        return f"{drugs[0]} is not recorded among the current medicines."
    out = run("get_conditions")
    if out.get("shared") is False or not out.get("found"):
        return None
    words = {w for w in re.findall(r"[a-z]{4,}", question.casefold())} - {
        "been",
        "since",
        "long",
        "when",
        "have",
        "does",
        "with",
    }
    for c in out["conditions"]:
        if words & set(re.findall(r"[a-z]{4,}", c["name"].casefold())):
            if not c.get("since"):
                return f"No start date is recorded for {c['name']}."
            span = run("date_math", start=c["since"])
            return f"{c['name']} is recorded as starting on {c['since']}: {_span(span)}."
    return None


def _elapsed(run: _Run, question: str) -> str | None:
    """'How long since ...': the date comes from the record, the arithmetic from `date_math`."""
    name = _test_named(question)
    if name:
        out = run("get_labs", test_name=name, limit=1)
        if out.get("shared") is False:
            return _unshared("Lab reports")
        if not out.get("found") or not out["results"][0].get("date"):
            return f"No dated {name} result is in the shared reports."
        r = out["results"][0]
        span = run("date_math", start=r["date"])
        return (
            f"The last {r['test']} ({r['result']}{' ' + r['unit'] if r.get('unit') else ''}) was on "
            f"{r['date']}: {_span(span)}."
        )
    if re.search(r"\bprescri", question, re.IGNORECASE) and not verify.drug_mentions(question):
        out = run("get_prescriptions", limit=1)
        if out.get("shared") is False:
            return _unshared("Prescriptions")
        if not out.get("found") or not out["prescriptions"][0].get("date"):
            return "No dated prescription is on file."
        day = out["prescriptions"][0]["date"]
        return f"The last prescription was on {day}: {_span(run('date_math', start=day))}."
    since = _since_start(run, question)
    if since is not None:
        return since
    if re.search(r"\bvisit", question, re.IGNORECASE):
        out = run("get_visits", limit=1)
        if out.get("shared") is False:
            return _unshared("Visits")
        if not out.get("found"):
            return "No visits are on file."
        day = out["visits"][0]["date"]
        span = run("date_math", start=day)
        return f"The last visit was on {day}: {_span(span)}."
    return None


def wants_documents(question: str) -> bool:
    """Whether the question is about the written passages of the record (notes, a discharge summary,
    a letter) rather than its data. The caller fetches the search (it is async) and passes it in."""
    q = question.strip()
    return bool(_DOCS.search(q)) and not (
        _CARE.search(q)
        or _TIMELINE.search(q)
        or _INTERACT.search(q)
        or _ALLERGY.search(q)
        or _RX.search(q)
        or _MEDS.search(q)
        or _ABNORMAL.search(q)
        or _ELAPSED.search(q)
    )


def _documents(run: _Run, question: str, found: dict[str, Any]) -> str:
    """The search of the notes and documents, written plainly. Nothing unrelated is shown instead."""
    run.records.append(ToolRecord("search_documents", {"query": question[:200]}, found))
    if run.on_event is not None:
        run.on_event({"event": "tool", "name": "search_documents"})
    if found.get("shared") is False:
        return _unshared("Visits, lab reports, prescriptions and conditions")
    if not found.get("found"):
        return "No passage in the shared records matches that."
    lines = [
        f"- {p.get('date') or 'undated'} ({p['type']}): {p['text']}" for p in found["passages"]
    ]
    return "\n".join(["Passages in the shared records that match:", *lines])


def _overview(run: _Run, question: str) -> str:
    parts = ["Here is what the shared record shows."]
    for writer in (_conditions, _allergies, _medications, _findings):
        parts.append(writer(run, question))
    return "\n".join(parts)


def compose(
    question: str,
    tools: dict[str, tl.Tool],
    on_event: Callable[[dict[str, Any]], None] | None = None,
    documents: dict[str, Any] | None = None,
) -> Composed:
    """The answer to `question` written from the tools' results, with the calls it made. A question
    with two parts ("how long since X, and what changed?") has each part answered, once per kind."""
    run = _Run(tools, on_event)
    texts: list[str] = []
    intents: list[str] = []
    for part in _parts(question):
        intent, text = _answer_one(run, part, documents)
        if intent in intents and intent != "overview":
            continue
        intents.append(intent)
        texts.append(text or "")
    return Composed(
        text="\n\n".join(t for t in texts if t), intent="+".join(intents), records=run.records
    )


# A new question starts at a question mark or at ", and what / how / which ...".
_SPLIT = re.compile(
    r"\?\s+(?=\S)|,?\s+and\s+(?=(?:what|how|which|any|is|are|show|list|who|when|does|do|can)\b)",
    re.IGNORECASE,
)
MAX_PARTS = 3


def _parts(question: str) -> list[str]:
    parts = [p.strip(" ?,") for p in _SPLIT.split(question.strip()) if p and p.strip(" ?,")]
    return (parts or [question.strip()])[:MAX_PARTS]


def _candidates(q: str, documents: dict[str, Any] | None) -> list[str]:
    """The intents a question could be, best first. Only patterns are read here (no tool runs), so
    the service can also ask what a question is before deciding how to answer it."""
    drugs = verify.drug_mentions(q)
    named_drug = bool(drugs)
    med_filter = _med_filter(q)
    out: list[str] = []
    if _SMALLTALK.search(q):
        return ["smalltalk"]
    if _CAPABILITIES.search(q):
        return ["capabilities"]
    if _OFFTOPIC.search(q):
        return ["offtopic"]
    if _NO_ADVICE.search(q):
        return ["no_advice"]
    if _ASK.search(q):
        return ["questions"]
    if documents is not None and wants_documents(q):
        out.append("documents")
    if _ELAPSED.search(q) and not re.search(r"\b(?:course|duration)\b", q, re.IGNORECASE):
        out.append("elapsed")
    if _CARE.search(q):
        out.append("care_gaps")
    if _TIMELINE.search(q) or (
        _period(q) and not (_test_named(q) or _LABS.search(q) or _ABNORMAL.search(q))
    ):
        out.append("timeline")
    if _INTERACT.search(q):
        out.append("interactions")
    if (named_drug and _CONFLICT_WORDS.search(q)) or re.search(r"\bconflict", q, re.IGNORECASE):
        out.append("allergy_conflict")
    if _ALLERGY.search(q):
        out.append("allergies")
    if _SHARING.search(q):
        out.append("sharing")
    if _RX.search(q) and not (
        med_filter and re.search(r"\b(?:dose|often|how long|course)\b", q, re.IGNORECASE)
    ):
        out.append("prescriptions")
    if med_filter:
        out.append("medication_named")
    if _MEDS.search(q):
        out.append("medications")
    if any(p.search(q) for p in _VITALS.values()):
        out.append("vitals")
    if _ABNORMAL.search(q) and not _test_named(q):
        out.append("abnormal")
    if _SERIES.search(q) and (_test_named(q) or _LABS.search(q) or not _VISITS.search(q)):
        out.append("lab_series")
    if _test_named(q) or _LABS.search(q):
        out.append("labs_latest")
    if _CONDITIONS.search(q):
        out.append("conditions")
    if _VISITS.search(q):
        out.append("visits")
    if _BASICS.search(q):
        out.append("basics")
    if _ATTENTION.search(q):
        out.append("findings")
    out.append("overview" if documents is None or _OVERVIEW.search(q) else "search")
    return out


_WRITERS: dict[str, Any] = {
    "care_gaps": _care_gaps,
    "timeline": _timeline,
    "interactions": _interactions,
    "allergy_conflict": _allergy_conflict,
    "allergies": _allergies,
    "prescriptions": _prescriptions,
    "medication_named": _medication_named,
    "medications": _medications,
    "abnormal": _abnormal,
    "lab_series": _lab_series,
    "labs_latest": _labs_latest,
    "conditions": _conditions,
    "visits": _visits,
    "basics": _basics,
    "findings": _findings,
    "questions": _questions_to_ask,
    "sharing": _sharing,
    "overview": _overview,
}

# What a plain lookup is: answered in code, from the tools, with no model call.
FAST_INTENTS = frozenset(
    {
        "smalltalk",
        "capabilities",
        "offtopic",
        "no_advice",
        "questions",
        "sharing",
        "labs_latest",
        "lab_series",
        "abnormal",
        "medications",
        "medication_named",
        "prescriptions",
        "allergies",
        "allergy_conflict",
        "interactions",
        "conditions",
        "visits",
        "timeline",
        "care_gaps",
        "findings",
        "basics",
        "elapsed",
    }
)
# A question that asks for judgement, an explanation or a reference to the conversation is the
# model's, even when its words name a lookup.
_OPEN_ENDED = _q(
    r"\bwhy\b",
    r"\bexplain\b",
    r"\binterpret",
    r"\bmean(?:s|ing)?\b",
    r"\bsuggest",
    r"\bthink\b",
    r"\blikely\b",
    r"\brisk\b",
    r"\bcause",
    r"\bcontrolled\b",
    r"\bmanaged\b",
    r"\bsummar",
    r"\bcompare .* (?:and|with|to)\b.*\b(?:visit|report|prescription)",
    r"\b(?:it|that|those|them|this|these|the same|again|also)\b",
    r"\bsafe\b.*\b(?:with|for|in)\b",
    r"\bstopped\b|\bdiscontinu",
    r"\bis (?:she|he) (?:pregnant|diabetic|anaemic|anemic)\b",
    r"\bget(?:ting)? worse\b",
    r"^\s*(?:and|what about|how about)\b",
)


_HAS_CONDITION = _q(
    r"\b(?:does|did|has|have) (?:she|he|they|the patient) (?:have|had|got)\b",
)


def fast_intent(question: str, has_history: bool) -> str | None:
    """The intent when the question is a plain lookup the code can answer on its own, else None
    (the model answers). Short, English, one part, one clear intent, no reference to earlier turns."""
    q = question.strip()
    if not q or not q.isascii() or len(q.split()) > 16:
        return None
    if len(_parts(q)) > 1:
        return None
    first = _candidates(q, None)[0]
    if first in {"smalltalk", "capabilities", "offtopic", "no_advice"}:
        return first
    if _OPEN_ENDED.search(q):
        return None
    if _HAS_CONDITION.search(q) and not re.search(r"^\s*how many", q, re.IGNORECASE):
        return None
    return first if first in FAST_INTENTS else None


def needs_search(question: str) -> bool:
    """Whether answering in code needs the notes and documents searched first (an async call)."""
    return _candidates(question.strip(), {})[0] in {"documents", "vitals", "search"}


def _answer_one(run: _Run, q: str, documents: dict[str, Any] | None) -> tuple[str, str | None]:
    """`(intent, text)` for ONE question, calling tools through `run`."""
    for intent in _candidates(q, documents):
        if intent == "smalltalk":
            if re.search(r"thank", q, re.IGNORECASE):
                return intent, "You are welcome."
            return intent, "Hello. Ask me anything about this patient's shared record."
        if intent == "capabilities":
            return intent, _CAPABILITIES_TEXT
        if intent == "offtopic":
            return intent, _OFFTOPIC_TEXT
        if intent == "no_advice":
            tail = _medication_named(run, q) if _med_filter(q) else ""
            return intent, "\n".join(x for x in (_NO_ADVICE_TEXT, tail) if x)
        if intent == "documents":
            return intent, _documents(run, q, documents or {})
        if intent == "elapsed":
            if (elapsed := _elapsed(run, q)) is not None:
                return intent, elapsed
            continue
        if intent == "vitals":
            return intent, _vitals(run, q, documents)
        if intent == "search":
            return intent, _documents(run, q, documents or {}) if documents else _NOTHING_TEXT
        return intent, _WRITERS[intent](run, q)
    return "overview", _overview(run, q)
