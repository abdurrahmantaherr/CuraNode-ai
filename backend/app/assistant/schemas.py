"""Shapes of the Doctor Assistant: what the API returns and what the pure modules pass around.

`PatientContext` is plain data (dicts and lists the consent gateway returned), never a model row:
the assistant never touches a clinical table itself. A section the doctor's grant does not cover is
`None` in `sections` (never an empty list), so "not shared" and "nothing on file" stay different.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Severity = Literal["critical", "warning", "ok"]
SummaryBy = Literal["ai", "rules"]


class Highlight(BaseModel):
    """One flagged finding. Worked out in code and worded from a template, never by the model."""

    id: str
    severity: Severity
    title: str
    detail: str
    source: str


# ── the consultation briefing ────────────────────────────────────────────
class PatientBanner(BaseModel):
    """What the workspace header shows. No name or id: the page already knows them."""

    age_years: int | None = None
    gender: str | None = None
    last_visit: str | None = None  # ISO date of the newest visit, None when not shared or none


class Snapshot(BaseModel):
    age_years: int | None = None
    gender: str | None = None
    conditions: list[str] = Field(default_factory=list)
    medicines: list[str] = Field(default_factory=list)
    allergies: list[str] = Field(default_factory=list)


class BriefItem(BaseModel):
    kind: Literal["lab", "prescription"]
    title: str
    date: str


class CareGap(BaseModel):
    id: str
    test: str
    status: Literal["overdue", "up_to_date"]
    last_done: str | None = None
    days: int | None = None
    interval_days: int
    detail: str


class SummaryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    force: bool = False


class SummaryOut(BaseModel):
    summary: str
    summary_by: SummaryBy
    highlights: list[Highlight]
    sources: list[str]
    generated_at: str
    # The consultation briefing (brief.py): all of it worked out in code from the shared record.
    patient: PatientBanner = Field(default_factory=lambda: PatientBanner())
    snapshot: Snapshot = Field(default_factory=lambda: Snapshot())
    since_last_visit: list[BriefItem] = Field(default_factory=list)
    care_gaps: list[CareGap] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    not_shared: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class PatientContext:
    """Everything the assistant may know about one patient, as the doctor's grant allows.

    `sections[name]` is the gateway's rich form of that section (a list; `basics` is a dict), or
    `None` when the section is not shared."""

    sections: dict[str, Any]
    today: date
    shared: frozenset[str] = field(default_factory=frozenset)

    def get(self, name: str) -> Any:
        return self.sections.get(name)

    def is_shared(self, name: str) -> bool:
        return self.sections.get(name) is not None


class Turn(BaseModel):
    """One earlier message the browser sends back. Untrusted: it only gives the model the thread of
    the conversation; every fact in an answer must still come from a tool called in THIS turn."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=2000)


class ChatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=1000)
    history: list[Turn] = Field(default_factory=list, max_length=6)

    @field_validator("message")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("empty")
        return value


class Source(BaseModel):
    kind: Literal["records", "demo_table", "fda_label", "faq"]
    label: str
    date: str | None = None


class ChatOut(BaseModel):
    answer: str
    sources: list[Source]
    not_found: bool
    # True when every number, date and drug name in the answer was found in this turn's tool
    # results (or computed by code) and no rule was broken. A False answer is never shown as text.
    verified: bool
    # who wrote it: the model (`ai`) or code from the tool results (`rules`, see answers.py)
    answered_by: Literal["ai", "rules"] = "ai"
    # claims the check could not confirm and replaced with a marker (claim-level check)
    unconfirmed: int = 0
    # one line saying how this answer was made when that is not the usual way (translated)
    note: str = ""
    # up to three one-click questions, in the doctor's language (followups.py)
    followups: list[str] = Field(default_factory=list)
