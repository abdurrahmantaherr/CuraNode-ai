"""S1 follow-up: the away box on the desk's and the doctor's pages."""

from __future__ import annotations

from pathlib import Path

import pytest
from app.i18n.catalogue import translate

from tests.away_helpers import add_away_row, arrival, clock, desk_today
from tests.booking_helpers import TODAY, freeze, login
from tests.queue_helpers import entry_of, make_admin

TITLE = "Dr Queue · Shifa International: away time today. Please speak to these patients."
EMPTY = "No doctor sessions today at your clinic."
TAKEN = "Someone listed elsewhere on this page is in the room."


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    freeze(monkeypatch)


async def setup(client, db, clinic, start=None, end=None):
    doctor, schedule, _ = await desk_today(db, clinic)
    await add_away_row(db, schedule, TODAY, start=start, end=end)

    async def patient(n, hhmm, **kwargs):
        return (await arrival(db, clinic, doctor, schedule, n, hhmm, **kwargs))[0]

    await login(client, "queue.admin@x.com")
    return patient


async def test_the_desk_lists_a_whole_day_absence_without_send_in(client, db, clinic):
    patient = await setup(client, db, clinic)
    waiting = await patient(1, "14:00", token=1)
    inside = await patient(2, "14:15", token=2, state="in_room")
    await patient(3, "14:30")
    waiting_id = (await entry_of(db, waiting)).id
    inside_id = (await entry_of(db, inside)).id

    page = (await client.get("/en/admin/queue")).text

    assert TITLE in page and EMPTY not in page and "Not arrived" in page
    for name in ("Patient 1", "Patient 2", "Patient 3"):
        assert name in page
    assert f"/admin/queue/{waiting_id}/send-in" not in page
    assert f"/admin/queue/{inside_id}/seen" in page
    assert f"/admin/queue/{inside_id}/put-back" in page
    assert "/admin/queue/check-in/" not in page and "move-up" not in page


async def test_check_in_and_send_in_appear_while_the_doctor_is_there(client, db, clinic):
    patient = await setup(client, db, clinic, "14:00", "15:00")
    a = await patient(1, "14:15")
    path = f"/en/admin/queue/check-in/{a.id}"
    assert f'action="{path}"' in (await client.get("/en/admin/queue")).text

    r = await client.post(path)

    assert r.status_code == 303 and r.headers["location"].endswith("?saved=checked_in")
    entry = await entry_of(db, a)
    assert f"/admin/queue/{entry.id}/send-in" in (await client.get("/en/admin/queue")).text


async def test_a_stale_send_in_is_refused(client, db, clinic):
    patient = await setup(client, db, clinic)
    a = await patient(1, "14:00", token=1)
    entry_id = (await entry_of(db, a)).id
    r = await client.post(f"/en/admin/queue/{entry_id}/send-in")
    assert r.status_code == 409 and "The doctor is away that day." in r.text


async def test_the_normal_card_does_not_call_a_taken_room_free(client, db, clinic, monkeypatch):
    patient = await setup(client, db, clinic, "14:00", "15:00")
    await patient(1, "14:15", token=1, state="in_room")
    clock(monkeypatch, "15:30")
    page = (await client.get("/en/admin/queue")).text
    assert TAKEN in page and "Room is free" not in page


async def test_the_box_is_in_urdu_too(client, db, clinic):
    patient = await setup(client, db, clinic)
    await patient(1, "14:00")
    page = (await client.get("/ur/admin/queue")).text
    title = translate("queue.away.title", "ur", doctor="Dr Queue", clinic="Shifa International")
    assert title in page and translate("queue.away.not_arrived", "ur") in page


@pytest.mark.parametrize("path", ["/en/doctor", "/en/doctor/appointments"])
async def test_the_doctor_sees_the_box_without_buttons(client, db, clinic, path):
    patient = await setup(client, db, clinic)
    await patient(1, "14:00", token=1, state="in_room")
    client.cookies.clear()
    await login(client, "queue.dr@x.com")

    page = (await client.get(path)).text

    assert TITLE in page and "Patient 1" in page
    assert "/admin/queue/" not in page
    assert translate("queue.doctor.empty", "en") not in page


async def test_another_hospital_sees_nothing(client, db, clinic, second_clinic):
    patient = await setup(client, db, clinic)
    await patient(1, "14:00")
    await make_admin(db, second_clinic, email="other.admin@x.com")
    client.cookies.clear()
    await login(client, "other.admin@x.com")
    page = (await client.get("/en/admin/queue")).text
    assert EMPTY in page and "Patient 1" not in page


def test_the_admin_help_points_to_the_box():
    assert translate("adminsched.affected.at_clinic_help", "en") == (
        "These patients are already here. The queue page lists them in the away box for this "
        "doctor. Please speak to them."
    )


def test_the_urdu_box_heading_has_room_for_its_letters():
    # The heading is a long sentence: at the panel heading's 1.3 line height the
    # Urdu lines ran into each other on a phone.
    root = Path(__file__).resolve().parents[1] / "frontend"
    template = (root / "templates" / "queue" / "_away_boxes.html").read_text(encoding="utf8")
    css = (root / "static" / "css" / "pages.css").read_text(encoding="utf8")
    assert 'class="panel stack qaway"' in template
    assert 'html[lang="ur"] .qaway .panel__label { line-height: 1.9; }' in css


@pytest.mark.parametrize(
    ("email", "path", "expected"),
    [
        ("queue.admin@x.com", "/en/admin/queue", "#2 Patient 2"),
        ("queue.dr@x.com", "/en/doctor", "In queue #2"),
        (
            "queue.dr@x.com",
            "/en/doctor/appointments",
            'aria-hidden="true">2</span>\n                <span class="qlist__name">Patient 2<',
        ),
    ],
)
async def test_the_second_card_continues_the_days_numbering(
    client, db, clinic, monkeypatch, email, path, expected
):
    patient = await setup(client, db, clinic, "14:00", "15:00")
    await patient(1, "13:30", token=1)
    await patient(2, "15:00", token=2)
    clock(monkeypatch, "15:30")
    client.cookies.clear()
    await login(client, email)

    page = (await client.get(path)).text

    assert expected in page
