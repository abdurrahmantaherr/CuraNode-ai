"""S1 T7 web: the clinic admin's Schedules pages (record and remove a doctor's away days).

Time is frozen at Monday 12 October 2026, 13:00 in Pakistan. The doctor from
`booking_next_monday` has a Monday 12:00-18:00 session at `clinic` and a booking
for "Pat Booking" on Monday 19 October at 14:00.
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

import pytest
from app.db.models import Patient, Profile, ScheduleException, UserRole
from app.settings import settings
from sqlalchemy import select

from tests.away_helpers import NEXT_MONDAY, booking_next_monday
from tests.booking_helpers import freeze, login
from tests.conftest import add_affiliation, doctor_of, make_user
from tests.queue_helpers import make_admin

LIST = "/en/admin/schedules"
PHONE = "+923001234567"

ROOT = Path(__file__).resolve().parents[1]
MESSAGES = ROOT / "backend" / "app" / "i18n" / "messages"
TEMPLATES = ROOT / "frontend" / "templates" / "admin"


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    freeze(monkeypatch)


@pytest.fixture
async def desk(client, db, clinic):
    """The admin of `clinic` signed in; the doctor, their session and the booking."""
    doctor, schedule, appointment = await booking_next_monday(db, clinic)
    await make_admin(db, clinic)
    await login(client, "queue.admin@x.com")
    return doctor, schedule, appointment


def page_of(clinic, doctor) -> str:
    return f"{LIST}/{clinic.id}/{doctor.id}"


def main_of(response) -> str:
    """The page's own content, without the menu and its sign-out form."""
    return response.text.split("<main", 1)[1].split("</main>", 1)[0]


def text_of(response) -> str:
    return response.text.replace("&#39;", "'")


async def live_rows(db) -> list[ScheduleException]:
    query = select(ScheduleException).execution_options(populate_existing=True)
    rows = (await db.execute(query)).scalars().all()
    return [row for row in rows if row.removed_at is None]


async def mark_away(client, clinic, doctor, **extra):
    data = {"date_from": NEXT_MONDAY.isoformat(), "date_to": NEXT_MONDAY.isoformat()}
    data.update(extra)
    return await client.post(f"{page_of(clinic, doctor)}/away", data=data)


# ── The menu and the list ────────────────────────────────────────────────
async def test_the_admin_menu_has_a_schedules_item(client, desk):
    assert 'href="/en/admin/schedules"' in (await client.get("/en/admin")).text
    assert 'href="/en/admin/schedules"' in (await client.get("/en/admin/queue")).text
    assert 'href="/en/admin/schedules"' in (await client.get(LIST)).text


async def test_the_list_shows_doctors_at_the_admins_hospitals(
    client, db, clinic, second_clinic, desk
):
    doctor, _, _ = desk
    pending_user = await make_user(
        db, email="amina.dr@x.com", role=UserRole.DOCTOR, clinic_id=clinic.id
    )
    pending = await doctor_of(db, pending_user)
    pending.full_name = "Dr Amina"
    elsewhere_user = await make_user(
        db, email="far.dr@x.com", role=UserRole.DOCTOR, clinic_id=second_clinic.id
    )
    (await doctor_of(db, elsewhere_user)).full_name = "Dr Elsewhere"
    await db.commit()

    r = await client.get(LIST)

    assert r.status_code == 200
    for text in ("Dr Away", "Cardiology", "Shifa International", "Dr Amina", "Not verified yet"):
        assert text in r.text
    assert f'href="{page_of(clinic, doctor)}"' in r.text
    assert f'href="{page_of(clinic, pending)}"' in r.text
    assert "Dr Elsewhere" not in r.text and "Maroof International" not in r.text


async def test_an_admin_whose_hospitals_have_no_doctors_sees_an_empty_list(client, db, clinic):
    await make_admin(db, clinic)
    await login(client, "queue.admin@x.com")
    r = await client.get(LIST)
    assert r.status_code == 200 and "No doctors are linked to your hospitals yet." in r.text


# ── The doctor page ──────────────────────────────────────────────────────
async def test_the_doctor_page_shows_weekly_hours_read_only_with_no_edit_controls(
    client, clinic, desk
):
    doctor, _, _ = desk
    r = await client.get(page_of(clinic, doctor))
    assert r.status_code == 200
    main = main_of(r)
    for text in ("Dr Away", "Shifa International", "Weekly hours", "Monday", "12:00-18:00"):
        assert text in main
    assert "15 min per patient" in main
    assert "Only the doctor can change these hours." in main
    assert 'name="weekdays"' not in main and 'name="slot_minutes"' not in main
    actions = re.findall(r'<form[^>]*action="([^"]+)"', main)
    assert actions, "the page has forms"
    for action in actions:
        assert action.endswith(("/away", "/away/remove")), action
    assert "/slots" not in main and "?edit=" not in main
    # Empty states before anything is recorded.
    assert "No away days coming up." in main
    assert "No bookings need a new time." in main


async def test_saving_away_days_redirects_with_a_banner_and_lists_the_entry_and_the_affected_booking(
    client, db, clinic, desk
):
    doctor, _, _ = desk
    r = await mark_away(client, clinic, doctor, span="days", reason="Conference")
    assert r.status_code == 303
    assert r.headers["location"] == f"{page_of(clinic, doctor)}?saved=away_added"
    rows = await live_rows(db)
    assert len(rows) == 1 and rows[0].start_time is None and rows[0].kind.value == "leave"

    page = await client.get(r.headers["location"])
    main = main_of(page)
    assert "Away days saved." in main
    assert "2026-10-19" in main and "Whole day" in main
    assert "Conference" in main  # the admin sees the reason
    need = main.split("Need a new time", 1)[1].split("Already at the clinic", 1)[0]
    assert "Pat Booking" in need and "14:00" in need
    assert "Please contact these patients" in need
    assert f'name="exception_id" value="{rows[0].id}"' in main


async def test_hours_mode_saves_a_window_and_whole_days_mode_ignores_the_times(
    client, db, clinic, desk
):
    doctor, _, _ = desk
    r = await mark_away(
        client, clinic, doctor, span="hours", start_time="13:00", end_time="15:00", emergency="on"
    )
    assert r.headers["location"].endswith("?saved=away_added")
    (row,) = await live_rows(db)
    assert (row.start_time.isoformat(), row.end_time.isoformat()) == ("13:00:00", "15:00:00")
    assert row.kind.value == "emergency"
    page = await client.get(page_of(clinic, doctor))
    assert "13:00-15:00" in main_of(page) and "Emergency" in main_of(page)

    later = NEXT_MONDAY.replace(day=26).isoformat()
    r = await mark_away(
        client,
        clinic,
        doctor,
        date_from=later,
        date_to=later,
        span="days",
        start_time="13:00",
        end_time="15:00",
    )
    assert r.headers["location"].endswith("?saved=away_added")
    whole = [row for row in await live_rows(db) if row.exception_date.isoformat() == later]
    assert len(whole) == 1 and whole[0].start_time is None and whole[0].end_time is None


async def test_hours_mode_without_times_is_refused(client, db, clinic, desk):
    doctor, _, _ = desk
    r = await mark_away(client, clinic, doctor, span="hours")
    assert r.status_code == 422
    assert "Enter a start and an end time, or choose whole days." in text_of(r)
    assert await live_rows(db) == []


async def test_saving_the_same_range_again_says_it_is_already_recorded(client, db, clinic, desk):
    doctor, _, _ = desk
    await mark_away(client, clinic, doctor)
    r = await mark_away(client, clinic, doctor)
    assert r.status_code == 303
    assert r.headers["location"] == f"{page_of(clinic, doctor)}?saved=away_exists"
    assert len(await live_rows(db)) == 1
    page = await client.get(r.headers["location"])
    assert "Those days were already recorded. Nothing new was added." in main_of(page)


async def test_removing_an_entry_redirects_and_clears_the_list(client, db, clinic, desk):
    doctor, _, _ = desk
    await mark_away(client, clinic, doctor)
    page = await client.get(page_of(clinic, doctor))
    ids = re.findall(r'name="exception_id" value="([^"]+)"', main_of(page))
    assert len(ids) == 1

    r = await client.post(f"{page_of(clinic, doctor)}/away/remove", data={"exception_id": ids})
    assert r.status_code == 303
    assert r.headers["location"] == f"{page_of(clinic, doctor)}?saved=away_removed"
    assert await live_rows(db) == []
    main = main_of(await client.get(r.headers["location"]))
    assert "Away days removed." in main
    assert "No away days coming up." in main and "Pat Booking" not in main


async def test_the_page_shows_names_and_times_only(client, db, clinic, desk):
    _, _, appointment = desk
    doctor, _, _ = desk
    patient = await db.get(Patient, appointment.patient_id)
    profile = await db.get(Profile, patient.user_id)
    profile.phone_e164 = PHONE
    await db.commit()
    await mark_away(client, clinic, doctor)
    r = await client.get(page_of(clinic, doctor))
    assert "Pat Booking" in r.text
    assert PHONE not in r.text and PHONE[3:] not in r.text
    assert profile.email not in r.text


async def test_names_and_reasons_are_escaped(client, db, clinic, desk):
    doctor, _, appointment = desk
    (await db.get(Patient, appointment.patient_id)).full_name = "<b>Pat</b>"
    await db.commit()
    await mark_away(client, clinic, doctor, reason="<i>why</i>")
    r = await client.get(page_of(clinic, doctor))
    assert "<b>Pat</b>" not in r.text and "&lt;b&gt;Pat&lt;/b&gt;" in r.text
    assert "<i>why</i>" not in r.text and "&lt;i&gt;why&lt;/i&gt;" in r.text


async def test_a_bad_range_re_renders_with_the_reason_and_saves_nothing(client, db, clinic, desk):
    doctor, _, _ = desk
    r = await mark_away(client, clinic, doctor, date_from="2026-10-05")
    assert r.status_code == 422
    assert "Choose today or a later date." in text_of(r)
    assert "Dr Away" in r.text and 'value="2026-10-05"' in r.text  # the form keeps what was typed
    r = await mark_away(client, clinic, doctor, date_to="2026-12-31")
    assert r.status_code == 422 and "Choose a range of up to 31 days." in text_of(r)
    r = await mark_away(client, clinic, doctor, date_from="2026-10-20", date_to="2026-10-19")
    assert r.status_code == 422
    assert "The end date must be on or after the start date." in text_of(r)
    # A Tuesday: the doctor has no hours then.
    r = await mark_away(client, clinic, doctor, date_from="2026-10-20", date_to="2026-10-20")
    assert r.status_code == 422
    assert "The doctor has no hours at this hospital on those days." in text_of(r)
    assert await live_rows(db) == []


async def test_the_write_rate_limit_applies(client, db, clinic, desk, monkeypatch):
    monkeypatch.setattr(settings, "schedule_write_rate_limit_per_minute", 1)
    doctor, _, _ = desk
    assert (await mark_away(client, clinic, doctor)).status_code == 303
    r = await mark_away(client, clinic, doctor, date_from="2026-10-26", date_to="2026-10-26")
    assert r.status_code == 429 and "Too many attempts" in r.text
    assert len(await live_rows(db)) == 1


# ── Who may use the pages ────────────────────────────────────────────────
def every_route(clinic, doctor) -> list[tuple[str, str]]:
    page = page_of(clinic, doctor)
    return [
        ("GET", LIST),
        ("GET", page),
        ("POST", f"{page}/away"),
        ("POST", f"{page}/away/remove"),
    ]


async def test_other_roles_and_signed_out_visitors_are_redirected(client, db, clinic, desk):
    doctor, _, _ = desk
    client.cookies.clear()
    for method, path in every_route(clinic, doctor):
        r = await client.request(method, path)
        assert r.status_code == 303 and r.headers["location"] == f"/en/login?next={path}", path

    for role, area in ((UserRole.PATIENT, "patient"), (UserRole.DOCTOR, "doctor")):
        email = f"{area}.other@x.com"
        await make_user(db, email=email, role=role, clinic_id=clinic.id)
        client.cookies.clear()
        await login(client, email)
        for method, path in every_route(clinic, doctor):
            r = await client.request(method, path)
            assert r.status_code == 303 and r.headers["location"] == f"/en/{area}", path

    await make_user(db, email="lonely@x.com", role=UserRole.CLINIC_ADMIN)
    client.cookies.clear()
    await login(client, "lonely@x.com")
    for method, path in every_route(clinic, doctor):
        r = await client.request(method, path)
        assert r.status_code == 303 and r.headers["location"] == "/en/admin", path
    assert await live_rows(db) == []


async def test_another_hospitals_admin_is_sent_to_the_list(client, db, clinic, second_clinic, desk):
    doctor, _, _ = desk
    await mark_away(client, clinic, doctor)
    (row,) = await live_rows(db)

    await make_admin(db, second_clinic, email="out.admin@x.com")
    client.cookies.clear()
    await login(client, "out.admin@x.com")
    for clinic_in_url in (clinic, second_clinic):
        page = page_of(clinic_in_url, doctor)
        for method, path, data in (
            ("GET", page, None),
            ("POST", f"{page}/away", {"date_from": "2026-10-26", "date_to": "2026-10-26"}),
            ("POST", f"{page}/away/remove", {"exception_id": str(row.id)}),
        ):
            r = await client.request(method, path, data=data)
            assert r.status_code == 303 and r.headers["location"] == LIST, path
    assert [r.id for r in await live_rows(db)] == [row.id]
    assert "Dr Away" not in (await client.get(LIST)).text

    # Even when the doctor also works at the other admin's hospital, this hospital's
    # away day stays out of reach from there.
    await add_affiliation(db, doctor.id, second_clinic.id)
    r = await client.post(
        f"{page_of(second_clinic, doctor)}/away/remove", data={"exception_id": str(row.id)}
    )
    assert r.status_code == 303 and r.headers["location"] == LIST
    assert [r.id for r in await live_rows(db)] == [row.id]


async def test_a_malformed_id_is_sent_to_the_list(client, db, clinic, desk):
    doctor, _, _ = desk
    for path in (
        f"{LIST}/junk/{doctor.id}",
        f"{LIST}/{clinic.id}/junk",
        f"{LIST}/{clinic.id}/{uuid.uuid4()}",
    ):
        r = await client.get(path)
        assert r.status_code == 303 and r.headers["location"] == LIST, path
        r = await client.post(f"{path}/away", data={"date_from": "2026-10-19"})
        assert r.status_code == 303 and r.headers["location"] == LIST, path
    for data in ({"exception_id": "junk"}, {"exception_id": str(uuid.uuid4())}, {}):
        r = await client.post(f"{page_of(clinic, doctor)}/away/remove", data=data)
        assert r.status_code == 303 and r.headers["location"] == LIST, data
    assert await live_rows(db) == []


# ── Plain HTML, both languages ───────────────────────────────────────────
async def test_the_forms_are_plain_posts(client, clinic, desk):
    doctor, _, _ = desk
    await mark_away(client, clinic, doctor)
    main = main_of(await client.get(page_of(clinic, doctor)))
    forms = re.findall(r"<form[^>]*>", main)
    assert len(forms) == 2  # Mark away, and one Remove
    for form in forms:
        assert 'method="post"' in form
    assert "<script" not in main and "onclick" not in main
    assert 'type="radio" name="span" value="days"' in main
    assert 'type="checkbox" name="emergency"' in main


async def test_the_page_renders_in_urdu_right_to_left(client, clinic, desk):
    doctor, _, _ = desk
    r = await client.get("/ur/admin/schedules")
    assert r.status_code == 200 and 'dir="rtl"' in r.text
    assert 'href="/en/admin/schedules"' in r.text  # the language switch
    r = await client.get(f"/ur/admin/schedules/{clinic.id}/{doctor.id}")
    assert r.status_code == 200 and 'dir="rtl"' in r.text
    assert f'href="/en/admin/schedules/{clinic.id}/{doctor.id}"' in r.text


def test_every_key_the_pages_use_exists_in_both_languages_with_the_same_placeholders():
    en = json.loads((MESSAGES / "en.json").read_text(encoding="utf8"))
    ur = json.loads((MESSAGES / "ur.json").read_text(encoding="utf8"))
    used = {"nav.schedules"}
    for name in ("schedules.html", "schedule_doctor.html"):
        used |= set(
            re.findall(r"""\bt\(\s*'([a-z0-9_.]+)'""", (TEMPLATES / name).read_text("utf8"))
        )
    python = (ROOT / "backend" / "app" / "web" / "admin_schedule.py").read_text("utf8")
    used |= set(re.findall(r'"((?:adminsched|nav|errors)\.[a-z0-9_.]+)"', python))
    assert {k for k in used if k.startswith("adminsched.")}, "the scan finds the keys"
    assert sorted(k for k in used if k not in en or k not in ur) == []
    placeholder = re.compile(r"\{([a-z_]+)\}")
    for key in (k for k in en if k.startswith("adminsched.") or k == "nav.schedules"):
        assert set(placeholder.findall(en[key])) == set(placeholder.findall(ur[key])), key
        assert en[key] != ur[key], key
