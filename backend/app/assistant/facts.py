"""What the records say, worked out in CODE (pure: no database, no clock, no network).

The model never decides what is abnormal, rising or in conflict. This module does, from the plain
data the consent gateway returned, and words each finding from a template. Whatever it works out
(a difference between two readings, a count, a run of rises) is also written to
`Facts.computed_values`, so that the answer checker (step 5) can accept a number the assistant
derived and still refuse one the model made up.

An empty result from a table is never reported as "none known": the fixed notes in `knowledge`
say "not a complete check". A section the patient did not share yields no finding and a warning
that the matching check was not run.

The only file it reads is the static, committed FDA-label snapshot (`interactions.py`); nothing
else here touches a disk, a clock or the network.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from app.assistant import interactions
from app.assistant import knowledge as kb
from app.assistant.schemas import Highlight, PatientContext
from app.documents import lab_flags

PAKISTAN = timezone(timedelta(hours=5))
RECENT_RX_DAYS = 90
SECTION_LABELS = {
    "basics": "Patient basics",
    "allergies": "Allergies",
    "conditions": "Conditions",
    "medications": "Medications",
    "prescriptions": "Prescriptions",
    "lab_reports": "Lab reports",
    "visits": "Consultation history",
}
_OUT_OF_RANGE = {"high", "low", "critical", "abnormal"}
_SEVERITY_ORDER = {"critical": 0, "warning": 1, "ok": 2}
_NUMBER = re.compile(r"^-?\d+(?:\.\d+)?$")


# ── small helpers ────────────────────────────────────────────────────────
def as_date(value: Any) -> date | None:
    """A Pakistan calendar day from a date or a timestamp (naive means UTC)."""
    if isinstance(value, datetime):
        stamp = value if value.tzinfo else value.replace(tzinfo=UTC)
        return stamp.astimezone(PAKISTAN).date()
    if isinstance(value, date):
        return value
    return None


def fmt_date(value: date | None) -> str:
    return f"{value.day} {value:%b %Y}" if value else ""


def _decimal(text: Any) -> Decimal | None:
    cleaned = str(text or "").strip().replace(",", "")
    if not _NUMBER.match(cleaned):
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:  # pragma: no cover - the pattern already guarantees a number
        return None


def _places(text: Any) -> int:
    cleaned = str(text or "").strip().replace(",", "")
    return len(cleaned.split(".")[1]) if "." in cleaned else 0


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-") or "x"


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


# ── medicines and allergies ──────────────────────────────────────────────
@dataclass(frozen=True)
class MedicineEntry:
    name: str
    generic: str
    strength: str
    frequency: str
    since: date | None
    source: str  # "Medications" (the patient's list) or "Prescriptions"


def current_medicines(ctx: PatientContext) -> list[MedicineEntry]:
    """The patient's own medicine list plus what was prescribed in the last 90 days, one entry
    per generic name. A prescription carries no stop date, so "recent" is the honest limit."""
    found: dict[str, MedicineEntry] = {}

    def add(med: MedicineEntry) -> None:
        if med.generic and med.generic not in found:
            found[med.generic] = med

    for row in ctx.get("medications") or []:
        name = _clean(row.get("name"))
        add(
            MedicineEntry(
                name=name,
                generic=kb.canonical_drug(name),
                strength=_clean(row.get("strength")),
                frequency=_clean(row.get("frequency")),
                since=as_date(row.get("started_on")),
                source="Medications",
            )
        )
    cutoff = ctx.today - timedelta(days=RECENT_RX_DAYS)
    for rx in ctx.get("prescriptions") or []:
        if rx.get("origin") == "document":
            when = as_date(rx.get("date"))
            items = [
                {
                    "medicine": r.get("medicine"),
                    "strength": r.get("dosage"),
                    "frequency": r.get("frequency"),
                }
                for r in rx.get("rows") or []
            ]
        else:
            when = as_date(rx.get("issue_date"))
            items = rx.get("items") or []
        if when is None or when < cutoff:
            continue
        for item in items:
            name = _clean(item.get("medicine"))
            add(
                MedicineEntry(
                    name=name,
                    generic=kb.canonical_drug(name),
                    strength=_clean(item.get("strength")),
                    frequency=_clean(item.get("frequency")),
                    since=when,
                    source="Prescriptions",
                )
            )
    return list(found.values())


@dataclass(frozen=True)
class AllergyEntry:
    substance: str
    reaction: str
    severity: str  # severe | moderate | mild | unknown
    recorded: date | None


def allergy_entries(ctx: PatientContext) -> list[AllergyEntry]:
    out = []
    for row in ctx.get("allergies") or []:
        severity = _clean(row.get("severity")).casefold()
        out.append(
            AllergyEntry(
                substance=_clean(row.get("substance")),
                reaction=_clean(row.get("reaction")),
                severity=severity if severity in {"severe", "moderate", "mild"} else "unknown",
                recorded=as_date(row.get("recorded_at")),
            )
        )
    return [a for a in out if a.substance]


def _groups_of(name: str) -> set[str]:
    """The allergy groups a drug or an allergy name belongs to (by generic, group name or alias)."""
    text = kb.normalize_name(name)
    generic = kb.canonical_drug(name)
    found = set()
    if text in kb.ALLERGY_GROUP_ALIASES:
        found.add(kb.ALLERGY_GROUP_ALIASES[text])
    for group, members in kb.ALLERGY_GROUPS.items():
        if generic in members or text in members:
            found.add(group)
    return found


@dataclass(frozen=True)
class AllergyConflict:
    allergy: AllergyEntry
    group: str | None  # None: the very same substance
    drug: str
    note: str | None = None


def allergy_conflicts(allergies: list[AllergyEntry], drug: str) -> list[AllergyConflict]:
    """Each allergy `drug` conflicts with: the same substance, or the same group in the demo
    table. A cephalosporin beside a penicillin allergy is reported as a cross-reactivity note."""
    generic = kb.canonical_drug(drug)
    drug_groups = _groups_of(drug)
    found: list[AllergyConflict] = []
    for allergy in allergies:
        allergy_generic = kb.canonical_drug(allergy.substance)
        if allergy_generic and allergy_generic == generic:
            found.append(AllergyConflict(allergy, None, drug))
            continue
        shared = _groups_of(allergy.substance) & drug_groups
        if shared:
            found.append(AllergyConflict(allergy, min(shared), drug))
            continue
        for allergy_group in _groups_of(allergy.substance):
            for drug_group in drug_groups:
                note = kb.CROSS_REACTIVITY_NOTE.get((allergy_group, drug_group))
                if note:
                    found.append(AllergyConflict(allergy, drug_group, drug, note=note))
    return found


@dataclass(frozen=True)
class LabelEvidence:
    """One FDA label's mention of the other drug (see `interactions.py`)."""

    label_of: str
    effective: str
    via_class: str = ""
    quote: str = ""


@dataclass(frozen=True)
class InteractionHit:
    first: str
    second: str
    severity: str  # critical | warning (curated table) | label (an FDA label mention only)
    text: str
    source: str = "curated"  # curated | fda_label
    evidence: tuple[LabelEvidence, ...] = ()


def _evidence(a: str, b: str) -> tuple[LabelEvidence, ...]:
    return tuple(
        LabelEvidence(m.label_of, m.effective, m.via_class, m.quote)
        for m in interactions.lookup(a, b)
    )


def _label_text(evidence: tuple[LabelEvidence, ...], a: str, b: str) -> str:
    if len(evidence) > 1:
        return "FDA drug labels mention this combination in their drug-interactions sections."
    only = evidence[0]
    other = b if only.label_of == a else a
    via = f" (as part of the class {only.via_class})" if only.via_class else ""
    return (
        f"The FDA label for {only.label_of} mentions {other}{via} in its drug-interactions section."
    )


def interactions_between(drug: str, others: list[str]) -> list[InteractionHit]:
    """What the curated table and the FDA-label snapshot say between `drug` and each of `others`.
    A curated pair keeps its severity and gains the label sentence when a label says something
    too; a pair only a label mentions has severity "label" (a mention to review, not a rating)."""
    a = kb.canonical_drug(drug)
    hits = []
    for other in others:
        b = kb.canonical_drug(other)
        if not a or not b or a == b:
            continue
        evidence = _evidence(a, b)
        entry = kb.INTERACTIONS.get(frozenset({a, b}))
        if entry:
            hits.append(InteractionHit(a, b, entry[0], entry[1], "curated", evidence))
        elif evidence:
            hits.append(
                InteractionHit(a, b, "label", _label_text(evidence, a, b), "fda_label", evidence)
            )
    return hits


def interactions_among(drugs: list[str]) -> list[InteractionHit]:
    """Every pair among `drugs` the two sources say something about, each pair once."""
    generics = list(dict.fromkeys(kb.canonical_drug(d) for d in drugs if kb.canonical_drug(d)))
    hits = []
    for i, first in enumerate(generics):
        hits.extend(interactions_between(first, generics[i + 1 :]))
    return hits


def not_covered(names: list[str]) -> list[str]:
    """The medicines (as written) that neither source has any data for, once each: an
    interaction check that says nothing about them has not checked them."""
    out: list[str] = []
    for name in names:
        if name and not interactions.is_known(name) and name not in out:
            out.append(name)
    return out


# ── lab readings ─────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Reading:
    name: str  # as written on the report
    canon: str | None  # canonical test name, when known
    raw: str  # the result as written
    value: Decimal | None  # a plain number, else None
    unit: str
    reference_range: str
    flag: str | None  # high | low | normal | critical | abnormal | check | None
    flag_source: str | None  # printed | calculated | None
    day: date | None
    report: str  # the report's title (or "Lab report")


def lab_readings(ctx: PatientContext) -> list[Reading]:
    out: list[Reading] = []
    for report in ctx.get("lab_reports") or []:
        day = as_date(report.get("date"))
        title = _clean(report.get("title")) or "Lab report"
        for row in report.get("rows") or []:
            name = _clean(row.get("test_name"))
            raw = _clean(row.get("result"))
            if not name or not raw:
                continue
            reference_range = _clean(row.get("reference_range"))
            flag = _clean(row.get("flag")).casefold() or None
            source = _clean(row.get("flag_source")).casefold() or None
            if flag is None and (calc := lab_flags.calculated_flag(raw, reference_range)):
                flag, source = calc.casefold(), "calculated"
            out.append(
                Reading(
                    name=name,
                    canon=kb.canonical_test(name),
                    raw=raw,
                    value=_decimal(raw),
                    unit=_clean(row.get("unit")),
                    reference_range=reference_range,
                    flag=flag,
                    flag_source=source,
                    day=day,
                    report=title,
                )
            )
    return _resolve_checks(out)


def _resolve_checks(readings: list[Reading]) -> list[Reading]:
    """`check` means "this may have lost a decimal point". A neighbouring reading of the same test in
    the same unit within a factor of two shows the magnitude is real (LDL 130 and then 150, against
    0-100): that reading is then simply high or low against its range."""
    groups: dict[tuple[str, str], list[Reading]] = {}
    for r in readings:
        groups.setdefault(
            (r.canon or kb.normalize_name(r.name), kb.normalize_name(r.unit)), []
        ).append(r)
    resolved: dict[int, Reading] = {}
    for rows in groups.values():
        for r in rows:
            if r.flag != "check" or r.value is None:
                continue
            near = any(
                o is not r
                and o.value not in (None, Decimal(0))
                and Decimal("0.5") <= r.value / o.value <= 2
                for o in rows
            )
            if not near:
                continue
            low, high = lab_flags.reference_limits(r.reference_range)
            verdict = (
                "high"
                if high is not None and r.value > high
                else "low"
                if low is not None and r.value < low
                else None
            )
            if verdict:
                resolved[id(r)] = replace(r, flag=verdict)
    return [resolved.get(id(r), r) for r in readings]


def series_by_test(readings: list[Reading]) -> dict[str, list[Reading]]:
    """Readings of one test (same canonical name, or the same written name) in the same unit as
    the newest one, oldest first. Undated readings sort first, so they never count as the newest
    when a dated one exists."""
    groups: dict[str, list[Reading]] = {}
    for r in readings:
        groups.setdefault(r.canon or kb.normalize_name(r.name), []).append(r)
    out: dict[str, list[Reading]] = {}
    for key, rows in groups.items():
        ordered = sorted(rows, key=lambda r: (r.day is not None, r.day or date.min))
        unit = kb.normalize_name(ordered[-1].unit)
        out[key] = [r for r in ordered if kb.normalize_name(r.unit) == unit]
    return out


@dataclass(frozen=True)
class LabFinding:
    latest: Reading
    previous: Reading | None
    out_of_range: bool
    direction: str | None  # rising | falling | None
    run: int  # consecutive steps in that direction, ending at the newest reading
    worsening: bool
    difference: str | None  # absolute change newest vs previous, as text with the stated precision
    count: int


def finding_of(series: list[Reading]) -> LabFinding:
    latest = series[-1]
    previous = series[-2] if len(series) > 1 else None
    out_of_range = (latest.flag or "") in _OUT_OF_RANGE
    direction = None
    run = 0
    difference = None
    # a trend needs dated, numeric readings
    numeric = [r for r in series if r.value is not None and r.day is not None]
    if len(numeric) >= 2 and numeric[-1] is latest:
        if latest.value > numeric[-2].value:
            direction = "rising"
        elif latest.value < numeric[-2].value:
            direction = "falling"
        if direction:
            for newer, older in zip(reversed(numeric[1:]), reversed(numeric[:-1]), strict=False):
                step = newer.value - older.value
                if (step > 0) == (direction == "rising") and step != 0:
                    run += 1
                else:
                    break
            places = max(_places(numeric[-1].raw), _places(numeric[-2].raw))
            diff = abs(numeric[-1].value - numeric[-2].value)
            difference = f"{diff:.{places}f}"
    high = (latest.flag or "") in {"high", "critical"}
    low = (latest.flag or "") == "low"
    worsening = (high and direction == "rising") or (low and direction == "falling")
    return LabFinding(
        latest, previous, out_of_range, direction, run, worsening, difference, len(series)
    )


# ── the result ───────────────────────────────────────────────────────────
@dataclass
class Facts:
    highlights: list[Highlight] = field(default_factory=list)
    computed_values: set[str] = field(default_factory=set)
    medicines: list[MedicineEntry] = field(default_factory=list)
    allergies: list[AllergyEntry] = field(default_factory=list)
    findings: dict[str, LabFinding] = field(default_factory=dict)
    not_shared: list[str] = field(default_factory=list)


def _lab_highlight(key: str, finding: LabFinding, computed: set[str]) -> Highlight | None:
    latest = finding.latest
    flag = latest.flag or ""
    within_rising = not finding.out_of_range and finding.direction == "rising" and finding.run >= 2
    if flag == "check":
        severity = "warning"
    elif flag == "critical" or (finding.out_of_range and finding.worsening):
        severity = "critical"
    elif finding.out_of_range or within_rising:
        severity = "warning"
    else:
        return None

    value = f"{latest.raw} {latest.unit}".strip()
    parts = []
    if latest.reference_range:
        word = {"high": "above", "low": "below", "critical": "far outside"}.get(flag)
        parts.append(
            f"Reference {latest.reference_range}"
            + (f", the result is {word} it" if word and not finding.worsening else "")
            + "."
        )
    if flag == "check":
        parts.append(
            "The number may have lost a decimal point when the document was read; check the "
            "original report."
        )
    if finding.previous is not None and finding.direction and finding.difference:
        prev = finding.previous
        when = f" on {fmt_date(prev.day)}" if prev.day else ""
        verb = "Up" if finding.direction == "rising" else "Down"
        parts.append(
            f"{verb} from {prev.raw}{when} (a change of {finding.difference})"
            + (
                f"; {finding.direction} for {finding.run} consecutive readings."
                if finding.run >= 2
                else "."
            )
        )
        computed.add(finding.difference)
        if finding.run >= 2:
            computed.add(str(finding.run))
    if finding.count >= 2:
        computed.add(str(finding.count))
    if latest.day:
        parts.append(f"Report dated {fmt_date(latest.day)}.")
    if latest.flag_source == "calculated":
        parts.append("Flag calculated from the stated range, not printed on the report.")
    return Highlight(
        id=f"lab-{_slug(key)}",
        severity=severity,  # type: ignore[arg-type]
        title=f"{latest.canon or latest.name} {value}".strip(),
        detail=" ".join(parts),
        source="Lab reports",
    )


def _allergy_highlight(entry: AllergyEntry) -> Highlight:
    severity = {"severe": "critical", "moderate": "warning", "mild": "ok"}.get(
        entry.severity, "warning"
    )
    parts = []
    parts.append(
        f"{entry.substance}, {entry.severity}."
        if entry.severity != "unknown"
        else f"{entry.substance}, severity not recorded."
    )
    if entry.reaction:
        parts.append(f"Reaction: {entry.reaction}.")
    if entry.recorded:
        parts.append(f"Recorded {fmt_date(entry.recorded)}.")
    return Highlight(
        id=f"allergy-{_slug(entry.substance)}",
        severity=severity,  # type: ignore[arg-type]
        title="Allergy on file",
        detail=" ".join(parts),
        source="Allergies",
    )


def build_facts(ctx: PatientContext) -> Facts:
    facts = Facts()
    computed = facts.computed_values
    highlights: list[Highlight] = []

    # 1. allergies, and which of the current medicines they conflict with
    facts.allergies = allergy_entries(ctx)
    facts.medicines = current_medicines(ctx)
    if not ctx.is_shared("allergies"):
        facts.not_shared.append("allergies")
        highlights.append(
            Highlight(
                id="allergies-not-shared",
                severity="warning",
                title="Allergies not shared",
                detail=(
                    "The patient has not shared allergies with you, so no allergy check was run. "
                    "Ask the patient."
                ),
                source="Allergies",
            )
        )
    else:
        highlights.extend(_allergy_highlight(a) for a in facts.allergies)
        if facts.allergies:
            computed.add(str(len(facts.allergies)))
        for med in facts.medicines:
            for conflict in allergy_conflicts(facts.allergies, med.name):
                what = (
                    "the same substance"
                    if conflict.group is None
                    else f"the {conflict.group} group"
                )
                detail = (
                    f"{med.name} ({med.source.lower()}) matches the recorded allergy to "
                    f"{conflict.allergy.substance} ({what}). Review before continuing."
                )
                if conflict.note:
                    detail = (
                        f"{med.name} is in a different group from the recorded allergy to "
                        f"{conflict.allergy.substance}. {conflict.note}"
                    )
                highlights.append(
                    Highlight(
                        id=f"allergy-conflict-{_slug(conflict.allergy.substance)}-{_slug(med.generic)}",
                        severity="warning" if conflict.note else "critical",
                        title=f"{med.name} and allergy to {conflict.allergy.substance}",
                        detail=detail,
                        source="Allergies, Medications",
                    )
                )

    # 2. labs
    if ctx.is_shared("lab_reports"):
        facts.findings = {k: finding_of(s) for k, s in series_by_test(lab_readings(ctx)).items()}
        for key, finding in facts.findings.items():
            if (h := _lab_highlight(key, finding, computed)) is not None:
                highlights.append(h)
    else:
        facts.not_shared.append("lab_reports")

    # 3. medicines and interactions
    if not ctx.is_shared("medications") and not ctx.is_shared("prescriptions"):
        facts.not_shared.append("medications")
        highlights.append(
            Highlight(
                id="medications-not-shared",
                severity="warning",
                title="Medicines not shared",
                detail="The patient has not shared medicines or prescriptions with you.",
                source="Medications",
            )
        )
    else:
        hits = interactions_among([m.name for m in facts.medicines])
        for hit in (h for h in hits if h.source == "curated"):
            highlights.append(
                Highlight(
                    id=f"interaction-{_slug(hit.first)}-{_slug(hit.second)}",
                    severity="critical" if hit.severity == "critical" else "warning",
                    title=f"Interaction: {hit.first} and {hit.second}",
                    detail=f"{hit.text} From the curated table, which is not a complete check.",
                    source="Medications",
                )
            )
        mentioned = [f"{h.first} with {h.second}" for h in hits if h.source == "fda_label"]
        if mentioned:
            # one finding for all of them: a label names many combinations, and a list of
            # single-line alerts would bury the few that matter. The sentences are in the check.
            shown = mentioned[:6] + (["others"] if len(mentioned) > 6 else [])
            highlights.append(
                Highlight(
                    id="label-mentions",
                    severity="warning",
                    title="FDA label mentions to review",
                    detail=(
                        "The FDA drug labels mention these combinations among the current "
                        f"medicines: {'; '.join(shown)}. Ask the assistant for the label text. "
                        "This comes from label text and is not a complete check."
                    ),
                    source="Medications",
                )
            )
        names = (
            ", ".join(f"{m.name} {m.strength}".strip() for m in facts.medicines) or "none on file"
        )
        if facts.medicines:
            computed.add(str(len(facts.medicines)))
        if not hits and len(facts.medicines) >= 2:
            detail = f"{names}. {kb.INTERACTION_NONE_NOTE}"
        elif not facts.medicines:
            detail = "No current medicines on file."
        else:
            detail = f"{names}."
        if len(facts.medicines) >= 2 and (gaps := not_covered([m.name for m in facts.medicines])):
            detail += f" Not covered by the interaction data: {', '.join(gaps)}."
        highlights.append(
            Highlight(
                id="meds-current",
                severity="ok",
                title="Current medicines",
                detail=detail,
                source="Medications",
            )
        )

    highlights.sort(key=lambda h: _SEVERITY_ORDER[h.severity])
    facts.highlights = highlights
    return facts


def sources_read(ctx: PatientContext) -> list[str]:
    """Labels of the sections that were shared (and so read), in a stable order."""
    return [label for key, label in SECTION_LABELS.items() if ctx.is_shared(key)]


# ── a plain summary with no model (the fallback, and the model's input) ──
def age_of(ctx: PatientContext) -> int | None:
    basics = ctx.get("basics")
    born = as_date(basics.get("date_of_birth")) if isinstance(basics, dict) else None
    if born is None:
        return None
    years = ctx.today.year - born.year - ((ctx.today.month, ctx.today.day) < (born.month, born.day))
    return years if 0 <= years < 150 else None


def _condition_names(ctx: PatientContext) -> list[str]:
    return [
        c for c in dict.fromkeys(_clean(r.get("name")) for r in ctx.get("conditions") or []) if c
    ]


def rules_summary(ctx: PatientContext, facts: Facts) -> str:
    """The summary written from facts alone: used when no model answered."""
    sentences = []
    age = age_of(ctx)
    conditions = _condition_names(ctx)
    lead = f"{age} year old patient" if age is not None else "Patient"
    if conditions:
        sentences.append(f"{lead} with {', '.join(conditions)} on file.")
    elif ctx.is_shared("conditions"):
        sentences.append(f"{lead} with no chronic conditions on file.")
    else:
        sentences.append(f"{lead}. Conditions are not shared.")
    if "allergies" in facts.not_shared:
        sentences.append("Allergies are not shared.")
    elif facts.allergies:
        sentences.append(
            "Allergies on file: "
            + ", ".join(f"{a.substance} ({a.severity})" for a in facts.allergies)
            + "."
        )
    else:
        sentences.append("No allergies on file.")
    if "medications" in facts.not_shared:
        sentences.append("Medicines are not shared.")
    elif facts.medicines:
        sentences.append("Current medicines: " + ", ".join(m.name for m in facts.medicines) + ".")
    critical = sum(h.severity == "critical" for h in facts.highlights)
    warning = sum(h.severity == "warning" for h in facts.highlights)
    if critical or warning:
        sentences.append(f"{critical} critical and {warning} warning findings are listed below.")
    return " ".join(sentences)


def prompt_facts(
    ctx: PatientContext, facts: Facts, briefing: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The JSON the model is given to phrase a summary from. No ids, no names, no document text.
    `briefing` adds the care gaps and what is new since the last visit (brief.py)."""
    latest_labs = [
        {
            "test": f.latest.canon or f.latest.name,
            "result": f"{f.latest.raw} {f.latest.unit}".strip(),
            "reference": f.latest.reference_range or None,
            "flag": f.latest.flag,
            "date": f.latest.day.isoformat() if f.latest.day else None,
        }
        for f in facts.findings.values()
    ]
    out = {
        "age_years": age_of(ctx),
        "conditions": _condition_names(ctx),
        "allergies": [
            {"substance": a.substance, "severity": a.severity, "reaction": a.reaction or None}
            for a in facts.allergies
        ],
        "current_medicines": [
            {"name": m.name, "strength": m.strength or None, "frequency": m.frequency or None}
            for m in facts.medicines
        ],
        "latest_labs": latest_labs,
        "findings": [
            {"severity": h.severity, "title": h.title, "detail": h.detail} for h in facts.highlights
        ],
        "not_shared_by_patient": facts.not_shared,
        "computed_values": sorted(facts.computed_values),
        "check_wording": {
            "interactions_none": kb.INTERACTION_NONE_NOTE,
            "allergy_groups_none": kb.ALLERGY_CLASS_NONE_NOTE,
        },
    }
    if briefing:
        out["briefing"] = briefing
    return out
