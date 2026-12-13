"""The golden questions put to REAL providers (opt-in; never runs in CI or by default).

    ASSISTANT_LIVE=1 uv run pytest tests/test_assistant_live.py -v -s

Needs at least one of GEMINI_API_KEY / GROQ_API_KEY / OPENROUTER_API_KEY in the environment or
`.env`. Only the synthetic fixture patient of `test_assistant_golden.py` is ever sent (CLAUDE.md:
synthetic data only). The suite normally blanks the AI keys so no test can reach the network; this
file restores them for itself alone.

It does not compare wording. For each question a good model would answer, it checks that the model
reached for the tools the scripted case uses, that the answer passed the verifier (or was refused
with the fixed warning, which is also a pass for the pipeline but is reported), and that "not
found" questions came back flagged. Failures are the point of running it: they show a model or a
prompt that needs work, and the printed report lists them.
"""

from __future__ import annotations

import asyncio
import json
import os

import pytest
from app.assistant import retrieval
from app.documents import ai_providers, ai_understanding
from app.settings import Settings, settings

from tests.assistant_golden import CASES
from tests.test_assistant_golden import chat_audits, doctor, patient, seed, url  # noqa: F401
from tests.timeline_support import grant, login

_KEYS = ("gemini_api_key", "groq_api_key", "openrouter_api_key", "ai_provider_order")
_REAL = Settings()

pytestmark = pytest.mark.skipif(
    os.environ.get("ASSISTANT_LIVE") != "1" or not any(getattr(_REAL, k) for k in _KEYS[:3]),
    reason="live evaluation: set ASSISTANT_LIVE=1 and at least one provider key",
)

GOOD = [c for c in CASES if not c.bad and not c.partial]


@pytest.mark.parametrize("case", GOOD, ids=[c.id for c in GOOD])
async def test_live_question(client, db, clinic, doctor, patient, monkeypatch, case):  # noqa: F811
    for key in _KEYS:
        monkeypatch.setattr(settings, key, getattr(_REAL, key))
    ai_providers.reset_state()
    retrieval.reset_state()
    # the shared Gemini client is bound to the event loop that made it; each test has its own loop
    ai_understanding._client = None
    # a person asks one question at a time; free tiers limit tokens per minute
    await asyncio.sleep(float(os.environ.get("ASSISTANT_LIVE_PAUSE", "5")))
    await seed(db, clinic, patient, doctor)
    await grant(
        db, patient, grantee_type="doctor", grantee_id=doctor.id, sections=list(case.sections)
    )
    await login(client, "dr@x.com")

    r = await client.post(url(patient.id), json={"message": case.question})
    assert r.status_code == 200, r.text
    body = r.json()
    (audit,) = await chat_audits(db)
    detail = json.loads(audit.detail)
    used = set(detail.get("tools", []))
    wanted = {name for name, _ in case.tools}
    print(
        f"\n[{case.id}] provider={detail.get('provider')} tools={sorted(used)} "
        f"verified={body['verified']} not_found={body['not_found']} regenerated={detail.get('regenerated')}"
    )
    print(
        "   ", body["answer"][:200].replace("\n", " ").encode("ascii", "backslashreplace").decode()
    )

    if wanted - used:
        print(f"    (note: scripted tools {sorted(wanted)}, model used {sorted(used)})")
    # A different route to the same answer is fine, but a safety check must never be skipped.
    checks = {n for n in wanted if n.startswith("check_")}
    assert checks <= used, f"the model skipped a safety check: {sorted(checks - used)}"
    assert body["verified"], f"answer was not verified: {detail['problem_kinds']}"
    # (a model may reasonably call an answer missing where the scripted one found something, so
    # only a question with NO answer in the records must come back flagged)
    assert body["not_found"] or not case.not_found, "a missing fact was not flagged"
