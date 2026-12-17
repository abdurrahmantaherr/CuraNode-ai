"""S1 final review, the admin pages: the affected lines' date text, the help on
"Already at the clinic", and secondary text that aligns with its row at 375 px.

Time is frozen at Monday 12 October 2026, 13:00 in Pakistan. The doctor has a
Monday 12:00-18:00 session; the bookings are on Monday 19 October at 14:00.
"""

from __future__ import annotations

import pytest
from app.i18n.catalogue import translate

from tests.away_helpers import NEXT_MONDAY, add_away_row, booking_next_monday
from tests.booking_helpers import add_appointment, at, freeze, login, make_patient
from tests.queue_helpers import make_admin

AT_CLINIC_HELP = "adminsched.affected.at_clinic_help"


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    freeze(monkeypatch)


def main_of(response) -> str:
    return response.text.split("<main", 1)[1].split("</main>", 1)[0]


def affected_of(main: str) -> str:
    return main.split('id="affected"', 1)[1]


async def signed_in_admin(client, db, clinic):
    await make_admin(db, clinic)
    await login(client, "queue.admin@x.com")


@pytest.mark.parametrize("loc", ["en", "ur"])
async def test_affected_lines_show_the_weekday_and_date_once_and_the_time_once(
    client, db, clinic, loc
):
    doctor, schedule, _ = await booking_next_monday(db, clinic)
    _, patient, _ = await make_patient(db, email="away.here@x.com", name="Here Patient")
    await add_appointment(
        db, patient, doctor, clinic, schedule, at(NEXT_MONDAY, "15:00"), status="checked_in"
    )
    await add_away_row(db, schedule)
    await signed_in_admin(client, db, clinic)

    r = await client.get(f"/{loc}/admin/schedules/{clinic.id}/{doctor.id}")
    section = affected_of(main_of(r))

    monday = translate("weekday.0", loc)
    assert f'<span>{monday}</span> <span dir="ltr">2026-10-19 14:00</span>' in section
    assert f'<span>{monday}</span> <span dir="ltr">2026-10-19 15:00</span>' in section
    for raw in ("T14:", "T15:", "T10:", "+05:00", "00+05"):
        assert raw not in section, raw


async def test_already_at_the_clinic_help_shows_only_when_someone_is_there(client, db, clinic):
    doctor, schedule, _ = await booking_next_monday(db, clinic)
    await add_away_row(db, schedule)
    await signed_in_admin(client, db, clinic)
    page = f"/en/admin/schedules/{clinic.id}/{doctor.id}"
    help_en = translate(AT_CLINIC_HELP, "en")

    assert help_en not in main_of(await client.get(page))  # only a booked patient

    _, patient, _ = await make_patient(db, email="away.here@x.com", name="Here Patient")
    await add_appointment(
        db, patient, doctor, clinic, schedule, at(NEXT_MONDAY, "15:00"), status="checked_in"
    )
    at_clinic = main_of(await client.get(page)).split("Already at the clinic", 1)[1]
    assert help_en in at_clinic and "Here Patient" in at_clinic

    ur = main_of(await client.get(f"/ur/admin/schedules/{clinic.id}/{doctor.id}"))
    assert translate(AT_CLINIC_HELP, "ur") in ur


async def test_the_help_is_absent_when_nothing_is_affected(client, db, clinic):
    doctor, _, _ = await booking_next_monday(db, clinic)
    await signed_in_admin(client, db, clinic)

    for loc in ("en", "ur"):
        main = main_of(await client.get(f"/{loc}/admin/schedules/{clinic.id}/{doctor.id}"))
        assert translate(AT_CLINIC_HELP, loc) not in main


def test_the_help_says_the_patients_are_here_and_to_speak_to_them():
    en = translate(AT_CLINIC_HELP, "en")
    ur = translate(AT_CLINIC_HELP, "ur")
    assert en != AT_CLINIC_HELP and ur != AT_CLINIC_HELP and en != ur
    assert "already here" in en and "queue" in en.lower() and "speak to them" in en.lower()


async def test_secondary_text_is_not_the_centred_mono_note(client, db, clinic):
    # `.mono-note` is centred and monospace (app.css); in a row it looks broken at 375 px.
    doctor, _, _ = await booking_next_monday(db, clinic)
    doctor.specialty = "Cardiology"
    await db.commit()
    await signed_in_admin(client, db, clinic)

    listing = main_of(await client.get("/en/admin/schedules"))
    page = main_of(await client.get(f"/en/admin/schedules/{clinic.id}/{doctor.id}"))

    assert "mono-note" not in listing and "mono-note" not in page
    assert '<div class="field-help">Cardiology</div>' in listing
    assert '<div class="field-help">15 min per patient</div>' in page
