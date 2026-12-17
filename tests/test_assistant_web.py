"""Doctor Assistant pages (step 1: the screens, with sample data).

Access is already real: signed-out, wrong role and unverified doctors are sent away, and every
refusal for a patient (no grant, revoked, expired, unknown or malformed id) is the identical
"not found" page (D2). The words and the sample data reach the script as a JSON block.
"""

from __future__ import annotations

import json
import re

import pytest
from app.assistant import knowledge as kb
from app.db.models import Doctor, Patient, Profile, UserRole
from app.db.types import uuid7
from app.i18n.catalogue import missing_keys, translate
from markupsafe import escape

from tests.conftest import make_user
from tests.timeline_support import create_admin, create_doctor, create_patient, grant, login

INDEX = "/en/doctor/assistant"


def page(patient_id, loc: str = "en") -> str:
    return f"/{loc}/doctor/patient/{patient_id}/assistant"


def in_html(key: str, locale: str = "en", **params) -> str:
    return str(escape(translate(key, locale, **params)))


def config_of(html: str) -> dict:
    block = re.search(
        r'<script type="application/json" id="assistant-config">(.*?)</script>', html, re.DOTALL
    )
    assert block, "the page carries no assistant-config block"
    return json.loads(block.group(1))


# ── Fixtures ─────────────────────────────────────────────────────────────
@pytest.fixture
async def admin(db, clinic) -> Profile:
    return await create_admin(db, clinic)


@pytest.fixture
async def doctor(db, clinic, admin) -> Doctor:
    return await create_doctor(db, clinic, admin)


@pytest.fixture
async def patient(db) -> Patient:
    p = await create_patient(db)
    p.full_name = "Ayesha Raza"
    await db.commit()
    return p


@pytest.fixture
async def stranger(db) -> Patient:
    p = await create_patient(db, "stranger@x.com")
    p.full_name = "Never Shared"
    await db.commit()
    return p


async def share(db, patient: Patient, doctor: Doctor, **kw):
    return await grant(
        db, patient, grantee_type="doctor", grantee_id=doctor.id, sections=["allergies"], **kw
    )


# ── Who may open it ──────────────────────────────────────────────────────
@pytest.mark.parametrize("path", [INDEX, page(uuid7())])
async def test_signed_out_visitors_are_sent_to_sign_in(client, path):
    r = await client.get(path)
    assert r.status_code == 303 and r.headers["location"].startswith("/en/login")


async def test_a_patient_is_sent_to_their_own_area(client, patient):
    await login(client, "pat@x.com")
    for path in (INDEX, page(patient.id)):
        r = await client.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/en/patient"


async def test_a_doctor_awaiting_verification_is_sent_to_the_dashboard(client, db, clinic, patient):
    await make_user(db, email="pending@x.com", role=UserRole.DOCTOR, clinic_id=clinic.id)
    await login(client, "pending@x.com")
    for path in (INDEX, page(patient.id)):
        r = await client.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/en/doctor"


async def test_a_granted_doctor_opens_the_page(client, db, doctor, patient):
    await share(db, patient, doctor)
    await login(client, "dr@x.com")
    r = await client.get(page(patient.id))
    assert r.status_code == 200
    html = r.text
    assert "Ayesha Raza" in html
    assert "data-asst-log" in html and 'role="log"' in html and "data-asst-highlights" in html
    assert html.count("btn--primary") == 1  # Send is the one primary button
    assert "/static/js/assistant.js?v=" in html
    assert patient.passport_no not in html  # never in a page or a path
    assert str(patient.id) in page(patient.id) and patient.passport_no not in page(patient.id)


async def test_the_script_gets_its_words_and_the_sample_data_as_json(client, db, doctor, patient):
    await share(db, patient, doctor)
    await login(client, "dr@x.com")
    config = config_of((await client.get(page(patient.id))).text)
    assert config["patientId"] == str(patient.id) and config["locale"] == "en"
    strings = config["strings"]
    assert strings["step_retrieve"] == translate("assistant.step.retrieve", "en")
    assert strings["seconds_ago"] == translate("assistant.seconds_ago", "en")  # placeholder kept
    assert "{n}" in strings["seconds_ago"] and "{seconds}" in strings["error_rate"]
    assert config["api"] == {
        "summary": f"/api/v1/doctor/patients/{patient.id}/assistant/summary",
        "chat": f"/api/v1/doctor/patients/{patient.id}/assistant/chat",
        "chatStream": f"/api/v1/doctor/patients/{patient.id}/assistant/chat/stream",
    }
    assert "mock" not in config  # no sample data ships in the page any more


async def test_the_page_itself_carries_no_clinical_text(client, db, doctor, patient):
    from app.db.models import Allergy

    db.add(Allergy(id=uuid7(), patient_id=patient.id, substance="Penicillin", severity="severe"))
    await db.commit()
    await share(db, patient, doctor)
    await login(client, "dr@x.com")
    html = (await client.get(page(patient.id))).text
    assert "Penicillin" not in html  # the record is fetched through the API, not rendered here


# ── Urdu ─────────────────────────────────────────────────────────────────
async def test_the_urdu_page_is_right_to_left_and_translated(client, db, doctor, patient):
    await share(db, patient, doctor)
    await login(client, "dr@x.com")
    html = (await client.get(page(patient.id, "ur"))).text
    assert 'dir="rtl"' in html and 'lang="ur"' in html
    assert in_html("assistant.chat.title", "ur") in html
    assert config_of(html)["strings"]["step_retrieve"] == translate("assistant.step.retrieve", "ur")
    index = (await client.get("/ur/doctor/assistant")).text
    assert in_html("assistant.index.intro", "ur") in index


def test_every_assistant_message_exists_in_both_languages():
    assert missing_keys() == {"ur": []}
    for key in ("nav.assistant", "assistant.title", "assistant.chat.send"):
        assert translate(key, "ur") != key


# ── "Nothing found" is never "nothing known" or "safe" ───────────────────
FORBIDDEN = (
    "no known interaction",
    "no flagged interaction",
    "safe to prescribe",
    "no interactions",
)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def test_the_fixed_wording_is_in_both_languages():
    assert translate("assistant.interaction_none", "en") == kb.INTERACTION_NONE_NOTE
    assert translate("assistant.allergy_class_none", "en") == (
        "No conflict found with the allergy groups in the demo table. This is not a complete check."
    )
    for key in (
        "assistant.interaction_none",
        "assistant.allergy_class_none",
        "assistant.checks_note",
    ):
        assert translate(key, "ur") != key


async def test_the_page_carries_the_standing_checks_note(client, db, doctor, patient):
    await share(db, patient, doctor)
    await login(client, "dr@x.com")
    html = (await client.get(page(patient.id))).text
    assert in_html("assistant.checks_note") in html
    assert not any(phrase in html.lower() for phrase in FORBIDDEN)


# ── v2: the consultation workspace ───────────────────────────────────────
async def test_the_workspace_ships_the_banner_briefing_sections_and_the_stream_address(
    client, db, doctor, patient
):
    await share(db, patient, doctor)
    await login(client, "dr@x.com")
    html = (await client.get(page(patient.id))).text
    for hook in (
        "data-asst-banner",
        "data-asst-banner-text",
        "data-asst-snapshot-section",
        "data-asst-since-section",
        "data-asst-gaps-section",
        "data-asst-questions-section",
        "data-asst-highlights-section",
        "data-asst-log",
    ):
        assert hook in html, hook
    assert "Ayesha Raza" in html  # the name is the page's, rendered by the server
    assert f'href="/en/doctor/patient/{patient.id}"' in html  # the full record is one click away
    assert html.count("btn--primary") == 1  # Send stays the one primary button
    api = config_of(html)["api"]
    assert api["chatStream"] == f"/api/v1/doctor/patients/{patient.id}/assistant/chat/stream"
    assert api["chat"].endswith("/assistant/chat") and api["summary"].endswith("/assistant/summary")


async def test_the_workspace_gets_every_string_the_script_uses_in_both_languages(
    client, db, doctor, patient
):
    await share(db, patient, doctor)
    await login(client, "dr@x.com")
    needed = [
        "banner_age",
        "banner_last_visit",
        "banner_no_visit",
        "gender_female",
        "gender_male",
        "since_kind_lab",
        "since_kind_prescription",
        "since_empty",
        "since_unknown",
        "gaps_overdue",
        "gaps_ok",
        "gaps_empty",
        "gaps_unknown",
        "gaps_note",
        "snapshot_none",
        "tag_rules",
        "tag_partial",
        "chat_followups_label",
        "tool_generic",
        "tool_get_labs",
        "tool_get_medications",
        "tool_get_allergies",
        "tool_get_conditions",
        "tool_get_visits",
        "tool_get_basics",
        "tool_get_prescriptions",
        "tool_get_timeline",
        "tool_get_lab_series",
        "tool_get_care_gaps",
        "tool_get_findings",
        "tool_date_math",
        "tool_check_allergy_conflict",
        "tool_check_interactions",
        "tool_search_documents",
        "tool_search_faq",
    ]
    for loc in ("en", "ur"):
        strings = config_of((await client.get(page(patient.id, loc))).text)["strings"]
        missing = [k for k in needed if not strings.get(k) or strings[k] == k]
        assert not missing, (loc, missing)
    en = config_of((await client.get(page(patient.id))).text)["strings"]
    ur = config_of((await client.get(page(patient.id, "ur"))).text)["strings"]
    assert en["tool_get_labs"] != ur["tool_get_labs"] and "{n}" in en["banner_age"]


def test_every_new_workspace_message_is_in_both_languages_and_free_of_dashes():
    assert missing_keys() == {"ur": []}
    import json
    from pathlib import Path

    base = Path(__file__).resolve().parents[1] / "backend" / "app" / "i18n" / "messages"
    for loc in ("en", "ur"):
        messages = json.loads((base / f"{loc}.json").read_text(encoding="utf-8"))
        for key, text in messages.items():
            if key.startswith(("assistant.", "lookup.")):
                assert "—" not in text and "–" not in text, (loc, key)


def test_every_tool_has_a_step_label_on_the_page_in_both_languages():
    from app.assistant import facts as fx
    from app.assistant import tools as tl
    from app.web import assistant as page

    from tests.test_assistant_facts import ctx

    c = ctx()
    names = list(tl.build_tools(c, fx.build_facts(c)))
    assert "get_questions_to_ask" in names
    for name in names:
        key = f"assistant.tool.{name}"
        assert key in page._CLIENT_KEYS, key
        for loc in ("en", "ur"):
            assert translate(key, loc) != key, (key, loc)
