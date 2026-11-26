"""S1: every string the away-day pages and notices show exists in English and Urdu (FR28).

Modelled on `test_queue_i18n.py`. It reads the four templates the feature added or
changed (the two admin pages, the patient's row and appointment page) and the admin
page's Python for the keys they use, then checks each exists in both catalogues with
the same placeholders and a real Urdu text. `test_away_web_admin.py` has its own scan
of the two admin templates; this file adds the patient-side templates, the keys
that are built at run time or raised by the service, and the Urdu quality checks.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
from app.db import types as dbtypes
from app.i18n.catalogue import missing_keys
from app.queueing.schemas import REFUSAL_REASONS
from app.schedule.schemas import MAX_AWAY_DAYS, AwayCreate
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
MESSAGES = ROOT / "backend" / "app" / "i18n" / "messages"
TEMPLATES = ROOT / "frontend" / "templates"
TEMPLATE_FILES = [
    TEMPLATES / "admin" / "schedules.html",
    TEMPLATES / "admin" / "schedule_doctor.html",
    TEMPLATES / "booking" / "_row.html",
    TEMPLATES / "booking" / "appointment.html",
]
# The admin page's handlers, and the service whose refusals the page shows by key.
PYTHON_FILES = [
    ROOT / "backend" / "app" / "web" / "admin_schedule.py",
    ROOT / "backend" / "app" / "schedule" / "admin_service.py",
]

IN_TEMPLATE = re.compile(r"""\bt\(\s*'([a-z0-9_.]+)'""")
IN_PYTHON = re.compile(r'"((?:adminsched|errors|nav)\.[a-z0-9_.]+)"')
PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
URDU_LETTER = re.compile(r"[\u0600-\u06ff]")  # the Arabic script block

# Named on purpose: these are the keys the feature is about, so a scan that quietly
# stopped finding one of them could not hide its removal.
EXPLICIT = {
    "nav.schedules",
    "errors.away_span_too_long",
    "errors.queue_doctor_away",
    "booking.away.badge",
    "booking.away.banner",
}
# Looked up by building the key, which no scan of the source can see.
BUILT = (
    {f"adminsched.kind.{kind}" for kind in ("leave", "emergency")}  # the entry's kind
    | {f"weekday.{n}" for n in range(7)}  # the weekly hours and the day names
    | {f"errors.queue_{reason}" for reason in REFUSAL_REASONS}  # QueueRefused
)
# The feature's own keys, for the text checks below.
AWAY_PREFIXES = ("adminsched.", "booking.away.")
AWAY_EXACT = {"nav.schedules", "errors.away_span_too_long", "errors.queue_doctor_away"}


def catalogue(locale: str) -> dict[str, str]:
    return json.loads((MESSAGES / f"{locale}.json").read_text(encoding="utf8"))


def keys_scanned() -> set[str]:
    """Only the keys the source files themselves name."""
    used: set[str] = set()
    for path in TEMPLATE_FILES:
        used |= set(IN_TEMPLATE.findall(path.read_text(encoding="utf8")))
    for path in PYTHON_FILES:
        used |= set(IN_PYTHON.findall(path.read_text(encoding="utf8")))
    return used


def keys_used() -> set[str]:
    return keys_scanned() | EXPLICIT | BUILT


def away_keys() -> list[str]:
    en = catalogue("en")
    return sorted(k for k in en if k.startswith(AWAY_PREFIXES) or k in AWAY_EXACT)


def test_the_scan_finds_the_away_keys():
    scanned = keys_scanned()
    assert len(scanned) > 40
    assert {
        "adminsched.title",  # an admin template
        "adminsched.saved.away_exists",  # the admin page's Python
        "booking.away.badge",  # the patient's row
        "booking.away.banner",  # the patient's appointment page
        "errors.schedule_nothing_to_block",  # raised by admin_service
    } <= scanned


def test_the_check_in_refusal_is_one_the_queue_can_raise():
    assert "doctor_away" in REFUSAL_REASONS  # `errors.queue_doctor_away` is built from it


def test_every_key_the_away_pages_use_exists_in_both_languages():
    en, ur = catalogue("en"), catalogue("ur")
    missing = sorted(k for k in keys_used() if k not in en or k not in ur)
    assert not missing, missing


def test_no_key_is_missing_from_urdu_anywhere():
    assert missing_keys()["ur"] == []


def test_urdu_has_no_away_key_that_english_lacks():
    en, ur = catalogue("en"), catalogue("ur")
    stray = sorted(
        k for k in ur if (k.startswith(AWAY_PREFIXES) or k in AWAY_EXACT) and k not in en
    )
    assert not stray, stray


def test_every_adminsched_key_in_the_catalogue_is_used_by_a_page():
    """A key left in the catalogue after its page stopped using it is dead text."""
    used = keys_used()
    unused = sorted(k for k in catalogue("en") if k.startswith("adminsched.") and k not in used)
    assert not unused, unused


@pytest.mark.parametrize("key", away_keys())
def test_placeholders_match_between_the_languages(key):
    en, ur = catalogue("en"), catalogue("ur")
    assert set(PLACEHOLDER.findall(en[key])) == set(PLACEHOLDER.findall(ur[key])), key


def test_the_banner_takes_the_doctor_and_the_day_and_the_badge_takes_nothing():
    """The template passes `doctor=` and `day=`; a renamed placeholder would show raw."""
    for locale in ("en", "ur"):
        messages = catalogue(locale)
        assert set(PLACEHOLDER.findall(messages["booking.away.banner"])) == {"doctor", "day"}
        assert PLACEHOLDER.findall(messages["booking.away.badge"]) == []


@pytest.mark.parametrize("key", away_keys())
def test_the_urdu_text_is_urdu_and_not_a_copy_of_the_english(key):
    en, ur = catalogue("en"), catalogue("ur")
    assert ur[key] != en[key], key
    assert URDU_LETTER.search(ur[key]), key


def test_the_patient_notice_does_not_name_a_reason():
    """The reason is for the admin and the doctor only (design 5.5)."""
    for locale in ("en", "ur"):
        messages = catalogue(locale)
        for key in ("booking.away.badge", "booking.away.banner"):
            assert "{reason}" not in messages[key], (locale, key)


def _refusal(**values) -> str:
    today = dbtypes.today_pk()
    base = {"date_from": today.isoformat(), "date_to": today.isoformat()}
    with pytest.raises(ValidationError) as caught:
        AwayCreate.model_validate({**base, **values})
    return caught.value.errors()[0]["msg"]


def test_every_refusal_the_form_can_raise_has_a_message_in_both_languages():
    """The form's checks raise keys that live in `schedule/schemas.py`, not in the page."""
    today = dbtypes.today_pk()
    day = timedelta(days=1)
    kinds = {
        "past day": _refusal(date_from=(today - day).isoformat()),
        "to before from": _refusal(date_from=(today + day).isoformat()),
        "over the limit": _refusal(date_to=(today + timedelta(days=MAX_AWAY_DAYS)).isoformat()),
        "not a date": _refusal(date_from="soon"),
        "a lone start time": _refusal(start_time="09:00"),
        "end before start": _refusal(start_time="10:00", end_time="09:00"),
        "seconds in a time": _refusal(start_time="09:00:30", end_time="10:00"),
        "reason too long": _refusal(reason="x" * 201),
    }
    assert kinds["over the limit"] == "errors.away_span_too_long"
    en, ur = catalogue("en"), catalogue("ur")
    missing = sorted(
        f"{name}: {msg}" for name, msg in kinds.items() if msg not in en or msg not in ur
    )
    assert not missing, missing
