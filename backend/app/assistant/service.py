"""Doctor Assistant orchestration: the summary (step 2); the chat arrives in step 3.

The order matters:

1. The record is read through the consent gateway on EVERY call (`data.load_context`: live grant
   check, one `access_log` row per section, one commit). A cached summary is never served around
   that check, so a revoked grant stops the assistant on the very next request.
2. Facts and highlights are worked out in code (`facts.build_facts`). The model never decides
   what is flagged.
3. One model call phrases a 3 to 5 sentence summary from those facts (no ids, no names, no
   document text). If no provider answers, or the answer is unusable, the summary is written from
   the facts alone (`summary_by="rules"`): the page is never empty because a provider is down.
4. One `audit_log` row records that it happened, with counts and flags only.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import structlog
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app import cache as app_cache
from app.assistant import answers, data, followups, interactions, llm, prompts, verify
from app.assistant import brief as bf
from app.assistant import facts as fx
from app.assistant import knowledge as kb
from app.assistant import tools as tl
from app.assistant.schemas import ChatIn, ChatOut, PatientContext, Source, SummaryOut
from app.audit import writer as audit
from app.deps import Actor
from app.documents import ai_understanding
from app.errors import AssistantUnavailable
from app.i18n.catalogue import translate
from app.settings import settings

log = structlog.get_logger(__name__)

_RESOURCE = "assistant"


class _SummaryText(BaseModel):
    summary: str = Field(max_length=1500)


def _summary_key(actor: Actor, patient_id: uuid.UUID) -> str:
    return f"assistant_summary:{actor.user_id}:{patient_id}"


def _fingerprint(payload: dict) -> str:
    text = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def usable(text: str, evidence: str = "", computed: set[str] | None = None) -> bool:
    """A model's summary is used only if it is real text and passes `verify.check` against the
    facts it was given (every number, date and drug it states is in them or was computed by
    code, no "all clear" phrase, no advice). Without evidence only the text rules apply."""
    cleaned = " ".join(text.split())
    if len(cleaned) < 20:
        return False
    if not evidence:
        return not any(p in cleaned.casefold() for p in kb.FORBIDDEN_PHRASES)
    return verify.check(cleaned, evidence, computed or (), require_tool=False).ok


def _briefing_facts(brief: bf.Brief) -> dict:
    """What the model may use of the briefing: the care-gap sentences and what is new, as computed."""
    return {
        "care_gaps": [g.detail for g in brief.care_gaps],
        "new_since_last_visit": [f"{i.date}: {i.title}" for i in brief.since_last_visit],
        "last_visit": brief.patient.last_visit,
    }


async def _write_summary(
    ctx: PatientContext, facts: fx.Facts, brief: bf.Brief | None = None
) -> tuple[str, str]:
    """`(text, "ai" | "rules")`."""
    payload = fx.prompt_facts(ctx, facts, _briefing_facts(brief) if brief else None)
    contents = (
        "Write the summary from these facts.\n<record_data>\n"
        + json.dumps(payload, default=str, ensure_ascii=False)
        + "\n</record_data>"
    )
    try:
        # Bounded like the chat: a provider that hangs must not hold the page for the whole chain.
        answer = await asyncio.wait_for(
            ai_understanding.call_llm(
                contents, prompts.SUMMARY_SYSTEM, _SummaryText, providers=llm.provider_names()
            ),
            timeout=settings.assistant_timeout_s,
        )
    except TimeoutError:
        log.warning("assistant_summary_timeout")
        answer = None
    evidence = json.dumps(payload, default=str, ensure_ascii=False)
    if answer is not None and usable(answer.summary, evidence, facts.computed_values):
        return " ".join(answer.summary.split()), "ai"
    if answer is not None:
        log.warning("assistant_summary_rejected")
    return fx.rules_summary(ctx, facts), "rules"


async def summary(
    session: AsyncSession, actor: Actor, patient_id: uuid.UUID, *, force: bool = False
) -> SummaryOut:
    if not settings.assistant_enabled:
        raise AssistantUnavailable()
    ctx = await data.load_context(session, actor, patient_id, fresh=force)
    facts = fx.build_facts(ctx)
    brief = bf.build_brief(ctx, facts)
    facts.computed_values |= (
        brief.computed_values
    )  # the answer check accepts the briefing's numbers
    payload = fx.prompt_facts(ctx, facts, _briefing_facts(brief))
    fingerprint = _fingerprint(payload)

    cached = None if force else await app_cache.cache.get(_summary_key(actor, patient_id))
    if isinstance(cached, dict) and cached.get("fingerprint") == fingerprint:
        text, by, generated_at = cached["summary"], cached["summary_by"], cached["generated_at"]
        was_cached = True
    else:
        text, by = await _write_summary(ctx, facts, brief)
        generated_at = datetime.now(UTC).isoformat(timespec="seconds")
        await app_cache.cache.set(
            _summary_key(actor, patient_id),
            {
                "fingerprint": fingerprint,
                "summary": text,
                "summary_by": by,
                "generated_at": generated_at,
            },
            settings.assistant_summary_ttl_s,
        )
        was_cached = False

    sources = fx.sources_read(ctx)
    await audit.write(
        session,
        action=audit.ASSISTANT_SUMMARY,
        actor_user_id=actor.user_id,
        actor_role=actor.role,
        subject_patient_id=patient_id,
        resource_type=_RESOURCE,
        ip_address=actor.ip_address,
        detail={
            "summary_by": by,
            "cached": was_cached,
            "forced": force,
            "sources": len(sources),
            "highlights": len(facts.highlights),
            "care_gaps": len(brief.care_gaps),
            "questions": len(brief.questions),
            "since_last_visit": len(brief.since_last_visit),
            "length": len(text),
        },
    )
    await session.commit()
    return SummaryOut(
        summary=text,
        summary_by=by,  # type: ignore[arg-type]
        highlights=facts.highlights,
        sources=sources,
        generated_at=generated_at,
        patient=brief.patient,
        snapshot=brief.snapshot,
        since_last_visit=brief.since_last_visit,
        care_gaps=brief.care_gaps,
        questions=brief.questions,
        not_shared=brief.not_shared,
    )


# ── chat ─────────────────────────────────────────────────────────────────
_TOOL_SOURCES = {
    "get_labs": [("records", "Lab reports")],
    "get_medications": [("records", "Medications")],
    "get_allergies": [("records", "Allergies")],
    "check_allergy_conflict": [("records", "Allergies"), ("demo_table", kb.DEMO_TABLE_LABEL)],
    "check_interactions": [("records", "Medications"), ("demo_table", kb.INTERACTION_TABLE_LABEL)],
    "get_prescriptions": [("records", "Prescriptions")],
    "get_timeline": [("records", "Timeline")],
    "get_lab_series": [("records", "Lab reports")],
    "get_care_gaps": [("records", "Lab reports"), ("demo_table", kb.CARE_RULES_LABEL)],
    "get_findings": [("records", "Findings computed from the record")],
    "get_questions_to_ask": [("records", "Findings computed from the record")],
    "date_math": [],
    "get_conditions": [("records", "Conditions and diagnoses")],
    "get_visits": [("records", "Consultation history")],
    "get_basics": [("records", "Patient basics")],
    "search_documents": [("records", "Documents and notes")],
    "search_faq": [("faq", "Platform FAQ")],
}


def _sources_for(tool: str) -> list[tuple[str, str]]:
    """What a tool reads from. The interaction check also rests on the FDA-label snapshot (named
    with its build date), when there is one."""
    sources = list(_TOOL_SOURCES.get(tool, []))
    if tool == "check_interactions" and (label := interactions.source_label()):
        sources.append(("fda_label", label))
    return sources


def _used(name: str, result: dict) -> bool:
    """A tool call that read something. An error or an unshared section never counts; a plain read
    that found nothing does not either, but a CHECK that ran and found nothing still does (the
    answer rests on it and on the demo table it used)."""
    if "error" in result or result.get("shared") is False:
        return False
    return name.startswith("check_") or result.get("found") is not False


def sources_of(records: list[llm.ToolRecord]) -> list[Source]:
    """What this answer was read from: the tools that returned data, once each. The newest lab
    date is shown for lab reads."""
    out: dict[tuple[str, str], Source] = {}
    for record in records:
        if not _used(record.name, record.result):
            continue
        for kind, label in _sources_for(record.name):
            source = out.setdefault((kind, label), Source(kind=kind, label=label))  # type: ignore[arg-type]
            if record.name == "get_labs" and record.result.get("results"):
                source.date = source.date or record.result["results"][0].get("date")
            if record.name == "search_documents" and record.result.get("passages"):
                source.date = source.date or record.result["passages"][0].get("date")
    return list(out.values())


def split_not_found(text: str) -> tuple[str, bool]:
    """The answer without the marker the model starts a "not in the records" reply with."""
    stripped = text.strip()
    if stripped.startswith(prompts.NOT_FOUND_MARKER):
        return stripped[len(prompts.NOT_FOUND_MARKER) :].strip(), True
    return stripped, False


_UUID = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE
)
# "not recorded", "is not available", "no start date is recorded", "nothing on file" ...
_ABSENCE = verify.ABSENCE


def says_nothing_found(answer: str, records: list[llm.ToolRecord]) -> bool:
    """Whether an answer reports that the records do not hold what was asked. The model is told to
    start such a reply with `NOT_FOUND:` but does not always, so this also reads the answer's own
    words and what the lookups returned (every one empty, not shared or refused). It only sets a
    flag the page uses for wording; it never changes what is shown. A check that finds nothing
    ("No interaction found in the demo table ...") is NOT a missing record and never counts."""
    lookups = [r for r in records if not r.name.startswith("check_")]
    if lookups and all(
        "error" in r.result or r.result.get("shared") is False or r.result.get("found") is False
        for r in lookups
    ):
        return True
    text = answer
    for note in (kb.INTERACTION_NONE_NOTE, kb.ALLERGY_CLASS_NONE_NOTE):
        text = text.replace(note, "")
    return bool(_ABSENCE.search(text))


def question_hash(question: str) -> str:
    return hashlib.sha256(question.strip().casefold().encode()).hexdigest()[:16]


async def _ask(
    system: str,
    history: list[dict[str, str]],
    question: str,
    tools: dict[str, tl.Tool],
    on_event: Callable[[dict], None] | None = None,
) -> llm.LoopResult | None:
    return await llm.run_tool_loop(
        system=system, history=history, question=question, tools=tools, on_event=on_event
    )


_REFUSAL = re.compile(
    r"^\s*(?:sorry,?\s*)?(?:i|we)\s+(?:cannot|can't|can\s+not|am\s+unable\s+to|am\s+not\s+able\s+to|"
    r"won't|will\s+not|do\s+not|don't)\b",
    re.IGNORECASE,
)


def is_refusal(answer: str) -> bool:
    """A short reply that declines ("I cannot provide dosing instructions."). It asserts no fact."""
    return len(answer) <= 400 and bool(_REFUSAL.match(answer))


def _verdict(result: llm.LoopResult, computed: set[str], question: str) -> verify.Verdict:
    """The answer checked against THIS turn's tool results only (never the client's history)."""
    answer, marked = split_not_found(result.text)
    evidence = verify.evidence_text(r.result for r in result.records)
    # An answer must rest on a tool call, except a plain "not in the records" reply or a refusal:
    # they state nothing but an absence or a limit (and must still hold no number, date or drug).
    states_nothing = marked or is_refusal(answer)
    return verify.check(
        answer,
        evidence,
        computed,
        require_tool=not result.records and not states_nothing,
        asked_about=question if marked else "",
    )


@dataclass
class OpenChat:
    """A chat turn after the consent check: nothing has been asked of a model yet."""

    session: AsyncSession
    actor: Actor
    patient_id: uuid.UUID
    body: ChatIn
    ctx: PatientContext
    facts: fx.Facts
    tools: dict[str, tl.Tool]


async def open_chat(
    session: AsyncSession, actor: Actor, patient_id: uuid.UUID, body: ChatIn
) -> OpenChat:
    """The live consent check, the access-log rows and the tools. Raises the identical 404 for every
    refusal, so a streaming endpoint calls this BEFORE it starts to stream."""
    if not settings.assistant_enabled:
        raise AssistantUnavailable()
    ctx = await data.load_context(session, actor, patient_id)
    facts = fx.build_facts(ctx)
    return OpenChat(session, actor, patient_id, body, ctx, facts, tl.build_tools(ctx, facts))


def _followups(opened: OpenChat, used: list[str]) -> list[str]:
    keys = followups.followups_for(used, opened.ctx.shared)
    return [translate(k, opened.actor.locale) for k in keys]


async def chat(
    session: AsyncSession,
    actor: Actor,
    patient_id: uuid.UUID,
    body: ChatIn,
    on_event: Callable[[dict], None] | None = None,
) -> ChatOut:
    return await run_chat(await open_chat(session, actor, patient_id, body), on_event)


def _marked_text(check: verify.ClaimCheck, loc: str) -> str:
    """The answer with every failing claim replaced by a marker (the claim itself is not repeated)."""
    parts = []
    for claim in check.claims:
        if claim.ok:
            parts.append(claim.text)
        elif claim.kind == "value" and claim.unsupported:
            values = ", ".join(claim.unsupported)
            parts.append(translate("assistant.chat.unconfirmed_value", loc, value=values))
        else:
            parts.append(translate("assistant.chat.removed_rule", loc))
    return " ".join(parts)


async def run_chat(opened: OpenChat, on_event: Callable[[dict], None] | None = None) -> ChatOut:
    session, actor, patient_id, body = opened.session, opened.actor, opened.patient_id, opened.body
    facts, tools = opened.facts, opened.tools
    loc = actor.locale
    history = [{"role": t.role, "content": t.content} for t in body.history][-6:]
    if _UUID.search(body.message):
        # Asked for someone else by id: this conversation is about the patient whose page it is.
        # Answered here, after the consent check (so a refusal can never tell a stranger anything)
        # and before any model call, because a model tends to answer with THIS patient's data instead.
        await _audit(
            session,
            actor,
            patient_id,
            audit.ASSISTANT_CHAT,
            {"question": question_hash(body.message), "refused": "other_patient", "answered": True},
        )
        return ChatOut(
            answer=translate("assistant.chat.other_patient", loc),
            sources=[],
            not_found=True,
            verified=True,
            followups=_followups(opened, []),
        )

    started = time.monotonic()
    fast = await _fast_answer(opened, history, on_event)
    if fast is not None:
        out, detail = fast
        detail.update({"answer_length": len(out.answer), "not_found": out.not_found})
        await _audit(session, actor, patient_id, audit.ASSISTANT_CHAT, detail)
        return out
    if on_event is not None:
        on_event({"event": "phase", "name": "asking"})
    result = await _ask(prompts.CHAT_SYSTEM, history, body.message, tools, on_event)
    detail: dict = {
        "question": question_hash(body.message),
        "question_length": len(body.message),
        "history_turns": len(history),
        "answered": result is not None,
        "regenerations": 0,
        "model_verified": False,
    }
    verdict: verify.Verdict | None = None
    if result is not None:
        verdict = _verdict(result, facts.computed_values, body.message)
        # Rejected: ask again, told what was wrong (the model's own tokens, never record text).
        while (
            not verdict.ok
            and detail["regenerations"] < settings.assistant_regenerations
            and time.monotonic() - started < settings.assistant_timeout_s
        ):
            detail["regenerations"] += 1
            retry = await _ask(
                prompts.CHAT_SYSTEM + prompts.retry_note(verify.problems_text(verdict)),
                history,
                body.message,
                tools,
                on_event,
            )
            if retry is None:
                break
            result, verdict = retry, _verdict(retry, facts.computed_values, body.message)
        detail.update(
            {
                "provider": result.provider,
                "tools": [r.name for r in result.records],
                "rounds": result.rounds,
                "model_verified": verdict.ok,
                "problem_kinds": sorted(verdict.kinds),
            }
        )
    detail["regenerated"] = detail["regenerations"] > 0

    out: ChatOut | None = None
    if result is not None and verdict is not None:
        used = [r.name for r in result.records]
        answer, marked = split_not_found(result.text)
        if verdict.ok:
            not_found = marked or says_nothing_found(answer, result.records)
            sources = sources_of(result.records)
            out = ChatOut(
                answer=answer,
                sources=sources,
                not_found=not_found,
                verified=True,
                followups=_followups(opened, used),
            )
            detail.update(
                {"verified": True, "answered_by": "ai", "unconfirmed": 0, "sources": len(sources)}
            )
        elif "no_tool" not in verdict.kinds:
            # Keep what the records confirm, mark what they do not.
            evidence = verify.evidence_text(r.result for r in result.records)
            checked = verify.check_claims(
                answer, evidence, facts.computed_values, asked_about=body.message
            )
            if checked.kept >= 1 and checked.dropped >= 1:
                sources = sources_of(result.records)
                out = ChatOut(
                    answer=_marked_text(checked, loc),
                    sources=sources,
                    not_found=False,
                    verified=False,
                    answered_by="ai",
                    unconfirmed=checked.dropped,
                    note=translate("assistant.chat.note_partial", loc),
                    followups=_followups(opened, used),
                )
                detail.update(
                    {
                        "verified": False,
                        "answered_by": "ai",
                        "unconfirmed": checked.dropped,
                        "sources": len(sources),
                    }
                )

    if out is None:
        # No model answered, or nothing it said could be confirmed: write it from the records.
        if on_event is not None:
            on_event({"event": "phase", "name": "rules"})
        # Notes and documents are searched (async), so the search is fetched here and handed over.
        found = None
        if answers.needs_search(body.message):
            found = await tl.acall_tool(tools, "search_documents", {"query": body.message[:200]})
            if "error" in found:
                found = None
        composed = answers.compose(body.message, tools, on_event, documents=found)
        evidence = verify.evidence_text(r.result for r in composed.records)
        if (
            composed.text
            and verify.check_claims(
                composed.text, evidence, facts.computed_values, asked_about=body.message
            ).all_confirmed
        ):
            sources = sources_of(composed.records)
            key = (
                "assistant.chat.note_rules_outage"
                if result is None
                else "assistant.chat.note_rules_unconfirmed"
            )
            out = ChatOut(
                answer=composed.text,
                sources=sources,
                not_found=says_nothing_found(composed.text, composed.records),
                verified=True,
                answered_by="rules",
                note=translate(key, loc),
                followups=_followups(opened, [r.name for r in composed.records]),
            )
            detail.update(
                {
                    "verified": True,
                    "answered_by": "rules",
                    "intent": composed.intent,
                    "unconfirmed": 0,
                    "sources": len(sources),
                    "tools": [r.name for r in composed.records],
                }
            )
        else:  # the last resort: never show what could not be checked
            out = ChatOut(
                answer=translate("assistant.chat.unverified", loc),
                sources=[],
                not_found=False,
                verified=False,
                followups=_followups(opened, []),
            )
            detail.update(
                {"verified": False, "answered_by": "none", "unconfirmed": 0, "sources": 0}
            )

    detail.update({"answer_length": len(out.answer), "not_found": out.not_found})
    await _audit(session, actor, patient_id, audit.ASSISTANT_CHAT, detail)
    return out


async def _fast_answer(
    opened: OpenChat, history: list[dict[str, str]], on_event: Callable[[dict], None] | None
) -> tuple[ChatOut, dict] | None:
    """A plain lookup answered in code, with no model call: instant, free of provider quota, and the
    same answer check as everything else (an answer that does not pass is left to the model).
    Anything open-ended, in another language or leaning on earlier turns is not a lookup."""
    body, facts, tools = opened.body, opened.facts, opened.tools
    if not settings.assistant_fast_path:
        return None
    intent = answers.fast_intent(body.message, bool(history))
    if intent is None:
        return None
    composed = answers.compose(body.message, tools, on_event)
    evidence = verify.evidence_text(r.result for r in composed.records)
    if (
        not composed.text
        or not verify.check_claims(
            composed.text, evidence, facts.computed_values, asked_about=body.message
        ).all_confirmed
    ):
        return None
    sources = sources_of(composed.records)
    out = ChatOut(
        answer=composed.text,
        sources=sources,
        not_found=says_nothing_found(composed.text, composed.records),
        verified=True,
        answered_by="rules",
        followups=_followups(opened, [r.name for r in composed.records]),
    )
    detail = {
        "question": question_hash(body.message),
        "question_length": len(body.message),
        "history_turns": len(history),
        "answered": True,
        "verified": True,
        "answered_by": "rules",
        "fast_path": True,
        "intent": composed.intent,
        "unconfirmed": 0,
        "sources": len(sources),
        "tools": [r.name for r in composed.records],
        "regenerations": 0,
        "model_verified": False,
    }
    return out, detail


async def _audit(
    session: AsyncSession, actor: Actor, patient_id: uuid.UUID, action: str, detail: dict
) -> None:
    await audit.write(
        session,
        action=action,
        actor_user_id=actor.user_id,
        actor_role=actor.role,
        subject_patient_id=patient_id,
        resource_type=_RESOURCE,
        ip_address=actor.ip_address,
        detail=detail,
    )
    await session.commit()
