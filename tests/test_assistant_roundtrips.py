"""Doctor Assistant: what one request costs in database statements (each is a network round trip,
about a second on a far-away pooler), and what the short-lived copy of the record may and may not
skip. Measured with every section shared."""

# ruff: noqa: F811  (the golden file's fixtures are imported, then named as test arguments)
from __future__ import annotations

import json

import pytest
from app.assistant import data
from app.db.models import AuditLog
from app.db.types import utcnow
from app.settings import settings
from sqlalchemy import event, select

from tests.assistant_golden import ALL
from tests.test_assistant_chat import Scripted, asks, call, says, use
from tests.test_assistant_golden import doctor, patient, seed, url  # noqa: F401
from tests.timeline_support import access_rows, grant, login

# Statements per request with everything shared (transaction control not counted). A change that
# raises these is a change to what a doctor waits for: it should be on purpose.
FRESH_CHAT = 18
COPIED_CHAT = 9


@pytest.fixture
def seen(engine):
    rows: list[str] = []

    def count(conn, cursor, statement, parameters, context, executemany):
        if not statement.lstrip().upper().startswith(("BEGIN", "COMMIT", "ROLLBACK", "PRAGMA")):
            rows.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", count)
    yield rows
    event.remove(engine.sync_engine, "before_cursor_execute", count)


def model():
    return Scripted([asks(call("get_allergies")), says("Penicillin, severe.")])


async def setup(client, db, clinic, doctor, patient, monkeypatch, ttl):
    await seed(db, clinic, patient, doctor)
    g = await grant(db, patient, grantee_type="doctor", grantee_id=doctor.id, sections=list(ALL))
    monkeypatch.setattr(settings, "assistant_context_ttl_s", ttl)
    use(monkeypatch, *[model() for _ in range(6)])
    await login(client, "dr@x.com")
    return g


async def test_a_fresh_chat_request_stays_within_its_statement_budget(
    client,
    db,
    clinic,
    doctor,
    patient,
    seen,
    monkeypatch,
):
    await setup(client, db, clinic, doctor, patient, monkeypatch, ttl=0)
    seen.clear()
    assert (await client.post(url(patient.id), json={"message": "Allergies?"})).status_code == 200
    assert len(seen) <= FRESH_CHAT, f"a chat request now costs {len(seen)} statements"
    inserts = [s for s in seen if s.lstrip().upper().startswith("INSERT INTO ACCESS_LOG")]
    assert len(inserts) == 1  # the seven section rows go in one statement, not seven


async def test_a_copied_record_skips_the_reads_but_not_the_checks_or_the_log(
    client,
    db,
    clinic,
    doctor,
    patient,
    seen,
    monkeypatch,
):
    await setup(client, db, clinic, doctor, patient, monkeypatch, ttl=60)
    await client.post(url(patient.id), json={"message": "Allergies?"})  # reads and remembers
    before = len(await access_rows(db))
    seen.clear()
    assert (
        await client.post(url(patient.id), json={"message": "Allergies again?"})
    ).status_code == 200
    assert len(seen) <= COPIED_CHAT, f"a copied chat request now costs {len(seen)} statements"
    assert not any(
        "FROM allergy" in s or "FROM encounter" in s or "FROM document" in s for s in seen
    )
    assert any("FROM consent_grant" in s for s in seen)  # the live grant was checked again
    assert len(await access_rows(db)) == before + len(ALL)  # and every section was logged again


async def test_revoking_ends_access_even_with_a_copy_in_memory(
    client,
    db,
    clinic,
    doctor,
    patient,
    monkeypatch,
):
    g = await setup(client, db, clinic, doctor, patient, monkeypatch, ttl=60)
    assert (await client.post(url(patient.id), json={"message": "Allergies?"})).status_code == 200
    g.revoked_at = utcnow()
    await db.commit()
    assert (await client.post(url(patient.id), json={"message": "Allergies?"})).status_code == 404


async def test_the_copy_is_per_doctor_and_per_set_of_shared_sections(
    client,
    db,
    clinic,
    doctor,
    patient,
    monkeypatch,
):
    g = await setup(client, db, clinic, doctor, patient, monkeypatch, ttl=60)
    await client.post(url(patient.id), json={"message": "Allergies?"})
    # the patient narrows what is shared: a different set of sections never reuses the old copy
    g.scope_sections = ["conditions"]
    await db.commit()
    use(monkeypatch, model(), model())
    body = (await client.post(url(patient.id), json={"message": "Allergies?"})).json()
    assert body["not_found"] or body["verified"] is not None
    assert {k[2] for k in data._copies} == {tuple(ALL), ("conditions",)}


async def test_force_and_expiry_read_fresh(client, db, clinic, doctor, patient, seen, monkeypatch):
    await setup(client, db, clinic, doctor, patient, monkeypatch, ttl=60)
    summary = f"/api/v1/doctor/patients/{patient.id}/assistant/summary"
    await client.post(summary, json={})
    seen.clear()
    await client.post(summary, json={"force": True})
    assert any("FROM allergy" in s for s in seen)  # force never uses the copy
    for key in list(data._copies):  # expire it
        data._copies[key] = (0.0, data._copies[key][1])
    seen.clear()
    await client.post(url(patient.id), json={"message": "Allergies?"})
    assert any("FROM allergy" in s for s in seen)


async def test_the_copy_is_bounded(monkeypatch):
    monkeypatch.setattr(settings, "assistant_context_ttl_s", 60)
    for i in range(data._MAX_ENTRIES + 20):
        data._remember(("d", i, ("x",)), {})
    assert len(data._copies) <= data._MAX_ENTRIES


async def test_the_audit_row_is_still_written_for_a_copied_request(
    client,
    db,
    clinic,
    doctor,
    patient,
    monkeypatch,
):
    await setup(client, db, clinic, doctor, patient, monkeypatch, ttl=60)
    for _ in range(2):
        await client.post(url(patient.id), json={"message": "Allergies?"})
    rows = await db.execute(select(AuditLog).execution_options(populate_existing=True))
    chats = [r for r in rows.scalars().all() if r.action == "assistant.chat"]
    assert len(chats) == 2 and all(json.loads(r.detail)["verified"] for r in chats)
