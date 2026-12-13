"""Doctor Assistant v2, task 4: the agent prompt, follow-up suggestions and the streaming endpoint.

The stream reports each tool as it runs, then the same answer the plain endpoint gives. The consent
check happens BEFORE the stream starts, so a refusal is the identical 404 (never a 200 stream that
then fails), and the rate limit and body rules are the plain endpoint's.
"""

from __future__ import annotations

import json
from datetime import date

import pytest
from app.assistant import facts as fx
from app.assistant import followups as fu
from app.assistant import llm, prompts
from app.assistant import tools as tl
from app.assistant.schemas import PatientContext
from app.db.models import Allergy, Doctor, Patient
from app.db.types import uuid7
from app.i18n.catalogue import missing_keys, translate
from app.settings import settings

from tests.test_assistant_chat import Scripted, asks, call, says, use
from tests.timeline_support import (
    HBA1C,
    add_document,
    create_admin,
    create_doctor,
    create_patient,
    grant,
    login,
)

ALL = ["basics", "allergies", "conditions", "medications", "prescriptions", "lab_reports", "visits"]


# ── the prompt and the tools agree ───────────────────────────────────────
def test_the_prompt_names_every_tool_and_the_routing_rules():
    ctx = PatientContext(
        sections={
            s: []
            for s in (
                "allergies",
                "medications",
                "prescriptions",
                "lab_reports",
                "conditions",
                "visits",
            )
        }
        | {"basics": {}},
        today=date(2026, 11, 22),
    )
    names = set(tl.build_tools(ctx, fx.build_facts(ctx)))
    missing = [n for n in names if n not in prompts.CHAT_SYSTEM]
    assert not missing, f"the prompt does not mention: {missing}"
    text = prompts.CHAT_SYSTEM
    assert "date_math" in text and "never" in text.casefold()
    assert "get_findings" in text and "get_timeline" in text  # what needs attention / what changed


# ── follow-up suggestions ────────────────────────────────────────────────
ALL_SECTIONS = frozenset(ALL)


def test_followups_skip_what_was_just_used_and_cap_at_three():
    keys = fu.followups_for(["get_labs", "get_lab_series"], ALL_SECTIONS)
    assert len(keys) == 3 and len(set(keys)) == 3
    assert "assistant.followup.lab_trend" not in keys  # a series was already read
    assert all(k.startswith("assistant.followup.") for k in keys)


def test_followups_only_suggest_what_the_patient_shared():
    keys = fu.followups_for([], frozenset({"conditions"}))
    assert "assistant.followup.lab_trend" not in keys and "assistant.followup.care_gaps" not in keys
    assert "assistant.followup.last_visit" not in keys
    assert fu.followups_for([], frozenset()) == ["assistant.followup.needs_attention"]


def test_every_followup_has_both_languages():
    assert missing_keys() == {"ur": []}
    for key in fu.ALL_KEYS:
        assert translate(key, "en") != key and translate(key, "ur") != key


# ── the loop reports its tools ───────────────────────────────────────────
async def test_the_loop_announces_each_tool_before_it_runs():
    ctx = PatientContext(
        sections={
            "allergies": [],
            "medications": [],
            "prescriptions": [],
            "lab_reports": [],
            "conditions": [],
            "visits": [],
            "basics": {},
        },
        today=date(2026, 11, 22),
    )
    tools = tl.build_tools(ctx, fx.build_facts(ctx))
    events = []
    model = Scripted(
        [asks(call("get_allergies"), call("get_medications")), says("Nothing on file.")]
    )
    result = await llm.run_tool_loop(
        system="s",
        history=[],
        question="q",
        tools=tools,
        backends=lambda: [model],
        on_event=events.append,
    )
    assert result.text == "Nothing on file."
    assert events == [
        {"event": "tool", "name": "get_allergies"},
        {"event": "tool", "name": "get_medications"},
    ]


# ── the endpoints ────────────────────────────────────────────────────────
def chat_url(pid) -> str:
    return f"/api/v1/doctor/patients/{pid}/assistant/chat"


def stream_url(pid) -> str:
    return f"/api/v1/doctor/patients/{pid}/assistant/chat/stream"


@pytest.fixture
async def doctor(db, clinic) -> Doctor:
    return await create_doctor(db, clinic, await create_admin(db, clinic))


@pytest.fixture
async def patient(db) -> Patient:
    return await create_patient(db)


async def seed(db, patient, doctor):
    db.add(Allergy(id=uuid7(), patient_id=patient.id, substance="Penicillin", severity="severe"))
    await db.commit()
    await add_document(
        db,
        patient,
        doc_type="lab",
        uploaded_by=patient.user_id,
        rows=(HBA1C,),
        document_date=date(2026, 9, 10),
    )
    await grant(db, patient, grantee_type="doctor", grantee_id=doctor.id, sections=ALL)


def ndjson(response) -> list[dict]:
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


async def test_the_plain_answer_carries_followups_in_the_doctors_language(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    use(monkeypatch, Scripted([asks(call("get_allergies")), says("Penicillin, severe.")]))
    await login(client, "dr@x.com")
    body = (await client.post(chat_url(patient.id), json={"message": "Allergies?"})).json()
    assert body["answered_by"] == "ai" and body["unconfirmed"] == 0
    assert len(body["followups"]) == 3
    assert all(f in {translate(k, "en") for k in fu.ALL_KEYS} for f in body["followups"])


async def test_the_stream_reports_tools_then_the_same_answer(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    use(
        monkeypatch,
        Scripted(
            [
                asks(call("get_allergies"), call("get_labs", test_name="HbA1c")),
                says("Penicillin, severe; HbA1c 7.2 %."),
            ]
        ),
    )
    await login(client, "dr@x.com")
    r = await client.post(stream_url(patient.id), json={"message": "Summary?"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    events = ndjson(r)
    assert [e["event"] for e in events] == ["phase", "tool", "tool", "answer"]
    assert events[0] == {"event": "phase", "name": "asking"}
    assert [e["name"] for e in events[1:3]] == ["get_allergies", "get_labs"]
    final = events[-1]
    assert final["answer"].startswith("Penicillin, severe") and final["verified"] is True
    assert {"sources", "not_found", "followups", "answered_by", "unconfirmed"} <= set(final)


async def test_a_refusal_on_the_stream_is_the_identical_404_before_any_stream(
    client, db, doctor, patient, monkeypatch
):
    stranger = await create_patient(db, "stranger@x.com")
    model = Scripted([says("never")])
    use(monkeypatch, model)
    await login(client, "dr@x.com")
    for target in (stranger.id, uuid7()):
        plain = await client.post(chat_url(target), json={"message": "hi"})
        streamed = await client.post(stream_url(target), json={"message": "hi"})
        assert plain.status_code == streamed.status_code == 404
        assert streamed.json()["error"]["code"] == plain.json()["error"]["code"]
        assert not streamed.headers["content-type"].startswith("application/x-ndjson")
    assert model.allow_log == []


async def test_the_stream_shares_the_body_rules_and_the_rate_limit(
    client, db, doctor, patient, monkeypatch
):
    await seed(db, patient, doctor)
    use(monkeypatch, *[Scripted([says("Hello there, this is fine.")]) for _ in range(5)])
    # every request counts, valid or not: two refused bodies, then two answers, then the limit
    monkeypatch.setattr(settings, "assistant_rate_limit_per_minute", 4)
    await login(client, "dr@x.com")
    assert (await client.post(stream_url(patient.id), json={"message": ""})).status_code == 422
    assert (
        await client.post(stream_url(patient.id), json={"message": "hi", "patient_id": "x"})
    ).status_code == 422
    assert (await client.post(stream_url(patient.id), json={"message": "hi"})).status_code == 200
    assert (await client.post(chat_url(patient.id), json={"message": "hi"})).status_code == 200
    limited = await client.post(stream_url(patient.id), json={"message": "hi"})
    assert limited.status_code == 429 and limited.headers.get("retry-after")


async def test_signed_out_and_a_patient_cannot_stream(client, patient):
    assert (await client.post(stream_url(patient.id), json={"message": "hi"})).status_code == 401
    await login(client, "pat@x.com")
    assert (await client.post(stream_url(patient.id), json={"message": "hi"})).status_code in (
        401,
        403,
    )
