"""The Doctor Assistant's only reader of a patient's record.

Everything goes through the consent gateway, exactly as the medical timeline does: the doctor's
live grant is checked, each shared section is read in its rich form with a mandatory `purpose`
(one `access_log` row per section, written before the data returns), and the whole read is one
transaction. A section the patient did not share comes back as `None`, never as an empty list, so
"not shared" and "nothing on file" stay different. Any refusal (no grant, revoked, expired,
unknown patient, not a verified doctor) is the gateway's identical `ConsentDenied` (a 404).

This module imports no clinical model and selects from no clinical table; the AST guards would
fail the build if it did. The patient id comes from the caller (the URL), is checked by the
gateway against the signed-in doctor, and is never shown to a model.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.assistant.facts import PAKISTAN
from app.assistant.schemas import PatientContext
from app.consent import gateway
from app.deps import Actor
from app.settings import settings

PURPOSE = "assistant_view"
# Every section the assistant may use, in the order they are read.
SECTIONS = (
    "basics",
    "allergies",
    "conditions",
    "medications",
    "prescriptions",
    "lab_reports",
    "visits",
)


# A short-lived copy of what was just read, per (doctor, patient, sections granted). A summary and the
# questions that follow it would otherwise each repeat ~10 section queries (a second each on a
# far-away database). It is process memory only, never shared between doctors, and what it saves is
# the READ: the live grant check and the access-log rows are redone on every request.
_MAX_ENTRIES = 128
_copies: dict[tuple, tuple[float, dict[str, object]]] = {}


def reset_cache() -> None:
    _copies.clear()


def _remember(key: tuple, data: dict[str, object]) -> None:
    now = time.monotonic()
    for old in [k for k, (until, _) in _copies.items() if until <= now]:
        del _copies[old]
    while len(_copies) >= _MAX_ENTRIES:
        del _copies[min(_copies, key=lambda k: _copies[k][0])]
    _copies[key] = (now + settings.assistant_context_ttl_s, data)


def _recall(key: tuple) -> dict[str, object] | None:
    found = _copies.get(key)
    if found is None or found[0] <= time.monotonic():
        _copies.pop(key, None)
        return None
    return found[1]


async def load_context(
    session: AsyncSession, actor: Actor, patient_id: uuid.UUID, *, fresh: bool = False
) -> PatientContext:
    """The patient's shared sections as plain data. Commits the access-log rows with the read;
    rolls everything back if any step fails. `fresh` skips the short-lived copy."""
    try:
        access = await gateway.allowed_sections(session, actor, patient_id, purpose=PURPOSE)
        wanted = [name for name in SECTIONS if name in access.sections]
        key = (actor.user_id, patient_id, tuple(wanted))
        copy = None if fresh or settings.assistant_context_ttl_s <= 0 else _recall(key)
        if copy is not None:
            await gateway.log_reads(session, actor, access, wanted, purpose=PURPOSE)
            read = copy
        else:
            read = await gateway.read_sections_logged(
                session, actor, access, wanted, purpose=PURPOSE, rich=True
            )
            if settings.assistant_context_ttl_s > 0:
                _remember(key, read)
        sections: dict[str, object] = {name: read.get(name) for name in SECTIONS}
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    today = datetime.now(UTC).astimezone(PAKISTAN).date()
    return PatientContext(sections=sections, today=today, shared=frozenset(access.sections))
