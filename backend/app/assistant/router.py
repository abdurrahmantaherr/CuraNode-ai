"""Doctor Assistant JSON API.

  POST /api/v1/doctor/patients/{patient_id}/assistant/summary    body {"force": bool}

For a verified doctor only, rate limited per doctor. The patient id is the URL's, checked by the
consent gateway against the signed-in doctor on every call: a patient who never shared, revoked,
whose grant lapsed, or who does not exist is the identical 404. Unknown body fields are refused.
  POST /api/v1/doctor/patients/{patient_id}/assistant/chat       body {"message", "history"}
"""

from __future__ import annotations

import asyncio
import json
import uuid

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

# Module-scope imports: with `from __future__ import annotations` FastAPI resolves annotations
# against this module's globals, so a function-local import would turn a dependency into a
# query parameter.
from ..deps import AssistantRateLimit, SessionDep, VerifiedDoctorDep
from ..errors import AppError
from . import service
from .schemas import ChatIn, ChatOut, SummaryIn, SummaryOut

router = APIRouter(tags=["assistant"])


@router.post(
    "/api/v1/doctor/patients/{patient_id}/assistant/summary",
    response_model=SummaryOut,
    dependencies=[AssistantRateLimit],
)
async def patient_summary(
    patient_id: uuid.UUID,
    actor: VerifiedDoctorDep,
    session: SessionDep,
    body: SummaryIn | None = None,
) -> SummaryOut:
    return await service.summary(session, actor, patient_id, force=bool(body and body.force))


@router.post(
    "/api/v1/doctor/patients/{patient_id}/assistant/chat",
    response_model=ChatOut,
    dependencies=[AssistantRateLimit],
)
async def patient_chat(
    patient_id: uuid.UUID, body: ChatIn, actor: VerifiedDoctorDep, session: SessionDep
) -> ChatOut:
    return await service.chat(session, actor, patient_id, body)


@router.post(
    "/api/v1/doctor/patients/{patient_id}/assistant/chat/stream",
    dependencies=[AssistantRateLimit],
)
async def patient_chat_stream(
    patient_id: uuid.UUID, body: ChatIn, actor: VerifiedDoctorDep, session: SessionDep
) -> StreamingResponse:
    """Newline-delimited JSON: one `{"event":"tool","name":...}` per tool as it runs, then one
    `{"event":"answer", ...}` with exactly what the plain endpoint returns. The consent check runs
    first, so a refusal is the usual 404 and nothing streams; once streaming, a failure is an
    `{"event":"error", ...}` line."""
    opened = await service.open_chat(session, actor, patient_id, body)
    queue: asyncio.Queue[dict | None] = asyncio.Queue()

    async def work() -> None:
        try:
            out = await service.run_chat(opened, queue.put_nowait)
            await queue.put({"event": "answer", **out.model_dump()})
        except AppError as exc:
            await queue.put({"event": "error", "status": exc.http_status, "code": exc.code})
        except Exception:  # noqa: BLE001 - a stream must always end with a line the page can read
            await queue.put({"event": "error", "status": 500, "code": "INTERNAL_ERROR"})
        finally:
            await queue.put(None)

    async def lines():
        task = asyncio.create_task(work())
        try:
            while (item := await queue.get()) is not None:
                yield json.dumps(item, ensure_ascii=False) + "\n"
        finally:
            await task

    return StreamingResponse(lines(), media_type="application/x-ndjson")
