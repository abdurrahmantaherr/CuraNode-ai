"""Display rows for the doctor dashboard (D4 v1).

Pure functions only: no database access, no consent decisions. Who a doctor may
see is decided in `consent/service.py`; this module only formats what that
returns.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from ..db.models import Patient
from ..i18n.catalogue import translate
from ..profile.schemas import GENDERS

DASH = "—"


@dataclass(frozen=True)
class PatientRow:
    name: str
    age: str
    gender: str
    passport_no: str
    href: str
    # The Doctor Assistant's workspace for this patient (also the id, never the passport number).
    assistant_href: str = ""


def age_in_years(born: date | None, today: date) -> int | None:
    """Whole years since `born`; None when unknown or in the future."""
    if born is None or born > today:
        return None
    years = today.year - born.year
    if (today.month, today.day) < (born.month, born.day):
        years -= 1
    return years


def gender_label(value: str | None, locale: str) -> str:
    """The stored code as its translated label.

    The column is shared with the wider product, so a legacy value outside
    `GENDERS` is shown as stored rather than hidden.
    """
    code = (value or "").strip()
    if not code:
        return DASH
    return translate(f"gender.{code}", locale) if code in GENDERS else code


def build_rows(patients: Sequence[Patient], *, locale: str, today: date) -> list[PatientRow]:
    rows: list[PatientRow] = []
    for p in patients:
        age = age_in_years(p.date_of_birth, today)
        rows.append(
            PatientRow(
                name=p.full_name,
                age=str(age) if age is not None else DASH,
                gender=gender_label(p.gender, locale),
                passport_no=p.passport_no,
                # The id, not the passport number: paths reach the access log (P4 AC-12).
                href=f"/{locale}/doctor/patient/{p.id}",
                assistant_href=f"/{locale}/doctor/patient/{p.id}/assistant",
            )
        )
    return rows
