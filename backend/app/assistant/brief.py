"""The consultation briefing, worked out in CODE from the records the consent gateway returned
(pure: no database, no clock, no network).

What a doctor wants when a patient is opened: who this is, what needs attention, what is new since
the last visit, which routine checks look overdue, and what to ask. The model never decides any of
it. It may phrase a short narrative from these facts (`service`), and every number stated here (a day
count, an interval) is registered in `computed_values` so the answer check accepts it and refuses a
number the model made up.

A section the patient did not share is "not shared", never a gap and never "none": care gaps need the
lab reports, "since the last visit" needs the visits. The care-gap intervals are common monitoring
defaults (`knowledge.CARE_RULES`), not a diagnosis and not an order: the page says so, and the doctor
decides. Questions are things the doctor may put to the patient; they hold no diagnosis and no dose.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from app.assistant import facts as fx
from app.assistant import knowledge as kb
from app.assistant.schemas import (
    BriefItem,
    CareGap,
    PatientBanner,
    PatientContext,
    Snapshot,
)

MAX_QUESTIONS = 6


@dataclass
class Brief:
    patient: PatientBanner
    snapshot: Snapshot
    since_last_visit: list[BriefItem] = field(default_factory=list)
    care_gaps: list[CareGap] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    not_shared: list[str] = field(default_factory=list)
    computed_values: set[str] = field(default_factory=set)


def _iso(value: Any) -> str | None:
    day = fx.as_date(value)
    return day.isoformat() if day else None


def last_visit_day(ctx: PatientContext) -> date | None:
    days = [fx.as_date(v.get("at")) for v in ctx.get("visits") or []]
    days = [d for d in days if d]
    return max(days) if days else None


def _conditions_stated(ctx: PatientContext) -> list[str]:
    """Condition names as the record states them: the conditions list plus visit diagnoses."""
    names = [str(c.get("name") or "") for c in ctx.get("conditions") or []]
    for visit in ctx.get("visits") or []:
        names += [str(d.get("description") or "") for d in visit.get("diagnoses") or []]
    return [n for n in dict.fromkeys(kb.normalize_name(n) for n in names) if n]


def lab_report_title(report: dict[str, Any]) -> str:
    """One line for a lab report: its first results as written, flagged ones marked."""
    parts = []
    for r in report.get("rows") or []:
        name = kb.canonical_test(r.get("test_name")) or fx._clean(r.get("test_name"))
        result = fx._clean(r.get("result"))
        if name and result:
            unit = fx._clean(r.get("unit"))
            flag = fx._clean(r.get("flag")).casefold()
            mark = f" ({flag})" if flag in {"high", "low", "critical"} else ""
            parts.append(f"{name} {result}{' ' + unit if unit else ''}{mark}")
    return "; ".join(parts[:5]) or "Lab report"


def prescription_names(rx: dict[str, Any]) -> tuple[date | None, list[str]]:
    """`(date, medicine names)` of a prescription, whichever kind it is."""
    if rx.get("origin") == "document":
        return fx.as_date(rx.get("date")), [
            fx._clean(r.get("medicine")) for r in rx.get("rows") or []
        ]
    return fx.as_date(rx.get("issue_date")), [
        fx._clean(i.get("medicine")) for i in rx.get("items") or []
    ]


def _since_last_visit(ctx: PatientContext, last: date | None) -> list[BriefItem]:
    if last is None:
        return []
    items: list[BriefItem] = []
    for report in ctx.get("lab_reports") or []:
        day = fx.as_date(report.get("date"))
        if day is None or day <= last:
            continue
        items.append(BriefItem(kind="lab", title=lab_report_title(report), date=day.isoformat()))
    for rx in ctx.get("prescriptions") or []:
        day, names = prescription_names(rx)
        if day is None or day <= last:
            continue
        items.append(
            BriefItem(
                kind="prescription",
                title=", ".join(n for n in names if n) or "Prescription",
                date=day.isoformat(),
            )
        )
    return sorted(items, key=lambda i: (i.date, i.kind), reverse=True)


def _care_gaps(ctx: PatientContext, computed: set[str]) -> list[CareGap]:
    if not ctx.is_shared("lab_reports"):
        return []
    stated = _conditions_stated(ctx)
    series = fx.series_by_test(fx.lab_readings(ctx))
    gaps: list[CareGap] = []
    seen: set[str] = set()
    for rule in kb.CARE_RULES:
        if rule.test in seen or not any(w in name for name in stated for w in rule.words):
            continue
        seen.add(rule.test)
        readings = [r for r in series.get(rule.test, []) if r.day is not None]
        computed.add(str(rule.interval_days))
        if not readings:
            gaps.append(
                CareGap(
                    id=f"gap-{kb.normalize_name(rule.test).replace(' ', '-')}",
                    test=rule.test,
                    status="overdue",
                    last_done=None,
                    days=None,
                    interval_days=rule.interval_days,
                    detail=f"No {rule.test} result is on file. A check about every {rule.interval_days} days is usual for {rule.reason}.",
                )
            )
            continue
        last = max(r.day for r in readings)
        days = (ctx.today - last).days
        computed.add(str(days))
        overdue = days > rule.interval_days
        detail = (
            f"{rule.test} was last done on {last.isoformat()} ({days} days ago); about every "
            f"{rule.interval_days} days is usual for {rule.reason}."
        )
        gaps.append(
            CareGap(
                id=f"gap-{kb.normalize_name(rule.test).replace(' ', '-')}",
                test=rule.test,
                status="overdue" if overdue else "up_to_date",
                last_done=last.isoformat(),
                days=days,
                interval_days=rule.interval_days,
                detail=detail,
            )
        )
    gaps.sort(key=lambda g: (g.status != "overdue", g.test))
    return gaps


def _questions(facts: fx.Facts, gaps: list[CareGap], since: list[BriefItem]) -> list[str]:
    out: list[str] = []

    def add(text: str) -> None:
        if text not in out:
            out.append(text)

    for finding in facts.findings.values():
        if not (finding.out_of_range or finding.worsening):
            continue
        canon = finding.latest.canon
        add(
            kb.QUESTIONS_BY_TEST.get(
                canon or "", kb.QUESTION_GENERIC_TEST.format(test=canon or finding.latest.name)
            )
        )
    if any(a.severity == "severe" for a in facts.allergies):
        add(kb.QUESTION_ALLERGY)
    for h in facts.highlights:
        if h.id.startswith("allergy-conflict-"):
            add(kb.QUESTION_CONFLICT)
        if h.id.startswith("interaction-"):
            add(kb.QUESTION_INTERACTION)
        if h.id == "label-mentions":
            add(kb.QUESTION_LABEL_MENTIONS)
    for gap in gaps:
        if gap.status == "overdue":
            add(kb.QUESTION_GAP.format(test=gap.test))
    if since:
        add(kb.QUESTION_SINCE)
    if facts.medicines:
        add(kb.QUESTION_ADHERENCE)
    return out[:MAX_QUESTIONS]


def build_brief(ctx: PatientContext, facts: fx.Facts) -> Brief:
    computed: set[str] = set()
    last = last_visit_day(ctx)
    age = fx.age_of(ctx)
    basics = ctx.get("basics") if isinstance(ctx.get("basics"), dict) else {}
    banner = PatientBanner(
        age_years=age,
        gender=(basics.get("gender") or None) if basics else None,
        last_visit=last.isoformat() if last else None,
    )
    snapshot = Snapshot(
        age_years=age,
        gender=banner.gender,
        conditions=[
            fx._clean(c.get("name"))
            for c in ctx.get("conditions") or []
            if fx._clean(c.get("name"))
        ],
        medicines=[f"{m.name} {m.strength}".strip() for m in facts.medicines],
        allergies=[
            f"{a.substance} ({a.severity})" if a.severity != "unknown" else a.substance
            for a in facts.allergies
        ],
    )
    since = _since_last_visit(ctx, last)
    gaps = _care_gaps(ctx, computed)
    if since:
        computed.add(str(len(since)))
    not_shared = [s for s in ("visits", "lab_reports") if not ctx.is_shared(s)]
    return Brief(
        patient=banner,
        snapshot=snapshot,
        since_last_visit=since,
        care_gaps=gaps,
        questions=_questions(facts, gaps, since),
        not_shared=not_shared,
        computed_values=computed,
    )
